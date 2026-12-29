import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from lolwiki import agent
from lolwiki.api import app
from lolwiki.config import get_settings
from lolwiki.conversations import close_stores, get_store


@pytest.fixture
def api(tmp_path, monkeypatch):
    wiki = tmp_path / "wiki"
    (wiki / "facts").mkdir(parents=True)
    (wiki / "facts" / "Example.md").write_text("# Example\n\n## Stats\n\n- attackrange: 550\n")
    for var, value in {"WIKI_DIR": wiki, "DATABASE_PATH": tmp_path / "db.duckdb",
                       "CONVERSATIONS_DB_PATH": tmp_path / "chat.duckdb",
                       "GEMINI_API_KEY": "test-only"}.items():
        monkeypatch.setenv(var, str(value))

    calls: list[dict] = []

    class Client:
        def __init__(self, **kwargs):
            self.models = SimpleNamespace(generate_content=self.generate)

        def generate(self, *, contents, config, **kwargs):
            calls.append(dict(schema=config.response_schema.__name__, contents=json.loads(contents)))
            if config.response_schema is agent.Step:
                read = bool(json.loads(contents)["records_read"])
                reply = ({"action": "answer", "reason": "Enough."} if read else
                         {"action": "read", "reason": "Stats.", "path": "facts/Example.md"})
            else:
                reply = {"answer": "Attack range is 550 [1].", "citations": [1], "supported": True}
            return SimpleNamespace(text=json.dumps(reply))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(agent.genai, "Client", Client)
    with TestClient(app) as client:
        yield client, calls
    close_stores()


def test_conversation_lifecycle(api):
    client, calls = api

    created = client.post("/api/conversations", json={"question": "What is   Example's range?"})
    assert created.status_code == 201
    turn = created.json()
    conversation = turn["conversation"]
    assert conversation["title"] == "What is Example's range?"
    assert conversation["message_count"] == 2
    assert [m["role"] for m in turn["messages"]] == ["user", "assistant"]
    assert turn["messages"][1]["sources"] == [{"number": 1, "path": "facts/Example.md", "section": "Stats"}]
    assert calls[0]["contents"]["question"] == "What is   Example's range?"
    assert "conversation" not in calls[0]["contents"]  # no history on the first turn

    follow = client.post(f"/api/conversations/{conversation['id']}/messages", json={"question": "And its cost?"})
    assert follow.status_code == 201
    plan_input = calls[3]["contents"]  # read, answer decision and answer per turn
    assert plan_input["question"] == "And its cost?"
    assert [m["role"] for m in plan_input["conversation"]] == ["user", "assistant"]
    assert plan_input["conversation"][1]["content"] == "Attack range is 550."  # old citations stripped

    detail = client.get(f"/api/conversations/{conversation['id']}").json()
    assert [m["content"] for m in detail["messages"]][::2] == ["What is   Example's range?", "And its cost?"]
    assert detail["message_count"] == 4

    renamed = client.patch(f"/api/conversations/{conversation['id']}", json={"title": "Range"})
    assert renamed.json()["title"] == "Range"
    assert client.patch(f"/api/conversations/{conversation['id']}", json={"title": "  "}).status_code == 422

    client.post("/api/conversations", json={"question": "Second chat"})
    listed = client.get("/api/conversations").json()
    assert [c["title"] for c in listed] == ["Second chat", "Range"]  # most recently updated first
    assert [c["title"] for c in client.get("/api/conversations", params={"q": "rang"}).json()] == ["Range"]
    assert client.get("/api/conversations", params={"q": "100%"}).json() == []

    assert client.delete(f"/api/conversations/{conversation['id']}").status_code == 204
    assert client.get(f"/api/conversations/{conversation['id']}").status_code == 404
    assert client.delete(f"/api/conversations/{conversation['id']}").status_code == 404


def test_failed_answers_are_not_stored(api, monkeypatch):
    client, calls = api
    assert client.post("/api/conversations/missing/messages", json={"question": "Hi"}).status_code == 404
    assert calls == []  # unknown conversations never reach the LLM

    def broken(*args, **kwargs):
        raise ValueError("Gemini returned HTTP 429; check key, model and quota.")

    monkeypatch.setattr("lolwiki.api.ask", broken)
    reply = client.post("/api/conversations", json={"question": "Hi"})
    assert reply.status_code == 503
    assert "429" in reply.json()["detail"]
    assert client.get("/api/conversations").json() == []


def test_conversations_survive_restart(api):
    client, _ = api
    conversation_id = client.post("/api/conversations", json={"question": "Persist me"}).json()["conversation"]["id"]
    close_stores()
    reopened = get_store(get_settings().conversations_db_path)
    assert reopened.get(conversation_id)["messages"][1]["content"] == "Attack range is 550 [1]."
