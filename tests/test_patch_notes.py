from lolwiki.ingestion.patch_notes import ArchiveCards, Note, recent_notes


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
