import json


def recent_versions(payload: bytes) -> list[str]:
    """Decode versions.json and return its first ten entries in feed order."""
    feed = json.loads(payload)
    if not isinstance(feed, list) or len(feed) < 10:
        raise ValueError("Expected a Data Dragon list with at least ten versions.")
    versions = feed[:10]
    if not all(isinstance(version, str) and version.strip() for version in versions):
        raise ValueError("Expected non-empty Data Dragon version strings.")
    return versions
