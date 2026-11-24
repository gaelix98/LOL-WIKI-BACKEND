import json

import pytest

from lolwiki.config import Settings
from lolwiki.patch_compiler import Change, Digest, compile_note


def test_compile_reuse_and_reject_bad_revision(tmp_path):
    settings = Settings(_env_file=None, raw_dir=tmp_path / "raw", wiki_dir=tmp_path / "wiki",
                        database_path=tmp_path / "db.duckdb")
    note = dict(patch="99.1", title="Test patch", date="2026-01-01", url="https://example.org/n")
    html = b'<div id="patch-notes-container">Test champion range increased.</div>'
    calls = []

    def generate(settings, article):
        calls.append(article)
        return Digest(changes=[Change(id=0, change="Range increased.",
                                      direction="buff", evidence="range increased")])

    path, cached = compile_note(settings, note, html, generate)
    assert not cached
    content = path.read_bytes()
    assert b"**Buff:** Range increased." in content and note["url"].encode() in content
    path.unlink()
    assert compile_note(settings, note, html, generate) == (path, True)
    assert path.read_bytes() == content and len(calls) == 1
    with pytest.raises(ValueError, match="evidence"):
        compile_note(settings, note, html.replace(b"increased", b"decreased"), generate)
    assert len(calls) == 3 and path.read_bytes() == content
    assert len(list(settings.raw_dir.rglob("*.html"))) == 2


def test_no_selection_cap_and_no_partial_publication(tmp_path):
    settings = Settings(_env_file=None, raw_dir=tmp_path / "raw", wiki_dir=tmp_path / "wiki",
                        database_path=tmp_path / "db.duckdb")
    note = dict(patch="99.1", title="Test", date="2026-01-01", url="https://example.org/n")
    body = "<h2>Champions</h2>" + "".join(
        f"<h3>Champion {i}</h3><p>Buff {i}</p><ul><li>Range: 1 ⇒ 2</li></ul>"
        for i in range(20)) + "<h2>Skins</h2><h4 class='skin-title'>Example skin</h4>"
    html = f"<div id='patch-notes-container'>{body}</div>".encode()

    def generate(settings, article):
        return Digest(changes=[Change(id=r["id"], change=r["text"], direction="unspecified",
                                      evidence=r["text"]) for r in json.loads(article)])

    def incomplete(settings, article):
        result = generate(settings, article)
        result.changes.pop()
        return result

    with pytest.raises(ValueError, match="incomplete"):
        compile_note(settings, note, html, incomplete)
    assert not settings.wiki_dir.exists()
    page, _ = compile_note(settings, note, html, generate)
    text = page.read_text(encoding="utf-8")
    assert text.count("### Champion ") == text.count("Range: 1 ⇒ 2") == 20
    assert "Example skin" in text
