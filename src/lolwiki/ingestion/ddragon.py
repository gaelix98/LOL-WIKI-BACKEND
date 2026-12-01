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


def season_versions(payload: bytes) -> list[str]:
    """Every version of the newest season (same major, e.g. 16.x for 2026), newest first.

    Riot: there may be several builds per patch; use the most recent one, so only the first
    (newest) version of each major.minor is kept.
    """
    feed = json.loads(payload)
    if not isinstance(feed, list) or not feed or not all(isinstance(v, str) for v in feed):
        raise ValueError("Expected a Data Dragon list of versions.")
    major = feed[0].split(".")[0]
    selected, patches = [], set()
    for version in feed:
        parts = version.split(".")
        if parts[0] != major or len(parts) < 2 or not all(p.isdigit() for p in parts):
            continue
        if (patch := ".".join(parts[:2])) not in patches:
            patches.add(patch)
            selected.append(version)
    return selected
