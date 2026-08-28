"""qa push — upload a watch session to the deployed dashboard.

Uploads summary.json (computed here, the sessions-list row), manifest.json,
and the artifacts to Vercel Blob under watch/<id>/. Needs
BLOB_READ_WRITE_TOKEN in the environment or in .env at the repo root.

  .venv/bin/python -m runner.push data/watch/<session-dir>
"""

from __future__ import annotations

import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BLOB_API = "https://blob.vercel-storage.com"

ERROR_KINDS = {"http_error", "pageerror", "requestfailed", "console"}
ARTIFACTS = (
    "film.webm",
    "film.gif",
    "film.webp",
    "film.vtt",
    "demo.mp4",
    "poster.jpg",
    "report.html",
    "manifest.json",
    "timeline.json",
    "session.jsonl",
    "findings.json",
    "SUMMARY.md",
)


def body_files(session_dir: Path) -> list[tuple[str, int]]:
    """The captured response bodies, as (upload name, size) pairs.

    The tap writes one JSON file per captured response into bodies/.
    They upload under the same watch/<id>/ prefix as the artifacts, so
    a published film can show the payload behind a request.
    """
    d = session_dir / "bodies"
    if not d.is_dir():
        return []
    return [
        (f"bodies/{p.name}", p.stat().st_size)
        for p in sorted(d.glob("*.json"))
        if p.is_file()
    ]


def _cred() -> dict | None:
    p = Path.home() / ".qa-agent" / "credentials.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (ValueError, OSError):
        return None


def _grant(cred: dict, sid: str, files: list[tuple[str, int]],
           soft: bool = False) -> dict[str, str]:
    """Scoped upload tokens from the account, one per artifact.

    The store-wide token never leaves our server; qa push holds only
    fifteen-minute tokens for watch/<sid>/<name>. A 409 means the id
    belongs to another workspace.
    """
    base = cred.get("base", "https://app.questline.ai")
    req = urllib.request.Request(
        f"{base}/api/cli/upload-grant",
        data=json.dumps({
            "id": sid,
            "files": [{"name": n, "size": s} for n, s in files],
        }).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cred.get('token', '')}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read()).get("tokens", {})
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("error", "")
        except (ValueError, OSError):
            pass
        if e.code in (409, 413):
            if soft:
                # An optional set of files. Losing them is not a reason
                # to lose the film, and one zero-byte payload used to
                # abort the whole publish before an artifact moved.
                print(f"[push] {detail or e.code}; publishing without them",
                      flush=True)
                return {}
            sys.exit(f"qa push: {detail or e.code}")
        if e.code == 401:
            print("[push] the stored token no longer works; run qa login", flush=True)
        return {}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"[push] grant request failed ({str(e)[:60]}); trying the local token", flush=True)
        return {}


def _token() -> str:
    tok = os.environ.get("BLOB_READ_WRITE_TOKEN")
    if not tok:
        env = Path(__file__).resolve().parent.parent / ".env"
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith("BLOB_READ_WRITE_TOKEN="):
                    tok = line.split("=", 1)[1].strip()
    if not tok:
        sys.exit("qa push: not signed in. Run qa login once, then push again.")
    return tok


def _put(token: str, pathname: str, data: bytes, content_type: str) -> str:
    req = urllib.request.Request(
        f"{BLOB_API}/{pathname}",
        data=data,
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": content_type,
            "x-api-version": "7",
            "x-vercel-blob-access": "private",
            "x-add-random-suffix": "0",
            "x-allow-overwrite": "1",
        },
    )
    # The blob API flakes (502s, TLS handshake timeouts); an upload is
    # idempotent with overwrite on, so retry with backoff before giving up.
    last: Exception | None = None
    for attempt in range(4):
        if attempt:
            time.sleep(3 * attempt)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                body = json.loads(r.read())
            return body.get("url", "")
        except urllib.error.HTTPError as e:
            if e.code < 500:
                raise
            last = e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
        print(f"[push] retry {attempt + 1} for {pathname}: {last}", flush=True)
    raise RuntimeError(f"upload of {pathname} failed after retries: {last}")


def _counts(events: list[dict]) -> tuple[int, int]:
    clicks = sum(1 for e in events if e.get("kind") == "input" and e.get("k") == "c")
    errors = 0
    for e in events:
        if e.get("kind") not in ERROR_KINDS:
            continue
        if e.get("kind") == "requestfailed" and e.get("blocked_reason"):
            continue
        errors += 1
    return clicks, errors


def push(session_dir: Path) -> None:
    man_path = session_dir / "manifest.json"
    if not man_path.exists():
        sys.exit(f"qa push: no manifest.json in {session_dir}")
    sid = session_dir.name
    man = json.loads(man_path.read_text())
    from runner.style import check
    check(man.get("title", ""), what="title")
    check(man.get("notes", ""), what="notes")
    clicks, errors = _counts(man.get("events", []))

    present = [
        (name, (session_dir / name).stat().st_size)
        for name in ARTIFACTS
        if (session_dir / name).exists()
    ]
    bodies = [(n, s) for n, s in body_files(session_dir) if s > 0]

    # Account first: scoped tokens from the grant endpoint. The local
    # store-wide token is the owner's fallback for this repo only.
    cred = _cred()
    grants: dict[str, str] = {}
    if cred:
        grants = _grant(cred, sid, present + [("summary.json", 4096)])
        if grants:
            who = cred.get('email') or 'your account'
            print(f'[push] publishing as {who}')
            # The bodies ask in a second call. A server that does not
            # know them answers 400, and the film publishes without
            # them rather than failing.
            if bodies:
                body_grants = _grant(cred, sid, bodies, soft=True)
                if body_grants:
                    grants.update(body_grants)
                else:
                    print(f"[push] no grant for {len(bodies)} response payloads; skipped")
                    bodies = []
    token = "" if grants else _token()

    def _tok_for(name: str) -> str:
        return grants.get(name, token)

    urls: dict[str, str] = {}
    for name, size in present + bodies:
        ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
        try:
            urls[name] = _put(_tok_for(name), f"watch/{sid}/{name}",
                              (session_dir / name).read_bytes(), ctype)
        except urllib.error.HTTPError as e:
            sys.exit(f"qa push: upload of {name} failed: {e.code} {e.read()[:200]!r}")
        if not name.startswith("bodies/"):
            print(f"[push] {name} ({size // 1024} KB)")
    if bodies:
        print(f"[push] {len(bodies)} response payloads")

    summary = {
        "schema": 1,
        "id": sid,
        "url": man["url"],
        "title": man.get("title", ""),
        "notes": man.get("notes", ""),
        "started_at": man["started_at"],
        "ended_at": man["ended_at"],
        "frames": len(man.get("frames", [])),
        "clicks": clicks,
        "errors": errors,
        "has_film": "film.webm" in urls,
        "has_gif": "film.gif" in urls,
        # Only a session published after the payload upload shipped has
        # these in the store. Without the flag the page linked files
        # that were never uploaded, for every session recorded before
        # today.
        "bodies": sorted(n.split("/", 1)[1] for n in urls if n.startswith("bodies/")),
        "has_demo": "demo.mp4" in urls,
        "film_url": urls.get("film.webm"),
        "gif_url": urls.get("film.gif"),
        "poster_url": urls.get("poster.jpg"),
    }
    # Render cost, when the recorder measured it. Sessions recorded
    # before that carry neither key, so the field stays out.
    for key in ("render_s", "film_s"):
        if man.get(key) is not None:
            summary[key] = man[key]
    _put(
        _tok_for("summary.json"),
        f"watch/{sid}/summary.json",
        json.dumps(summary).encode(),
        "application/json",
    )
    print(f"[push] summary.json — session {sid} published")
    print(f"[push] watch  https://app.questline.ai/watch/{sid}")
    print(f"[push] embed  [![session film](https://app.questline.ai/api/watch/{sid}/film.gif)](https://app.questline.ai/watch/{sid})")

    # Attach the session to the signed-in account (the metering spine).
    # Publishing works without an account; attaching is what makes the
    # session yours in the dashboard and counts usage.
    cred_path = Path.home() / ".qa-agent" / "credentials.json"
    if cred_path.exists():
        try:
            cred = json.loads(cred_path.read_text())
            req = urllib.request.Request(
                f"{cred.get('base', 'https://app.questline.ai')}/api/cli/session",
                data=json.dumps({
                    "id": sid,
                    "title": man.get("title", ""),
                    "url": man.get("url", ""),
                    "schema": man.get("schema", 1),
                }).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {cred.get('token', '')}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                body = json.loads(r.read())
            print(f"[push] attached to {body.get('user', 'your account')}")
        except (urllib.error.URLError, ValueError, OSError) as e:
            print(f"[push] not attached to an account ({str(e)[:60]}); run qa login")
    else:
        print("[push] tip: run qa login once to attach sessions to your account")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    push(Path(sys.argv[1]))
