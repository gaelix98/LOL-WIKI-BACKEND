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


# Riot used both slugs in 2026 (26.1–26.3: "patch-26-1-notes", later "league-of-legends-patch-26-4-notes").
ARTICLE_SLUGS = ("league-of-legends-patch-{season}-{number}-notes", "patch-{season}-{number}-notes")
ARTICLE_BASE = "https://www.leagueoflegends.com/en-us/news/game-updates/"


def article_note(patch: str, url: str, html: str) -> Note:
    """Index entry from an article page: publication date from its JSON-LD (or <time>), title from og:title."""
    date = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html) or re.search(r'<time[^>]*datetime="([^"]+)"', html)
    title = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', html)
    if not date:
        raise ValueError(f"Patch {patch}: publication date not found in {url}.")
    return Note(patch=patch, title=title[1] if title else f"Patch {patch} Notes", date=date[1], url=url)


def season_notes(cards: list[Note], since: str, fetch_html) -> list[Note]:
    """Every patch article published on/after `since` (YYYY-MM-DD), newest first.

    The archive lists only the latest articles; older patches of the same season are found by
    probing the article slugs Riot uses, from the oldest archived patch down to N.1.
    """
    notes = {card["patch"]: card for card in reversed(recent_notes_all(cards))}  # newest card wins
    seasons = {patch.split(".")[0] for patch in notes}
    for season in seasons:
        oldest = min(int(p.split(".")[1]) for p in notes if p.split(".")[0] == season)
        for number in range(oldest - 1, 0, -1):
            patch = f"{season}.{number}"
            for slug in ARTICLE_SLUGS:
                url = ARTICLE_BASE + slug.format(season=season, number=number)
                html = fetch_html(url)
                if html is not None:
                    notes[patch] = article_note(patch, url, html)
                    break
    selected = [note for note in notes.values() if note["date"][:10] >= since]
    return sorted(selected, key=lambda n: tuple(map(int, n["patch"].split("."))), reverse=True)


def recent_notes_all(cards: list[Note]) -> list[Note]:
    """Distinct archive cards in archive order (no limit)."""
    seen: set[str] = set()
    result = []
    for card in cards:
        if card["url"] not in seen:
            seen.add(card["url"])
            result.append(card)
    return result
