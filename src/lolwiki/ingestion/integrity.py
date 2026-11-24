from pathlib import Path
import hashlib

def sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 hex digest of the exact bytes on disk."""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify_snapshot(path: Path, expected_sha256: str) -> None:
    """Raise ValueError on a digest mismatch; never modify the snapshot."""
    # TODO(you): confronta il digest del file con quello del primo download.
    if sha256_file(path) != expected_sha256:
        raise ValueError("Snapshot digest mismatch")
