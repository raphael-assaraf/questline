"""Pack a recording for a render that happens somewhere else.

The record is the durable half of a session: the manifest, the event
log, the frames, the accessibility snapshots, and the response bodies
the tap saved. The film, the poster, the report, and timeline.json are
made FROM the record, so the bundle leaves them out; a runner that
unpacks record.tgz builds the same artifacts the local renderer builds.

  .venv/bin/python -m runner.bundle data/watch/<session-dir>
"""

from __future__ import annotations

import sys
import tarfile
from pathlib import Path

# The upload grant caps record.tgz at the same number (see the ALLOWED
# map in web/app/api/cli/upload-grant/route.ts). Refusing here gives the
# user the message before the upload, rather than a 413.
MAX_BYTES = 400_000_000

FILES = ("manifest.json", "events.jsonl", "session.jsonl")
DIRS = ("frames", "ax", "bodies")


def _members(session_dir: Path) -> list[tuple[Path, str]]:
    """The record, as (file, name inside the archive) pairs."""
    out: list[tuple[Path, str]] = []
    for name in FILES:
        path = session_dir / name
        if path.is_file():
            out.append((path, name))
    for name in DIRS:
        directory = session_dir / name
        if not directory.is_dir():
            continue
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                out.append((path, str(path.relative_to(session_dir))))
    return out


def make_bundle(session_dir: Path) -> Path:
    """Write <session_dir>/record.tgz and return its path."""
    session_dir = Path(session_dir)
    if not (session_dir / "manifest.json").is_file():
        sys.exit(f"qa cloud-render: no manifest.json in {session_dir}")

    members = _members(session_dir)
    raw = sum(path.stat().st_size for path, _ in members)
    cap_mb = MAX_BYTES // 1_000_000
    if raw > MAX_BYTES:
        # Frames are PNG, so the archive lands within a few percent of
        # the raw total. Refuse before spending minutes on the pack.
        sys.exit(
            f"qa cloud-render: the record in {session_dir} is "
            f"{raw / 1_000_000:.0f} MB; the cap is {cap_mb} MB. Record a "
            f"shorter session, or render this one where it was recorded."
        )

    out = session_dir / "record.tgz"
    # Level 1: the frames are already compressed and carry the bulk, so
    # a slow level buys a rounding error. The JSON still shrinks.
    with tarfile.open(out, "w:gz", compresslevel=1) as tar:
        for path, arcname in members:
            tar.add(path, arcname=arcname)

    size = out.stat().st_size
    if size > MAX_BYTES:
        out.unlink()
        sys.exit(
            f"qa cloud-render: record.tgz came to {size / 1_000_000:.0f} MB; "
            f"the cap is {cap_mb} MB. Record a shorter session, or render "
            f"this one where it was recorded."
        )
    print(f"[bundle] record.tgz {size / 1_000_000:.1f} MB, {len(members)} files")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    make_bundle(Path(sys.argv[1]))
