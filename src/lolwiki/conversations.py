"""Persistent chat conversations (assistant layer D) stored in their own DuckDB file.

The conversation store is deliberately separate from the catalog database
(`database_path`): that file belongs to the deterministic pipeline and is only
opened read-only by the API, while this one is written on every chat turn.
DuckDB allows a single writing process per file, so run the API with one worker.
"""

import json
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path

import duckdb

TITLE_MAX = 80
SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations(
    id VARCHAR PRIMARY KEY,
    title VARCHAR NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
-- No FOREIGN KEY: DuckDB cannot delete a parent row in the same transaction that
-- removes its children, so referential integrity is enforced by this module.
CREATE TABLE IF NOT EXISTS messages(
    id VARCHAR PRIMARY KEY,
    conversation_id VARCHAR NOT NULL,
    seq INTEGER NOT NULL,
    role VARCHAR NOT NULL CHECK (role IN ('user', 'assistant')),
    content VARCHAR NOT NULL,
    sources JSON,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE (conversation_id, seq)
);
"""


class ConversationNotFound(LookupError):
    pass


def make_title(question: str) -> str:
    title = " ".join(question.split())
    return title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1].rstrip() + "…"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _summary(row) -> dict:
    id_, title, created, updated, count = row
    return dict(id=id_, title=title, created_at=_iso(created), updated_at=_iso(updated),
                message_count=count)


class ConversationStore:
    """Thread-safe facade over one DuckDB connection (FastAPI runs sync routes in a pool)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = duckdb.connect(str(path))
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _cursor(self):
        # A cursor is an independent connection to the same database, safe per thread.
        return self._db.cursor()

    def list_conversations(self, limit: int = 50, offset: int = 0, query: str | None = None) -> list[dict]:
        sql = """SELECT c.id, c.title, c.created_at, c.updated_at, count(m.id)
                 FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id
                 {where} GROUP BY ALL ORDER BY c.updated_at DESC, c.id LIMIT ? OFFSET ?"""
        params: list = []
        where = ""
        if query and query.strip():
            where = "WHERE c.title ILIKE ? ESCAPE '\\'"
            escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{escaped}%")
        with self._cursor() as cur:
            rows = cur.execute(sql.format(where=where), [*params, limit, offset]).fetchall()
        return [_summary(r) for r in rows]

    def summary(self, conversation_id: str) -> dict:
        with self._cursor() as cur:
            row = cur.execute(
                """SELECT c.id, c.title, c.created_at, c.updated_at, count(m.id)
                   FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id
                   WHERE c.id = ? GROUP BY ALL""", [conversation_id]).fetchone()
        if not row:
            raise ConversationNotFound(conversation_id)
        return _summary(row)

    def get(self, conversation_id: str) -> dict:
        conversation = self.summary(conversation_id)
        with self._cursor() as cur:
            rows = cur.execute(
                """SELECT id, role, content, sources, created_at FROM messages
                   WHERE conversation_id = ? ORDER BY seq""", [conversation_id]).fetchall()
        conversation["messages"] = [
            dict(id=i, role=role, content=content, sources=json.loads(src) if src else [],
                 created_at=_iso(created))
            for i, role, content, src, created in rows]
        return conversation

    def history(self, conversation_id: str, limit: int) -> list[dict]:
        """Most recent `limit` messages, oldest first, for LLM context."""
        with self._cursor() as cur:
            rows = cur.execute(
                """SELECT role, content FROM (
                       SELECT seq, role, content FROM messages WHERE conversation_id = ?
                       ORDER BY seq DESC LIMIT ?) ORDER BY seq""",
                [conversation_id, limit]).fetchall()
        return [dict(role=role, content=content) for role, content in rows]

    def add_turn(self, conversation_id: str | None, question: str, answer: str,
                 sources: list[dict]) -> dict:
        """Atomically stores a question/answer pair, creating the conversation if needed."""
        now = datetime.now(UTC)
        user_id, assistant_id = str(uuid.uuid4()), str(uuid.uuid4())
        with self._lock, self._cursor() as cur:
            cur.execute("BEGIN")
            try:
                if conversation_id is None:
                    conversation_id = str(uuid.uuid4())
                    cur.execute("INSERT INTO conversations VALUES (?, ?, ?, ?)",
                                [conversation_id, make_title(question), now, now])
                    seq = 0
                else:
                    if not cur.execute("SELECT 1 FROM conversations WHERE id = ?",
                                       [conversation_id]).fetchone():
                        raise ConversationNotFound(conversation_id)
                    seq = cur.execute("SELECT coalesce(max(seq) + 1, 0) FROM messages WHERE conversation_id = ?",
                                      [conversation_id]).fetchone()[0]
                    cur.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", [now, conversation_id])
                cur.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", [
                    [user_id, conversation_id, seq, "user", question, None, now],
                    [assistant_id, conversation_id, seq + 1, "assistant", answer, json.dumps(sources), now],
                ])
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
        stamp = _iso(now)
        return dict(
            conversation=self.summary(conversation_id),
            messages=[dict(id=user_id, role="user", content=question, sources=[], created_at=stamp),
                      dict(id=assistant_id, role="assistant", content=answer, sources=sources,
                           created_at=stamp)])

    def rename(self, conversation_id: str, title: str) -> dict:
        with self._lock, self._cursor() as cur:
            updated = cur.execute("UPDATE conversations SET title = ? WHERE id = ? RETURNING id",
                                  [make_title(title), conversation_id]).fetchone()
        if not updated:
            raise ConversationNotFound(conversation_id)
        return self.summary(conversation_id)

    def delete(self, conversation_id: str) -> None:
        with self._lock, self._cursor() as cur:
            cur.execute("BEGIN")
            try:
                cur.execute("DELETE FROM messages WHERE conversation_id = ?", [conversation_id])
                deleted = cur.execute("DELETE FROM conversations WHERE id = ? RETURNING id",
                                      [conversation_id]).fetchone()
                cur.execute("COMMIT")
            except BaseException:
                cur.execute("ROLLBACK")
                raise
        if not deleted:
            raise ConversationNotFound(conversation_id)


_stores: dict[Path, ConversationStore] = {}
_stores_lock = threading.Lock()


def get_store(path: Path) -> ConversationStore:
    """One store per database file for the whole process."""
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            store = _stores[path] = ConversationStore(path)
        return store


def close_stores() -> None:
    with _stores_lock:
        for store in _stores.values():
            store.close()
        _stores.clear()
