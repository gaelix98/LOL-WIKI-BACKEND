import json

import pytest

from lolwiki.ingestion.ddragon import recent_versions, season_versions


def test_first_ten_versions_in_feed_order():
    feed = [f"16.{n}.1" for n in range(12, 0, -1)]
    assert recent_versions(json.dumps(feed).encode()) == feed[:10]


def test_season_keeps_newest_build_per_patch_of_current_major():
    feed = ["16.3.1", "16.2.2", "16.2.1", "16.1.1", "15.24.1", "lolpatch_7.20"]
    assert season_versions(json.dumps(feed).encode()) == ["16.3.1", "16.2.2", "16.1.1"]


@pytest.mark.parametrize("feed", [{}, ["1.0.0"] * 9, ["1.0.0"] * 9 + [None]])
def test_rejects_unusable_index(feed):
    with pytest.raises(ValueError):
        recent_versions(json.dumps(feed).encode())
