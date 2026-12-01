from lolwiki.ingestion.patch_notes import ARTICLE_BASE, ArchiveCards, Note, recent_notes, season_notes


def test_archive_card():
    parser = ArchiveCards()
    parser.feed('<a href="/en-us/news/game-updates/example" aria-label="Patch 26.23 Notes">'
                '<time datetime="2026-11-17"></time></a>')
    assert parser.cards == [Note(patch="26.23", title="Patch 26.23 Notes", date="2026-11-17",
                                 url="https://www.leagueoflegends.com/en-us/news/game-updates/example")]


def test_ten_distinct_notes_in_archive_order():
    cards = [Note(patch=f"26.{n}", title=f"Patch 26.{n} Notes", date="2026-01-01",
                  url=f"https://example.test/{n}") for n in range(12, 0, -1)]
    assert recent_notes([cards[0], *cards]) == cards[:10]


def test_season_notes_probe_older_patches_with_both_slugs():
    cards = [Note(patch="26.4", title="Patch 26.4 Notes", date="2026-02-18T19:00:00.000Z", url="https://x/26-4")]
    pages = {  # 26.3 uses the short slug, 26.2 the long one, 26.1 was published in the previous year
        ARTICLE_BASE + "patch-26-3-notes": '<meta property="og:title" content="Patch 26.3 Notes">'
                                           '"datePublished":"2026-02-04T19:00:00.000Z"',
        ARTICLE_BASE + "league-of-legends-patch-26-2-notes": '<time datetime="2026-01-21T19:00:00.000Z">',
        ARTICLE_BASE + "patch-26-1-notes": '"datePublished":"2025-12-30T19:00:00.000Z"',
    }
    notes = season_notes(cards, "2026-01-01", pages.get)
    assert [(n["patch"], n["date"][:10], n["title"]) for n in notes] == [
        ("26.4", "2026-02-18", "Patch 26.4 Notes"), ("26.3", "2026-02-04", "Patch 26.3 Notes"),
        ("26.2", "2026-01-21", "Patch 26.2 Notes")]
    assert notes[1]["url"] == ARTICLE_BASE + "patch-26-3-notes"
