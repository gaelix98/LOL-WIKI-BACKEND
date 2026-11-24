import pytest

from lolwiki.config import get_settings


@pytest.fixture(autouse=True)
def _fresh_settings():
    # Settings are cached; clear the cache so monkeypatched env vars are honoured.
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
