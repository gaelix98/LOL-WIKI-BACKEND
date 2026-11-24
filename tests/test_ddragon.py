import json

import pytest

from lolwiki.ingestion.ddragon import recent_versions


def test_first_ten_versions_in_feed_order():
    feed = [f"16.{n}.1" for n in range(12, 0, -1)]
    assert recent_versions(json.dumps(feed).encode()) == feed[:10]


@pytest.mark.parametrize("feed", [{}, ["1.0.0"] * 9, ["1.0.0"] * 9 + [None]])
def test_rejects_unusable_index(feed):
    with pytest.raises(ValueError):
        recent_versions(json.dumps(feed).encode())
