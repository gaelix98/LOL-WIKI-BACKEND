import re
from html.parser import HTMLParser
from typing import TypedDict
from urllib.parse import urljoin

ARCHIVE = "https://www.leagueoflegends.com/en-us/news/tags/patch-notes/"


class Note(TypedDict):
    patch: str
    title: str
    date: str
    url: str


class ArchiveCards(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.cards: list[Note] = []
        self.current: Note | None = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "a":
            self.current = None
            title = fields.get("aria-label") or ""
            href = fields.get("href") or ""
            match = re.fullmatch(r"(?:League of Legends )?Patch (\d+\.\d+) Notes", title, re.I)
            if match and href.startswith("/en-us/news/game-updates/"):
                self.current = Note(patch=match[1], title=title, date="", url=urljoin(ARCHIVE, href))
        elif tag == "time" and self.current is not None:
            self.current["date"] = fields.get("datetime") or ""

    def handle_endtag(self, tag):
        if tag == "a" and self.current is not None:
            if self.current["date"]:
                self.cards.append(self.current)
            self.current = None


def recent_notes(cards: list[Note]) -> list[Note]:
    """Keep the first ten distinct article URLs in archive order."""
    selected: list[Note] = []
    seen: set[str] = set()
    for card in cards:
        if card["url"] in seen:
            continue
        seen.add(card["url"])
        selected.append(card)
        if len(selected) == 10:
            break
    return selected
