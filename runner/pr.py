"""qa pr — post a session to the pull request of the current branch.

Uploads the poster and the GIF to the public share repo
(github.com/<owner>/qa-agent-share) so they render inline in the comment,
then comments on the PR with the film link. Sharing to a PR is publishing:
only these two artifacts go public, never the manifest or the evidence.

  .venv/bin/python -m runner.pr data/watch/<session> [--repo owner/name] [--pr N]
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import urllib.request as _urllib_request
from pathlib import Path

SHARE_REPO_NAME = "qa-agent-share"
DASHBOARD = "https://app.questline.ai"


def _gh(*args: str, input_bytes: bytes | None = None) -> str:
    res = subprocess.run(
        ["gh", *args], capture_output=True, input=input_bytes, timeout=120
    )
    if res.returncode != 0:
        sys.exit(f"qa pr: gh {' '.join(args[:3])}… failed: {res.stderr.decode()[:300]}")
    return res.stdout.decode()


def _owner() -> str:
    return json.loads(_gh("api", "user"))["login"]


def _upload(owner: str, sid: str, path: Path) -> str:
    """PUT the file into the share repo; returns the raw URL."""
    dest = f"sessions/{sid}/{path.name}"
    body = {
        "message": f"share {sid}/{path.name}",
        "content": base64.b64encode(path.read_bytes()).decode(),
    }
    # Overwrite needs the existing sha.
    probe = subprocess.run(
        ["gh", "api", f"repos/{owner}/{SHARE_REPO_NAME}/contents/{dest}"],
        capture_output=True, timeout=60,
    )
    if probe.returncode == 0:
        body["sha"] = json.loads(probe.stdout)["sha"]
    _gh(
        "api", "-X", "PUT", f"repos/{owner}/{SHARE_REPO_NAME}/contents/{dest}",
        "--input", "-", input_bytes=json.dumps(body).encode(),
    )
    return f"https://raw.githubusercontent.com/{owner}/{SHARE_REPO_NAME}/main/{dest}"


def _find_prior_comment(owner: str, repo: str | None, pr: str, marker: str) -> dict | None:
    repo_full = repo or _gh("repo", "view", "--json", "nameWithOwner",
                            "-q", ".nameWithOwner").strip()
    res = subprocess.run(
        ["gh", "api", f"repos/{repo_full}/issues/{pr}/comments", "--paginate"],
        capture_output=True, timeout=60,
    )
    if res.returncode != 0:
        return None
    try:
        for c in json.loads(res.stdout):
            if marker in (c.get("body") or ""):
                return {"id": c["id"], "repo": repo_full}
    except Exception:
        pass
    return None


def post(session_dir: Path, repo: str | None, pr: str | None) -> None:
    man_path = session_dir / "manifest.json"
    if not man_path.exists():
        sys.exit(f"qa pr: no manifest.json in {session_dir}")
    man = json.loads(man_path.read_text())
    sid = session_dir.name
    title = man.get("title") or man.get("url", sid)
    dur = man.get("ended_at", 0) - man.get("started_at", 0)

    repo_args = ["--repo", repo] if repo else []
    if pr is None:
        out = _gh("pr", "view", *repo_args, "--json", "number", "-q", ".number")
        pr = out.strip()
        if not pr:
            sys.exit("qa pr: no pull request found for the current branch")

    owner = _owner()
    # One comment per session per PR: a hidden marker finds the prior
    # comment so a re-push edits in place instead of stacking comments.
    marker = f"<!-- questline:{sid} -->"
    lines = [marker, f"### {title}", ""]
    notes = (man.get("notes") or "").strip()
    if notes:
        context = notes.split(". ")[0].rstrip(".") + "."
        lines += [context, ""]
    gif = session_dir / "film.gif"
    poster = session_dir / "poster.jpg"
    if gif.exists() and gif.stat().st_size <= 9_000_000:
        url = _upload(owner, sid, gif)
        lines.append(f"![session film]({url})")
    elif poster.exists():
        url = _upload(owner, sid, poster)
        lines.append(f"![poster]({url})")
    lines += [
        "",
        f"{dur:.0f}s · [film + evidence]({DASHBOARD}/watch/{sid})"
        + (f" · [motion demo]({DASHBOARD}/api/watch/{sid}/demo.mp4)"
           if (session_dir / "demo.mp4").exists() else ""),
    ]

    # The record travels with the comment: steps and reviewer focus from
    # SUMMARY.md, collapsed so the film stays the lead.
    summary = session_dir / "SUMMARY.md"
    if summary.exists():
        text = summary.read_text()

        def section(name: str) -> list[str]:
            marker = f"## {name}"
            if marker not in text:
                return []
            body = text.split(marker, 1)[1]
            body = body.split("\n## ", 1)[0]
            return [ln for ln in body.strip().splitlines() if ln.startswith("- ")]

        def linked(lines_in: list[str]) -> list[str]:
            """mm:ss prefixes become moment links into the film."""
            out = []
            for ln in lines_in:
                m = re.match(r"^- (\d{2}):(\d{2}) ", ln)
                if m:
                    t = int(m.group(1)) * 60 + int(m.group(2))
                    stamp = f"{m.group(1)}:{m.group(2)}"
                    ln = f"- [{stamp}]({DASHBOARD}/watch/{sid}?t={t}) " + ln[len(m.group(0)):]
                out.append(ln)
            return out

        steps = linked(section("Steps"))
        focus = linked(section("Reviewer focus"))
        if steps or focus:
            lines += ["", "<details><summary>Steps and reviewer focus</summary>", ""]
            if steps:
                lines += ["**Steps**", ""] + steps[:14] + [""]
            if focus:
                lines += ["**Reviewer focus**", ""] + focus[:8] + [""]
            lines += ["</details>"]

    body = "\n".join(lines)
    prior = _find_prior_comment(owner, repo, pr, marker)
    if prior:
        _gh(
            "api", "-X", "PATCH", f"repos/{prior['repo']}/issues/comments/{prior['id']}",
            "--input", "-", input_bytes=json.dumps({"body": body}).encode(),
        )
        print(f"[pr] updated the session comment on #{pr} with {sid}")
    else:
        _gh("pr", "comment", pr, *repo_args, "--body", body)
        print(f"[pr] commented on #{pr} with {sid}")

    # Record the repo/PR linkage and the pr_comment usage event.
    cred_path = Path.home() / ".qa-agent" / "credentials.json"
    if cred_path.exists():
        try:
            cred = json.loads(cred_path.read_text())
            repo_full = repo or _gh("repo", "view", "--json", "nameWithOwner",
                                    "-q", ".nameWithOwner").strip()
            req = _urllib_request.Request(
                f"{cred.get('base', 'https://app.questline.ai')}/api/cli/session",
                data=json.dumps({"id": sid, "title": title, "repo": repo_full,
                                 "prNumber": int(pr), "kind": "pr_comment"}).encode(),
                headers={"Content-Type": "application/json",
                         "Authorization": f"Bearer {cred.get('token', '')}"},
                method="POST",
            )
            with _urllib_request.urlopen(req, timeout=20):
                pass
        except Exception:
            pass  # the comment landed; linkage is best-effort


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa pr")
    ap.add_argument("dir")
    ap.add_argument("--repo", default=None, help="owner/name (default: current)")
    ap.add_argument("--pr", default=None, help="PR number (default: current branch's PR)")
    args = ap.parse_args()
    post(Path(args.dir), args.repo, args.pr)


if __name__ == "__main__":
    main()
