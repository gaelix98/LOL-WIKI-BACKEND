import json
import logging
from types import SimpleNamespace

import pytest

from lolwiki import agent
from lolwiki.config import Settings
from lolwiki.retrieval import SECTION_CHARS, page_sections, pages, resolve_page, search

PATCH = """# Patch 26.14 Notes

Source: Riot Games | Published: 2026-07-14

## Patch Highlights

- The T1 skins are scheduled to become available on July 15, 2026.

## Champions

### Azir

- Azir receives bug fixes.

## Upcoming Skins & Chromas

### T1 Galio

- The T1 Galio skin will be released.
"""
HISTORY = """# Galio — Patch history

[Overview](../Galio.md) | **Patch history**

## Game patch notes

### Patch 26.14

[Patch 26.14 notes](../../../knowledge/patches/26.14.md) · published 2026-07-14.
"""


@pytest.fixture
def wiki(tmp_path):
    root = tmp_path / "wiki"
    for path, text in {"knowledge/patches/26.14.md": PATCH, "facts/champions/Galio/patch-history.md": HISTORY,
                       "facts/champions/Galio.md": "# Galio\n\n## Skins\n\n| Num | Name |\n|---|---|\n| 47 | T1 Galio |\n"
                       }.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    (tmp_path / "secret.md").write_text("# Secret\n\nprivate\n", encoding="utf-8")
    return root


@pytest.fixture
def settings(wiki, tmp_path):
    return Settings(_env_file=None, gemini_api_key="test-key-not-for-logs", wiki_dir=wiki,
                    database_path=tmp_path / "missing.duckdb")


class FakeGemini:
    def __init__(self, monkeypatch, replies):
        self.replies, self.calls = iter(replies), []
        fake = self

        class Client:
            def __init__(self, **kwargs):
                self.models = SimpleNamespace(generate_content=fake.generate)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

        monkeypatch.setattr(agent.genai, "Client", Client)

    def generate(self, *, contents, config, **kwargs):
        self.calls.append((config.response_schema.__name__, json.loads(contents)))
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(text=json.dumps(reply))

    def steps(self):
        return [contents for schema, contents in self.calls if schema == "Step"]


def events(caplog):
    return [json.loads(r.message) for r in caplog.records if r.name == agent.logger.name]


def section_id(wiki, page, heading_end):
    return next(s["section"] for s in page_sections(wiki, page)[2] if s["heading"].endswith(heading_end))


def test_long_sections_are_split_with_table_headers_and_found_by_search(wiki):
    rows = [f"| {n} | Skin number {n} with a long descriptive name |" for n in range(400)]
    rows.append("| 102 | K/DA FIRESTARTER Ignition Akali |")
    page = "# Akali\n\n[Patch history](Akali/patch-history.md) [CDN](https://example.com/a.md)\n\n## Skins\n\n" \
           "| Num | Name |\n|---|---|\n" + "\n".join(rows) + "\n"
    (wiki / "facts" / "champions" / "Akali.md").write_text(page, encoding="utf-8")

    path, title, sections = page_sections(wiki, "facts/champions/Akali.md")
    assert (path, title) == ("facts/champions/Akali.md", "Akali")
    assert sections[0]["links"] == [dict(label="Patch history", path="facts/champions/Akali/patch-history.md")]
    parts = [s for s in sections if s["heading"].startswith("Akali / Skins (part ")]
    assert len(parts) > 1 and all(len(p["text"]) <= SECTION_CHARS for p in parts)
    assert all(p["text"].startswith("| Num | Name |\n|---|---|\n") for p in parts)
    assert [line for p in parts for line in p["text"].splitlines()[2:]] == rows

    hit = search(wiki, "Firestarter Ignition Akali")[0]
    assert hit["path"] == path and hit["heading"] == parts[-1]["heading"]
    assert sections[hit["section"]]["text"] == parts[-1]["text"]


def test_pages_lists_markdown_files_and_skips_symlinks_leaving_the_wiki(wiki, tmp_path):
    expected = ["facts/champions/Galio.md", "facts/champions/Galio/patch-history.md", "knowledge/patches/26.14.md"]
    assert pages(wiki) == expected
    link = wiki / "facts" / "escape.md"
    try:
        link.symlink_to(tmp_path / "secret.md")
    except OSError:
        pytest.skip("symlinks not permitted on this system")
    assert pages(wiki) == expected


def test_pages_outside_the_wiki_cannot_be_opened(wiki, tmp_path):
    assert resolve_page(wiki, "knowledge/patches/26.14.md") == "knowledge/patches/26.14.md"
    for page in ["../secret.md", "facts/../../secret.md", str(tmp_path / "secret.md"), "facts", "missing.md"]:
        assert resolve_page(wiki, page) is None
    _, _, sections = page_sections(wiki, "facts/champions/Galio/patch-history.md")
    assert sections[-1]["links"] == [dict(label="Patch 26.14 notes", path="knowledge/patches/26.14.md")]


def test_agent_follows_links_and_reads_page_context(settings, wiki, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    patch, history = "knowledge/patches/26.14.md", "facts/champions/Galio/patch-history.md"
    highlights, galio = section_id(wiki, patch, "Patch Highlights"), section_id(wiki, patch, "T1 Galio")
    gemini = FakeGemini(monkeypatch, [
        {"action": "search", "reason": "Find T1 Galio.", "query": "T1 Galio release"},
        {"action": "read", "reason": "Patch history.", "path": history,
         "sections": [section_id(wiki, history, "Patch 26.14")]},
        {"action": "open", "reason": "Follow the patch link.", "path": patch},
        {"action": "read", "reason": "Skin and its date.", "path": patch, "sections": [galio, highlights]},
        {"action": "answer", "reason": "Date and skin read."},
        {"answer": "T1 Galio: 15 luglio 2026 [2][3].", "citations": [2, 3], "supported": True},
    ])

    result = agent.ask(settings, "Quando è uscita la skin T1 di Galio?")

    assert result["sources"] == [
        dict(number=2, path=patch, section="Upcoming Skins & Chromas / T1 Galio"),
        dict(number=3, path=patch, section="Patch Highlights"),
    ]
    steps = gemini.steps()
    search_pages = [p["path"] for p in steps[1]["trail"][0]["observation"]["pages"]]
    assert patch in search_pages
    assert steps[2]["trail"][1]["observation"]["sections"][-1]["links"] == [
        dict(label="Patch 26.14 notes", path=patch)]
    outline = steps[3]["trail"][2]["observation"]["sections"]
    assert {s["section"] for s in outline} >= {highlights, galio}
    assert [r["label"] for r in steps[4]["records_read"]][1:] == [
        "Patch 26.14 Notes / Upcoming Skins & Chromas / T1 Galio", "Patch 26.14 Notes / Patch Highlights"]
    records = gemini.calls[-1][1]["records"]
    assert "July 15, 2026" in records[2]["text"] and records[2]["source_type"] == "wiki_section"

    log = events(caplog)
    assert [e["action"] for e in log if e["event"] == "navigation.step"] == [
        "search", "read", "open", "read", "answer"]
    assert [e["number"] for e in log if e["event"] == "retrieval.record"] == [1, 2, 3]
    assert "July 15" not in json.dumps([e for e in log if e["event"] == "navigation.observation"])
    assert next(e for e in log if e["event"] == "answer.accepted")["citations"] == [2, 3]
    assert "test-key-not-for-logs" not in caplog.text


def test_agent_keeps_navigating_when_the_answer_check_fails(settings, wiki, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    patch = "knowledge/patches/26.14.md"
    gemini = FakeGemini(monkeypatch, [
        {"action": "read", "reason": "Skin.", "path": patch, "sections": [section_id(wiki, patch, "T1 Galio")]},
        {"action": "answer", "reason": "Try."},
        {"answer": "", "citations": [], "supported": False, "reason": "The release date is missing."},
        {"action": "read", "reason": "Missing date.", "path": patch,
         "sections": [section_id(wiki, patch, "Patch Highlights")]},
        {"action": "answer", "reason": "Date read."},
        {"answer": "15 luglio 2026 [2].", "citations": [2], "supported": True},
    ])

    assert agent.ask(settings, "Quando escono le skin T1?")["sources"] == [
        dict(number=2, path=patch, section="Patch Highlights")
    ]
    verdict = gemini.steps()[2]["trail"][-1]
    assert verdict["action"] == "answer" and verdict["observation"]["missing"] == "The release date is missing."
    assert [e["supported"] for e in events(caplog) if e["event"] == "answer.evaluated"] == [False, True]


def test_agent_refusals_tool_errors_and_budget(settings, wiki, monkeypatch, caplog):
    monkeypatch.setattr(agent, "MAX_ANSWER_RETRIES", 2)
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    gemini = FakeGemini(monkeypatch, [
        {"action": "read", "reason": "Outside.", "path": "../secret.md"},
        *[{"action": "answer", "reason": "Nothing found."}] * (agent.MAX_ANSWER_RETRIES + 1),
    ])
    reply = agent.ask(settings, "Secret?")
    assert reply == {"answer": "The local knowledge base contains no matching evidence.", "sources": []}
    assert "not found" in gemini.steps()[1]["trail"][0]["observation"]["error"]
    assert "private" not in caplog.text

    caplog.clear()
    unsupported = {"answer": "Nessuna data trovata.", "citations": [], "supported": False, "reason": "No date."}
    read = {"action": "read", "reason": "Galio.", "path": "facts/champions/Galio.md"}

    def read_patch(section):
        return {"action": "read", "reason": "More.", "path": "knowledge/patches/26.14.md", "sections": [section]}
    stop = {"action": "answer", "reason": "Check."}
    FakeGemini(monkeypatch, [read, stop, unsupported, read_patch(1), stop, unsupported, read_patch(2), stop, unsupported])
    reply = agent.ask(settings, "Quando è uscita T1 Galio?")
    assert reply == {"answer": "Nessuna data trovata.", "sources": []}
    refused = next(e for e in events(caplog) if e["event"] == "answer.refused")
    assert refused["reason"] == "insufficient_evidence" and refused["model_reason"] == "No date."
    assert len([e for e in events(caplog) if e["event"] == "answer.evaluated"]) == agent.MAX_ANSWER_RETRIES + 1

    monkeypatch.setattr(agent, "MAX_STEPS", 3)
    gemini = FakeGemini(monkeypatch, [read, {"action": "search", "reason": "More.", "query": "Galio"},
                                      {"answer": "T1 Galio [1].", "citations": [1], "supported": True}])
    assert agent.ask(settings, "Skin di Galio?")["sources"] == [
        dict(number=1, path="facts/champions/Galio.md", section="Skins")
    ]
    assert [schema for schema, _ in gemini.calls] == ["Step", "Step", "Answer"]


def test_agent_rejects_invalid_citations_and_hides_provider_errors(settings, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    read = {"action": "read", "reason": "Galio.", "path": "facts/champions/Galio.md"}
    FakeGemini(monkeypatch, [read, {"action": "answer", "reason": "Done."},
                             {"answer": "Wrong [9].", "citations": [9], "supported": True}])
    with pytest.raises(ValueError, match="unverifiable"):
        agent.ask(settings, "Skin di Galio?")
    assert next(e for e in events(caplog) if e["event"] == "answer.refused")["reason"] == "invalid_citations"

    caplog.clear()
    FakeGemini(monkeypatch, [RuntimeError("private provider details")])
    with pytest.raises(RuntimeError):
        agent.ask(settings, "Skin di Galio?")
    assert events(caplog)[-1]["event"] == "request.failed"
    assert "private provider details" not in caplog.text


# Regression from a real run: the model found the T1 sections, then "answered" in `reason` without reading.
T1_SEARCH = {"action": "search", "reason": "Searching for information regarding T1 team skins release dates.",
             "query": "T1 skins release date"}
T1_EARLY_ANSWER = {"action": "answer", "reason": "Le skin della linea T1 sono state rilasciate con la Patch 26.14, "
                                                 "pubblicata il 14 luglio 2026."}


def test_answer_before_reading_sends_the_agent_back_to_read(settings, wiki, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    patch = "knowledge/patches/26.14.md"
    gemini = FakeGemini(monkeypatch, [
        T1_SEARCH, T1_EARLY_ANSWER,
        {"action": "read", "reason": "Skin and date.", "path": patch,
         "sections": [section_id(wiki, patch, "T1 Galio"), section_id(wiki, patch, "Patch Highlights")]},
        {"action": "answer", "reason": "Read."},
        {"answer": "Le skin T1 sono disponibili dal 15 luglio 2026 [2], patch 26.14 [1].", "citations": [1, 2],
         "supported": True},
    ])

    result = agent.ask(settings, "quando sono uscite le skin dei t1?")

    assert result["sources"] == [
        dict(number=2, path=patch, section="Patch Highlights"),
        dict(number=1, path=patch, section="Upcoming Skins & Chromas / T1 Galio"),
    ]  # inline citation order
    assert gemini.steps()[2]["trail"][-1]["observation"]["verdict"] == agent.NOTHING_READ
    log = events(caplog)
    assert next(e for e in log if e["event"] == "answer.rejected")["reason"] == "nothing_read"
    assert not [e for e in log if e["event"] == "answer.refused"]
    assert "15 luglio" in result["answer"]


def test_insistent_early_answer_reads_the_search_matches(settings, wiki, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    gemini = FakeGemini(monkeypatch, [
        T1_SEARCH, *[T1_EARLY_ANSWER] * (agent.MAX_ANSWER_RETRIES + 1),
        {"answer": "Patch 26.14 [1].", "citations": [1], "supported": True},
    ])

    result = agent.ask(settings, "quando sono uscite le skin dei t1?")

    assert result["sources"] and result["sources"][0]["number"] == 1
    records = gemini.calls[-1][1]["records"]
    assert any("T1 Galio" in r["heading"] for r in records)
    assert any(e.get("fallback") == "read_search_matches" for e in events(caplog))


def test_agent_cannot_repeat_a_rejected_answer_without_reading_more(settings, wiki, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=agent.logger.name)
    patch = "knowledge/patches/26.14.md"
    unsupported = {"answer": "", "citations": [], "supported": False, "reason": "Who is missing."}
    stop = {"action": "answer", "reason": "Again."}
    gemini = FakeGemini(monkeypatch, [
        {"action": "read", "reason": "Skin.", "path": "facts/champions/Galio.md"}, stop, unsupported,
        stop,  # rejected without calling the answer model: nothing new was read
        {"action": "read", "reason": "Other page.", "path": patch, "sections": [section_id(wiki, patch, "T1 Galio")]},
        stop, {"answer": "T1 Galio [2].", "citations": [2], "supported": True},
    ])

    assert agent.ask(settings, "Chi è T1 Galio?")["sources"][0]["number"] == 2
    assert gemini.steps()[3]["trail"][-1]["observation"]["verdict"] == agent.NOTHING_NEW
    assert [schema for schema, _ in gemini.calls].count("Answer") == 2
    assert any(e.get("reason") == "nothing_new_read" for e in events(caplog) if e["event"] == "answer.rejected")


def test_first_read_of_a_page_lists_its_other_sections(settings, wiki, monkeypatch):
    patch = "knowledge/patches/26.14.md"
    galio = section_id(wiki, patch, "T1 Galio")
    gemini = FakeGemini(monkeypatch, [
        {"action": "read", "reason": "Skin.", "path": patch, "sections": [galio]},
        {"action": "read", "reason": "Again.", "path": patch, "sections": [galio]},
        {"action": "answer", "reason": "Read."},
        {"answer": "T1 Galio [1].", "citations": [1], "supported": True},
    ])
    agent.ask(settings, "T1 Galio?")
    first, second = (t["observation"] for t in gemini.steps()[2]["trail"])
    assert "Patch 26.14 Notes / Patch Highlights" in [s["heading"] for s in first["other_sections"]]
    assert "other_sections" not in second


def test_agent_retries_when_inline_citations_are_omitted(settings, wiki, monkeypatch):
    patch = "knowledge/patches/26.14.md"
    galio, highlights = section_id(wiki, patch, "T1 Galio"), section_id(wiki, patch, "Patch Highlights")
    gemini = FakeGemini(monkeypatch, [
        {"action": "read", "reason": "Skin and date.", "path": patch, "sections": [galio, highlights]},
        {"action": "answer", "reason": "Read."},
        {"answer": "T1 Galio esce il 15 luglio 2026.", "citations": [1, 2], "supported": True},
        {"answer": "La skin T1 Galio [1] esce il 15 luglio 2026 [2].", "citations": [1, 2], "supported": True},
    ])

    result = agent.ask(settings, "Quando esce T1 Galio?")

    assert result["answer"] == "La skin T1 Galio [1] esce il 15 luglio 2026 [2]."
    assert result["sources"] == [
        dict(number=1, path=patch, section="Upcoming Skins & Chromas / T1 Galio"),
        dict(number=2, path=patch, section="Patch Highlights"),
    ]
    assert "citation_feedback" in gemini.calls[-1][1]
