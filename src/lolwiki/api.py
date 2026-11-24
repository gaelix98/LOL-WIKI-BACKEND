from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, HTMLResponse
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field

from lolwiki.agent import ask
from lolwiki.catalog import status
from lolwiki.config import get_settings
from lolwiki.conversations import ConversationNotFound, ConversationStore, close_stores, get_store
from lolwiki.entities import EntityNotFound, entity_profile
from lolwiki.retrieval import pages, search


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    close_stores()


app = FastAPI(title="LoL Knowledge Wiki", lifespan=lifespan)


class Question(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class Source(BaseModel):
    number: int
    path: str


class Message(BaseModel):
    id: str
    role: Literal["user", "assistant"]
    content: str
    sources: list[Source]
    created_at: datetime


class ConversationSummary(BaseModel):
    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int


class Conversation(ConversationSummary):
    messages: list[Message]


class Turn(BaseModel):
    """A stored question/answer pair and the updated conversation summary."""
    conversation: ConversationSummary
    messages: list[Message]


class Rename(BaseModel):
    title: str = Field(min_length=1, max_length=200, pattern=r"\S")


EntityKind = Literal["champions", "items", "runes", "summoner-spells"]


class FieldChange(BaseModel):
    field: str = Field(description='Flattened facts path, e.g. "W / Cooldown" or "Stats / hp".')
    change: Literal["changed", "added", "removed"]
    before: Any = None
    after: Any = None


class NoteItem(BaseModel):
    context: str | None = Field(None, description="Heading path inside the source page.")
    text: str


class NoteGroup(BaseModel):
    group: str = Field(description="Section such as a game mode (Summoner's Rift / Main Game, ARAM…).")
    items: list[NoteItem]


class HistoryEntry(BaseModel):
    version: str = Field(description="Data Dragon version or game patch, depending on the track source.")
    event: Literal["introduced", "changed", "removed", "mentioned"]
    path: str | None = Field(None, description="Wiki page backing this entry.")
    published_at: datetime | None = None
    changes: list[FieldChange] = []
    notes: list[NoteGroup] = []


class HistoryTrack(BaseModel):
    source: str = Field(description='"ddragon" (computed data diffs), "patch_notes"; more sources (e.g. lore) may be added.')
    coverage: list[str] = Field(description="Versions or patches that were checked, oldest first.")
    entries: list[HistoryEntry] = Field(description="Newest first.")


class EntityState(BaseModel):
    version: str = Field(description="Latest Data Dragon version containing the entity.")
    latest_catalog: str = Field(description="Latest imported Data Dragon version overall.")
    path: str
    facts: dict[str, Any]


class Entity(BaseModel):
    kind: EntityKind
    id: str
    name: str
    locale: str
    current: EntityState
    history: list[HistoryTrack]


def conversation_store() -> ConversationStore:
    return get_store(get_settings().conversations_db_path)


Store = Annotated[ConversationStore, Depends(conversation_store)]
NOT_FOUND = {404: {"description": "Conversation not found"}}


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/api/status")
def state():
    return status(get_settings())


@app.get("/api/wiki")
def wiki():
    return pages(get_settings().wiki_dir)


@app.get("/api/champions")
def champions():
    s = get_settings()
    version = status(s)["version"]
    return sorted(p.stem for p in (s.wiki_dir / "facts" / str(version) /
                  s.ddragon_locale / "champions").glob("*.md"))


@app.get("/api/wiki/{page:path}", response_class=HTMLResponse)
def read(page: str):
    root = get_settings().wiki_dir.resolve()
    path = (root / page).resolve()
    if not path.is_relative_to(root) or path.suffix != ".md" or not path.is_file():
        raise HTTPException(404, "Wiki page not found.")
    return MarkdownIt("commonmark", {"html": False}).enable("table").render(path.read_text(encoding="utf-8"))


@app.get("/api/search")
def find(q: str = Query(min_length=1, max_length=500)):
    return search(get_settings().wiki_dir, q)


@app.get("/api/entities/{kind}/{entity_id}", response_model=Entity,
         responses={404: {"description": "Entity not found"}})
def entity(kind: EntityKind, entity_id: str):
    """Current facts of a champion/item/rune/summoner spell and its history per source."""
    try:
        return entity_profile(get_settings(), kind, entity_id)
    except EntityNotFound:
        raise HTTPException(404, "Entity not found.") from None
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


@app.post("/api/chat")
def chat(data: Question):
    """Stateless single question (kept for the bundled UI); see /api/conversations."""
    try:
        return ask(get_settings(), data.question)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None


def answer(store: ConversationStore, conversation_id: str | None, question: str) -> dict:
    s = get_settings()
    history = store.history(conversation_id, s.chat_history_messages) if conversation_id else []
    try:
        reply = ask(s, question, history)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None
    # The turn is stored only once the answer exists, so failed questions leave no trace.
    return store.add_turn(conversation_id, question, reply["answer"], reply["sources"])


@app.get("/api/conversations", response_model=list[ConversationSummary])
def list_conversations(store: Store, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                       q: str | None = Query(None, max_length=200)):
    return store.list_conversations(limit, offset, q)


@app.post("/api/conversations", response_model=Turn, status_code=201)
def start_conversation(data: Question, store: Store):
    """Asks the first question and creates the conversation, titled after it."""
    return answer(store, None, data.question)


@app.get("/api/conversations/{conversation_id}", response_model=Conversation, responses=NOT_FOUND)
def read_conversation(conversation_id: str, store: Store):
    try:
        return store.get(conversation_id)
    except ConversationNotFound:
        raise HTTPException(404, "Conversation not found.") from None


@app.post("/api/conversations/{conversation_id}/messages", response_model=Turn, status_code=201,
          responses=NOT_FOUND)
def continue_conversation(conversation_id: str, data: Question, store: Store):
    """Asks a follow-up; recent messages are given to the LLM as context."""
    try:
        store.summary(conversation_id)
        return answer(store, conversation_id, data.question)
    except ConversationNotFound:
        raise HTTPException(404, "Conversation not found.") from None


@app.patch("/api/conversations/{conversation_id}", response_model=ConversationSummary,
           responses=NOT_FOUND)
def rename_conversation(conversation_id: str, data: Rename, store: Store):
    try:
        return store.rename(conversation_id, data.title)
    except ConversationNotFound:
        raise HTTPException(404, "Conversation not found.") from None


@app.delete("/api/conversations/{conversation_id}", status_code=204, responses=NOT_FOUND)
def delete_conversation(conversation_id: str, store: Store):
    try:
        store.delete(conversation_id)
    except ConversationNotFound:
        raise HTTPException(404, "Conversation not found.") from None
    return Response(status_code=204)
