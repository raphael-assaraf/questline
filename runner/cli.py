"""qa — the questline command line.

Installed as the `qa` command. Subcommands dispatch by import, so
this runs the same whether questline came from a package or a clone.

  qa film <url> --brief "what changed"           film any page: deployed, preview, or localhost
  qa film <job-id>                               check a film already queued
  qa run <url> -c "what shipped, what worries you" [options]
  qa doctor                                      verify the machine can record
  qa login                                       connect this machine to your account
  qa whoami                                      show the signed-in account
  qa shot <url> [options]                        screenshot with receipts
  qa watch <url> [options]                       film a session anyone drives
  qa author <url> --brief "..."                  brief in, demo film out, iterated
  qa push <session-dir>                          publish a session to the dashboard
  qa cloud-render <session-dir>                  ship a record; our runners render it
  qa pr <session-dir> [--pr N] [--repo o/n]      post a local recording to a pull request
  qa share <session-dir|id>                      print the embeddable snippets
  qa runs [-n 15]
  qa report <run-id>
  qa stop <run-id>
  qa nudge <run-id> "message to the agent"

Options for `qa run`:
  -c, --charter TEXT     the brief (required)
  --origins a.com,b.com  extra allowed origins (target origin is automatic)
  --allow TEXT           side-effects grant ('' = read-mostly)
  --steps N              max agent steps (default 40)
  --budget SECONDS       time budget (default 480)
  --no-follow            create the run and exit immediately

Options for `qa watch`:
  --out DIR              session directory (default data/watch/<timestamp>)
  --duration SECONDS     stop the recording after this long (default 300)
  --interval SECONDS     seconds between frames (default 0.7)
  --origins a.com,b.com  extra allowed origins (target origin is automatic)
  --attach               attach to the Chrome on :9222; leave its tabs alone
  --headed               record the visible agent Chrome on :9222
  --title TEXT           one line on what this session is about
  --notes TEXT           notes shown under the film in the dashboard
  --no-render            record only; render it with qa cloud-render

Options for `qa shot`:
  --out FILE             .png/.jpg/.webp (default <host>-<ts>@2x.png)
  --full                 full page, lazy content loaded first
  --selector CSS         capture one element
  --padding N            px of context around --selector
  --dark                 emulate prefers-color-scheme: dark
  --width N              viewport width override (this tab only)
  --wait MS              extra ms after the page settles
  --json                 print a JSON result line

The dashboard commands (run, runs, report, stop, nudge) take --api BASE,
before or after the subcommand. Env QA_API_BASE sets the same thing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

SEV_COLOR = {"blocker": "31", "major": "33;1", "minor": "33", "nit": "37"}
KIND_GLYPH = {"observation": "·", "action": "»", "policy": "!", "answer": "✓", "system": "~"}


def color(code: str, s: str) -> str:
    if not sys.stdout.isatty():
        return s
    return f"\033[{code}m{s}\033[0m"


def api(base: str, path: str, payload: dict | None = None, method: str | None = None):
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json"},
        method=method or ("POST" if payload is not None else "GET"),
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.URLError as e:
        sys.exit(f"qa: cannot reach the dashboard at {base} ({e.reason}). Is `npm run dev` running in web/?")


def cmd_run(args, base: str) -> None:
    url = args.url if args.url.startswith("http") else f"https://{args.url}"
    body = {
        "target_url": url,
        "charter": args.charter,
        "allowed_origins": [o.strip() for o in (args.origins or "").split(",") if o.strip()],
        "allow_side_effects": args.allow or "",
        "max_steps": args.steps,
        "time_budget_s": args.budget,
    }
    run = api(base, "/api/runs", body)
    rid = run["id"]
    print(f"session {rid}")
    print(f"watch   {base}/runs/{rid}")
    if args.no_follow:
        return
    follow(base, rid)


def follow(base: str, rid: str) -> None:
    seen_steps: set = set()
    seen_findings: set = set()
    while True:
        d = api(base, f"/api/runs/{rid}")
        run = d["run"]
        for s in d["steps"]:
            if s["id"] in seen_steps:
                continue
            seen_steps.add(s["id"])
            if s["kind"] in ("observation",):  # too chatty for a terminal
                continue
            glyph = KIND_GLYPH.get(s["kind"], "·")
            text = " ".join(s["narration"].split())[:110]
            print(f"  {glyph} {text}")
        for f in d["findings"]:
            if f["id"] in seen_findings:
                continue
            seen_findings.add(f["id"])
            sev = color(SEV_COLOR.get(f["severity"], "37"), f["severity"].upper())
            print(f"  ● {sev}  {f['title']}")
        if run["status"] not in ("queued", "running"):
            print()
            print(f"{run['status']}" + (f" ({run['outcome']})" if run.get("outcome") else ""))
            counts: dict = {}
            for f in d["findings"]:
                counts[f["severity"]] = counts.get(f["severity"], 0) + 1
            if counts:
                print("findings: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
            else:
                print("findings: none filed")
            print(f"report:   {base}/runs/{rid}")
            return
        time.sleep(2)


def cmd_runs(args, base: str) -> None:
    for r in api(base, "/api/runs")["runs"][: args.n]:
        c = r.get("counts", {})
        sev = ", ".join(f"{v} {k}" for k, v in c.items() if v) or "—"
        host = r["target_url"].split("//")[-1].split("/")[0]
        print(f"{r['id']}  {r['status']:<9} {host:<28} {sev}")


def cmd_report(args, base: str) -> None:
    d = api(base, f"/api/runs/{args.run_id}")
    run = d["run"]
    print(f"{run['target_url']}  ·  {run['status']}" + (f" ({run['outcome']})" if run.get("outcome") else ""))
    print()
    for i, f in enumerate(
        sorted(d["findings"], key=lambda f: ["blocker", "major", "minor", "nit"].index(f["severity"]) if f["severity"] in ("blocker", "major", "minor", "nit") else 4),
        1,
    ):
        sev = color(SEV_COLOR.get(f["severity"], "37"), f["severity"])
        print(f"{i}. [{sev}] {f['title']}")
        if f.get("expected"):
            print(f"   expected: {f['expected'][:200]}")
        if f.get("actual"):
            print(f"   actual:   {f['actual'][:200]}")
        for j, step in enumerate(json.loads(f["repro"]) if isinstance(f["repro"], str) else f["repro"], 1):
            print(f"     {j}. {step}")
        print()
    if run.get("verdict"):
        print(run["verdict"])


AGENT_ENV = ("CLAUDECODE", "CURSOR_TRACE_ID", "CURSOR_AGENT",
             "CODEX_SANDBOX", "AIDER_CHAT")


def _agent_is_driving() -> bool:
    """True when a coding agent, not a person, is reading this stdout.
    Used to add one line of guidance, never to change what a command
    does. CI is deliberately not a signal here: a build machine has no
    reader at all, which _can_approve() handles instead."""
    if any(os.environ.get(k) for k in AGENT_ENV):
        return True
    try:
        return not sys.stdin.isatty()
    except (ValueError, AttributeError):
        return True


def _can_approve() -> bool:
    """True when somebody could actually click an approval. A coding
    agent has a human beside it, so that counts. A CI runner does not,
    and starting a device flow there blocks the build for 15 minutes
    against a code nobody will ever read."""
    if any(os.environ.get(k) for k in AGENT_ENV):
        return True
    return not os.environ.get("CI")


def _cloud_api(base: str, path: str, payload=None, token=None):
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})},
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"null"), None
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read()), e.code
        except ValueError:
            return None, e.code
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, str(e)


def device_login(cloud: str, reason: str = "", open_browser: bool = True) -> dict:
    """The device-code sign-in, shared by qa login and by any command
    that finds no credentials. Opens the browser on the human's machine
    and waits. Returns the stored credential dict."""
    cred_dir = os.path.expanduser("~/.qa-agent")
    cred_path = os.path.join(cred_dir, "credentials.json")

    data, err = _cloud_api(cloud, "/api/auth/device/code", {"client_id": "qa-cli"})
    if err or not data or "device_code" not in data:
        sys.exit(f"qa login: could not reach {cloud} ({err}). Check the network and run qa login.")
    uri = data.get("verification_uri_complete") or data.get("verification_uri")

    if reason:
        print(reason, flush=True)
    print(f"approve the code {data['user_code']} in the browser:", flush=True)
    print(f"  {uri}", flush=True)
    if open_browser:
        try:
            import subprocess as _sp
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            _sp.run([opener, uri], stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, timeout=5)
            print("  (opened on this machine)", flush=True)
        except Exception:
            pass
    if _agent_is_driving():
        print("agent: this step belongs to the human. Tell them to approve", flush=True)
        print("       in the browser, then wait here. Do not sign in yourself.", flush=True)

    interval = int(data.get("interval", 5))
    deadline = time.time() + int(data.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        tok, terr = _cloud_api(cloud, "/api/auth/device/token", {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": data["device_code"],
            "client_id": "qa-cli",
        })
        if tok and tok.get("access_token"):
            os.makedirs(cred_dir, exist_ok=True)
            who, _ = _cloud_api(cloud, "/api/auth/get-session", token=tok["access_token"])
            email = (who or {}).get("user", {}).get("email", "your account")
            cred = {"token": tok["access_token"], "base": cloud, "email": email}
            with open(cred_path, "w") as f:
                # The email is stored so qa doctor and qa whoami can name
                # the account without a round trip.
                json.dump(cred, f)
            os.chmod(cred_path, 0o600)
            print(f"signed in as {email}", flush=True)
            return cred
        reason_code = (tok or {}).get("error", "")
        if reason_code == "slow_down":
            interval += 5
        elif reason_code not in ("authorization_pending", ""):
            sys.exit(f"qa login: {reason_code}")
    sys.exit("qa login: nobody approved within 15 minutes. Run qa login to try again.")


def _cloud_cred(cmd: str) -> tuple[dict, str]:
    """The stored account and the base its calls go to.

    QA_CLOUD_BASE points the same calls at a dev server, for both the
    upload grant and the render job, so a test never touches production.
    """
    from runner.push import _cred

    cred = _cred()
    if not cred:
        # First run: sign in here rather than sending the caller away.
        # One command carries the whole path from install to link.
        cloud = (os.environ.get("QA_CLOUD_BASE")
                 or "https://app.questline.ai").rstrip("/")
        if not _can_approve():
            sys.exit(
                f"qa {cmd}: this machine is not signed in and nobody here "
                "can approve it.\nSign in once on a machine with a browser "
                "(qa login), or copy ~/.qa-agent/credentials.json into this "
                "environment."
            )
        cred = device_login(
            cloud,
            reason=f"questline needs one approval before it can {cmd}.",
        )
    base = (os.environ.get("QA_CLOUD_BASE") or cred.get("base")
            or "https://app.questline.ai").rstrip("/")
    return {**cred, "base": base}, base


def cmd_cloud_render(args) -> None:
    """Pack a record, upload it, and ask for a render on our runners."""
    from pathlib import Path
    from runner.bundle import make_bundle
    from runner.push import BLOB_API, _grant, _put

    session_dir = Path(args.dir)
    # resolve() first: "." and a trailing slash both name a real directory,
    # and the session id is the directory name the dashboard already knows.
    sid = session_dir.resolve().name
    bundle = make_bundle(session_dir)
    size = bundle.stat().st_size
    cred, base = _cloud_cred("cloud-render")
    job_body = {"mode": "render", "sessionId": sid}

    if args.dry_run:
        grant_body = {"id": sid, "files": [{"name": "record.tgz", "size": size}]}
        print(f"[cloud-render] bundle {bundle}")
        print(f"[cloud-render] grant  POST {base}/api/cli/upload-grant {json.dumps(grant_body)}")
        print(f"[cloud-render] upload PUT  {BLOB_API}/watch/{sid}/record.tgz application/gzip")
        print(f"[cloud-render] job    POST {base}/api/film {json.dumps(job_body)}")
        return

    # The grant reserves the session id for this workspace, so it also
    # earns the right to ask for the render. Upload first, job second.
    token = _grant(cred, sid, [("record.tgz", size)]).get("record.tgz")
    if not token:
        sys.exit("qa cloud-render: the account granted no upload for record.tgz. "
                 "Run qa login, then run this again.")
    _put(token, f"watch/{sid}/record.tgz", bundle.read_bytes(), "application/gzip")
    print(f"[cloud-render] uploaded record.tgz ({size // 1024} KB) as {sid}")

    req = urllib.request.Request(
        f"{base}/api/film",
        data=json.dumps(job_body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cred.get('token', '')}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            job = json.loads(r.read() or b"null") or {}
    except urllib.error.HTTPError as e:
        if e.code == 404:
            sys.exit(f"qa cloud-render: no render service at {base}/api/film. "
                     f"The record is uploaded, and {args.dir} still holds it.")
        sys.exit(f"qa cloud-render: the render request failed ({e.code} {e.reason}).")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        sys.exit(f"qa cloud-render: cannot reach {base} ({e}).")

    jid = job.get("id", "")
    print(f"[cloud-render] job {jid}")
    print(f"qa film {jid} to check")


def cmd_film(args) -> None:
    """qa film <url> queues a cloud film and waits for the link.
    qa film <job-id> reads the status of one job."""
    target = args.target

    looks_like_url = "." in target and "/" in target or target.startswith("http")
    if "." in target and not re.fullmatch(r"[A-Za-z0-9_-]{8,20}", target):
        looks_like_url = True
    # host:port has neither a dot nor a slash, and reading it as a job
    # id answered "404 Not Found" for the commonest first mistake there
    # is: qa film localhost:3000.
    if re.match(r"^[A-Za-z0-9.-]+:\d{2,5}(/|$)", target):
        looks_like_url = True

    host = re.sub(r"^https?://", "", target).split("/")[0].split(":")[0].lower()
    this_machine = host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")
    other_private = bool(
        host.endswith(".local")
        or re.match(r"^10\.", host)
        or re.match(r"^192\.168\.", host)
        or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host)
    )
    if looks_like_url and other_private and not this_machine:
        sys.exit(
            f"qa film: {host} is on your network but not on this machine, "
            "and the channel only reaches this one.\n"
            "Film it from the machine that serves it, or give a public "
            "address."
        )
    if looks_like_url and this_machine:
        return _film_through_channel(args, target, host)

    # The credential comes after the target is understood. Asking a
    # brand-new user to approve a browser sign-in and THEN telling them
    # the address cannot be filmed is the wrong order.
    cred, base = _cloud_cred("film")

    if looks_like_url:
        url = target if target.startswith("http") else f"https://{target}"
        bad = _public_target_answers(url)
        if bad:
            sys.exit(bad)
        body = {"mode": "url", "url": url, "brief": args.brief or ""}
        if getattr(args, "style", None):
            body["style"] = args.style
        shots = [s for s in (getattr(args, "show", None) or []) if s.strip()]
        if shots:
            body["shots"] = shots[:8]
        extra = getattr(args, "page", None) or []
        if extra:
            body["pages"] = [url] + [
                p if p.startswith("http") else f"https://{p}" for p in extra
            ]
        req = urllib.request.Request(
            f"{base}/api/film",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {cred.get('token', '')}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                job = json.loads(r.read())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read()).get("error", "")
            except (ValueError, OSError):
                pass
            if e.code == 401:
                sys.exit("qa film: this machine's sign-in expired. Run qa login, then film again.")
            sys.exit(f"qa film: {detail or e.code}")
        jid = job["id"]
        early = job.get("watchUrl") or ""
        print(f"film    {jid} queued for {url}", flush=True)
        print("        this takes about 2 minutes. Wait for the ready line.",
              flush=True)
        if early:
            # The link works immediately: the page says it is filming
            # and fills in by itself, so the human can have it now.
            print(f"watch   {early}   (fills in when the film lands)", flush=True)
        if args.no_wait:
            print(f"check   qa film {jid}")
            return
        deadline = time.time() + 420
        misses = 0
        last = ""
        while time.time() < deadline:
            time.sleep(8)
            st = _film_status(base, cred, jid)
            if st.get("_fatal"):
                sys.exit(f"qa film: {st['_fatal']}")
            if st.get("_error"):
                misses += 1
                if misses in (2, 6):
                    print(f"        cannot reach the fleet ({st['_error']}); "
                          "still trying", flush=True)
                if misses >= 12:
                    sys.exit(
                        f"qa film: lost contact with the fleet ({st['_error']}).\n"
                        f"The job may still finish. Check with: qa film {jid}"
                    )
                continue
            misses = 0
            if st.get("status") == "done":
                sid = (st.get("watchUrl") or "").rsplit("/", 1)[-1]
                poster = _fetch_poster(base, sid, cred.get("token", ""))
                print(f"ready   {st['watchUrl']}")
                # A markdown image on a LOCAL path is what agent chats
                # actually render (Cursor does; terminals do not). The
                # block below is written to be pasted as-is.
                print()
                print("paste this into your reply:")
                if poster:
                    print(f"  ![film]({poster})")
                print(f"  {st['watchUrl']}")
                print()
                # The film is private, so say what the link does before
                # anyone forwards it and gets a page refusing them.
                print("the link works for your workspace. To let anyone")
                print(f"with it watch:  qa share {sid}")
                return
            if st.get("status") == "failed":
                sys.exit(f"qa film: failed — {st.get('error', 'no reason given')}")
            now = str(st.get("status") or "queued")
            if now != last:
                print(f"        {now}", flush=True)
                last = now
        sys.exit(
            f"qa film: no film after 7 minutes. The job may still finish.\n"
            f"Check with: qa film {jid}"
        )

    args.job_id = target
    _print_film_status(base, cred, target)


def _film_through_channel(args, target: str, host: str) -> None:
    """Film a port on this machine. The fleet cannot reach it, so the
    job opens a channel, this process attaches to it from the outside,
    and the recorder browses the container's own listener on the same
    port number. Nothing listens here and nothing is published to the
    internet. See docs/specs/TUNNEL.md."""
    import secrets

    m = re.search(r":(\d{2,5})", target)
    if not m:
        sys.exit(
            f"qa film: name the port, as in {host}:3000, so the recorder "
            "knows which server to film."
        )
    port = int(m.group(1))
    tail = target.split(f":{m.group(1)}", 1)[-1]
    if tail.strip("/"):
        sys.exit(
            f"qa film: the channel films the root of the port, so {tail} "
            "would be dropped without telling you.\n"
            f"Film localhost:{port} and let the app route to it."
        )
    if port < 1 or port > 65535:
        sys.exit(f"qa film: {port} is not a port number.")
    if port in (5432, 3306, 6379, 27017, 9200, 11211):
        sys.exit(
            f"qa film: port {port} is a database, not a web page. Name the "
            "port your app serves on."
        )

    # The page has to answer here before we spend a film on it.
    import socket

    probe = socket.socket()
    probe.settimeout(2)
    try:
        probe.connect(("127.0.0.1", port))
    except OSError:
        sys.exit(
            f"qa film: nothing is listening on port {port}. Start the app "
            "first, then film it."
        )
    finally:
        probe.close()

    if getattr(args, "no_wait", False):
        sys.exit(
            "qa film: --no-wait cannot film a port on this machine. The "
            "recorder reaches the port through this command, so the "
            "command has to stay until the film lands.\n"
            "Drop --no-wait, or film an address the fleet can open by "
            "itself."
        )

    cred, base = _cloud_cred("film")
    key = secrets.token_urlsafe(24)
    body = {"mode": "url", "brief": args.brief or "",
            "tunnel": {"port": port, "key": key}}
    if getattr(args, "style", None):
        body["style"] = args.style
    shots = [s for s in (getattr(args, "show", None) or []) if s.strip()]
    if shots:
        body["shots"] = shots[:8]
    req = urllib.request.Request(
        f"{base}/api/film",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cred.get('token', '')}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            job = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("error", "")
        except (ValueError, OSError):
            pass
        sys.exit(f"qa film: {detail or e.code}")

    jid = job["id"]
    print(f"film    {jid} queued for localhost:{port}", flush=True)
    print("        this takes about 2 minutes. Wait for the ready line.",
          flush=True)
    early = job.get("watchUrl") or ""
    if early:
        print(f"watch   {early}   (fills in when the film lands)", flush=True)
    print("        your app stays on this machine. The recorder reaches it",
          flush=True)
    print("        through one connection this command opens, and only for",
          flush=True)
    print("        as long as the film takes.", flush=True)

    from runner.channel import connect_channel

    def _abandon() -> None:
        drop = urllib.request.Request(
            f"{base}/api/film/{jid}",
            headers={"Authorization": f"Bearer {cred.get('token', '')}"},
            method="DELETE",
        )
        try:
            urllib.request.urlopen(drop, timeout=10).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    chan = None
    capture_done = False
    misses = 0
    deadline = time.time() + 480
    try:
        while time.time() < deadline:
            time.sleep(4)
            st = _film_status(base, cred, jid)
            if st.get("_fatal"):
                sys.exit(f"qa film: {st['_fatal']}")
            if st.get("_error"):
                misses += 1
                if misses in (3, 12):
                    print(f"        cannot reach the fleet ({st['_error']}); "
                          "still trying", flush=True)
                if misses >= 24:
                    sys.exit(
                        f"qa film: lost contact with the fleet "
                        f"({st['_error']}). Check with: qa film {jid}"
                    )
                continue
            misses = 0
            live = st.get("liveUrl")
            if live and chan is None:
                ws = live.replace("https://", "wss://").replace("http://", "ws://")
                chan = connect_channel(ws, key, port)
                print("        connected; filming", flush=True)
            status = st.get("status")
            if status == "done":
                sid = (st.get("watchUrl") or "").rsplit("/", 1)[-1]
                poster = _fetch_poster(base, sid, cred.get("token", ""))
                print(f"ready   {st['watchUrl']}")
                print()
                print("paste this into your reply:")
                if poster:
                    print(f"  ![film]({poster})")
                print(f"  {st['watchUrl']}")
                print()
                print("the link works for your workspace. To let anyone")
                print(f"with it watch:  qa share {sid}")
                return
            if status == "failed":
                sys.exit(f"qa film: failed — {st.get('error', 'no reason given')}")
            if chan is not None and chan.closed and not capture_done:
                # The runner closes the channel the moment capture ends,
                # because the port is not needed to render or upload.
                # That is the good case and it must not read as a fault;
                # the job's own status is the source of truth.
                capture_done = True
                print("        capture done; rendering", flush=True)
        sys.exit(
            f"qa film: no film after 8 minutes. The job may still finish.\n"
            f"Check with: qa film {jid}"
        )
    except KeyboardInterrupt:
        if capture_done:
            # The port is no longer needed and the fleet is rendering.
            # Cancelling here would refuse a result that is already
            # earned: the completion route only accepts a running job,
            # so the film would exist while the job said failed, and a
            # pull request delivery would never fire.
            print(f"\nleft it rendering. The film lands at the watch link; "
                  f"check with qa film {jid}", file=sys.stderr)
        else:
            _abandon()
            print("\nstopped. Nothing was filmed: the recorder reached your "
                  "port through this command.", file=sys.stderr)
        raise SystemExit(130)
    finally:
        if chan is not None:
            chan.close()


def cmd_connect(args) -> None:
    """qa connect <url> opens a sign-in page in the cloud recorder and
    prints the live takeover link. The session lands in the recorder's
    profile; the password goes into the remote Chrome only."""
    cred, base = _cloud_cred("connect")
    url = args.url if args.url.startswith("http") else f"https://{args.url}"
    req = urllib.request.Request(
        f"{base}/api/film",
        data=json.dumps({"mode": "connect", "url": url}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {cred.get('token', '')}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            job = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("error", "")
        except (ValueError, OSError):
            pass
        if e.code == 401:
            sys.exit("qa connect: run qa login once, then connect again.")
        sys.exit(f"qa connect: {detail or e.code}")
    jid = job["id"]
    print(f"connect {jid} queued for {url}", flush=True)
    shown = False
    deadline = time.time() + 780
    while time.time() < deadline:
        time.sleep(3)
        st = _film_status(base, cred, jid)
        live = st.get("liveUrl")
        if live and not shown:
            shown = True
            print(f"sign in {live}")
            print("        that page shows the recorder's Chrome. Sign in on it,")
            print("        then press the done button there.")
            try:
                import subprocess as _sp
                _sp.run(["open", live], stdout=_sp.DEVNULL,
                        stderr=_sp.DEVNULL, timeout=5)
            except Exception:
                pass
        if st.get("status") == "done":
            print("saved   the recorder holds this signed-in session now")
            return
        if st.get("status") == "failed":
            sys.exit(f"qa connect: {st.get('error', 'failed')}")
    sys.exit("qa connect: nothing finished within 13 minutes; run it again")


# Cursor renders a markdown image on a local path in its chat, and
# renders nothing else: no video, no https image, no MCP image block
# since 3.16 (staff-acknowledged, no ETA). VS Code chat is the same
# except it also takes data: URIs. So the only motion any coding-agent
# chat will show today is an animated image on disk. We were sending a
# still.
#
# GitHub caps an image at 10 MB and a long film's GIF can approach it,
# so a film that big falls back to the still rather than writing a file
# no surface will take.
GIF_EMBED_MAX = 8 * 1024 * 1024


def _fetch_poster(base: str, sid: str, token: str = "") -> str | None:
    """The film as a local image file, for the caller to paste.

    Prefers the animated GIF, because the surfaces that embed an image
    at all will animate one, and falls back to the still frame.

    The request carries the account, because a film is private until
    somebody shares it and an anonymous fetch is a 403. Without this the
    embed line silently disappears, which is the one thing the human was
    meant to see."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def _get(name: str) -> bytes | None:
        try:
            req = urllib.request.Request(
                f"{base}/api/watch/{sid}/{name}", headers=headers)
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read()
        except (urllib.error.URLError, TimeoutError, OSError):
            return None

    try:
        # WebP first: 1280 px against the GIF's 880, smaller bytes, and
        # the owner confirmed it animates in Cursor (2026-08-25). The
        # GIF is the fallback for a session rendered before the WebP
        # shipped, the still for one over the embed cap.
        data = _get("film.webp")
        suffix = "webp"
        if data is None or len(data) < 1000 or len(data) > GIF_EMBED_MAX:
            data = _get("film.gif")
            suffix = "gif"
        if data is None or len(data) < 1000 or len(data) > GIF_EMBED_MAX:
            data = _get("poster.jpg")
            suffix = "jpg"
        if data is None or len(data) < 1000:
            return None
        # Not the caller's repo: a film should not leave an untracked
        # jpg in someone's working tree. Chats resolve an absolute path
        # just as well.
        out_dir = os.path.join(os.path.expanduser("~"), ".qa-agent", "posters")
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, f"{sid}-film.{suffix}")
        with open(path, "wb") as f:
            f.write(data)
        # Absolute: chat clients resolve a markdown image against their
        # own working directory, not the caller's, so a relative path
        # renders on some machines and breaks on others.
        return os.path.abspath(path)
    except (urllib.error.URLError, TimeoutError, OSError):
        return None


def _public_target_answers(url: str) -> str:
    """Return an error line if the address cannot answer, else "".

    A mistyped host used to queue a job, hold a fleet slot for two
    minutes and come back "navigation failed". The name resolves here
    in milliseconds, so check here.
    """
    import socket

    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0]
    try:
        socket.getaddrinfo(host, None)
    except socket.gaierror:
        return (
            f"qa film: {host} does not resolve. Check the address, or "
            "film a port on this machine as localhost:3000."
        )
    except OSError:
        return ""

    # A name that does not resolve cannot be filmed by anybody, which is
    # why the lookup above refuses. An HTTP status is a different thing
    # and must not refuse.
    #
    # The first version of this ran a HEAD and treated 401 or 403 as a
    # sign-in wall. Bot-protection front ends answer 403 to a scripted
    # HEAD on pages that open fine in a real browser: medium.com,
    # indeed.com and udemy.com were refused every time, and openai.com
    # flapped between 200 and 403 seconds apart. The fleet browses from
    # a different address with a real browser fingerprint and would have
    # loaded all of them. The remedy the message named, qa connect, is
    # limited to the deployment owner, so for everyone else the way out
    # was also a 403.
    #
    # A status we cannot interpret is not grounds to refuse a film.
    return ""


def _film_status(base: str, cred: dict, job_id: str) -> dict:
    req = urllib.request.Request(
        f"{base}/api/film/{job_id}",
        headers={"Authorization": f"Bearer {cred.get('token', '')}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read() or b"null") or {}
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return {"_fatal": "this machine's sign-in expired. Run qa login."}
        if e.code == 404:
            return {"_fatal": f"the fleet has no job {job_id}."}
        return {"_error": f"{e.code} {e.reason}"}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"_error": str(e)}


def _print_film_status(base: str, cred: dict, job_id: str) -> None:
    _old_cmd_film_body(base, cred, job_id)


def _old_cmd_film_body(base, cred, job_id) -> None:
    req = urllib.request.Request(
        f"{base}/api/film/{job_id}",
        headers={"Authorization": f"Bearer {cred.get('token', '')}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            job = json.loads(r.read() or b"null") or {}
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("qa film: the stored token no longer works. Run qa login.")
        sys.exit(f"qa film: {job_id} came back {e.code} {e.reason}.")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        sys.exit(f"qa film: cannot reach {base} ({e}).")
    print(f"status  {job.get('status', 'unknown')}")
    if job.get("watchUrl"):
        print(f"watch   {job['watchUrl']}")
    if job.get("error"):
        print(f"error   {job['error']}")
    if job.get("status") == "failed":
        # A caller that chains on this command has to be able to tell.
        raise SystemExit(1)
    if job.get("status") == "done" and job.get("watchUrl"):
        sid = str(job["watchUrl"]).rsplit("/", 1)[-1]
        poster = _fetch_poster(base, sid, cred.get("token", ""))
        if poster:
            print()
            print("paste this into your reply:")
            print(f"  ![film]({poster})")
            print(f"  {job['watchUrl']}")


# The base install is the cloud client. Local recording imports live
# inside their subcommands, so a slim install fails here with a named
# fix instead of a traceback.
LOCAL_PACKAGES = {"PIL", "websockets", "playwright", "imageio_ffmpeg"}


def main() -> None:
    try:
        _main()
    except KeyboardInterrupt:
        # A person stopping a command should see a sentence, not a
        # traceback. A queued film keeps going on our side; its link
        # still works when it lands.
        print("\nstopped. A film already queued keeps rendering; "
              "check it with qa film <job id>.", file=sys.stderr)
        raise SystemExit(130)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        # The commonest cause is a sandbox that blocks outbound traffic,
        # which is the documented default in Codex and common in agent
        # runners. A traceback tells the reader nothing they can act on.
        reason = getattr(e, "reason", e)
        sys.exit(
            f"qa: could not reach questline ({reason}).\n"
            "If this is a sandboxed agent, allow network access to "
            "app.questline.ai and run the command again."
        )
    except ModuleNotFoundError as e:
        root = (e.name or "").split(".")[0]
        if root not in LOCAL_PACKAGES:
            raise
        sys.exit(
            "this command records on this machine and needs the local stack.\n"
            "install it once:\n"
            "  curl -fsSL https://app.questline.ai/install.sh | sh -s -- --local\n"
            'cloud filming needs no extra: qa film <url> --brief "<changelog line>"'
        )


def _main() -> None:
    parser = argparse.ArgumentParser(prog="qa", add_help=True)
    # Every other CLI answers this, and a bug report is worth less
    # without it.
    try:
        from importlib.metadata import version as _pkg_version
        _v = _pkg_version("questline")
    except Exception:
        _v = "dev"
    parser.add_argument("--version", action="version", version=f"questline {_v}")
    parser.add_argument("--api", default=os.environ.get("QA_API_BASE", "http://localhost:4600"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    # --api reads the same before or after the subcommand. SUPPRESS keeps
    # the subparser from writing its own default over the outer value.
    dash = argparse.ArgumentParser(add_help=False)
    dash.add_argument("--api", default=argparse.SUPPRESS,
                      help="dashboard base URL (or env QA_API_BASE)")

    # film registers first: argparse lists subcommands in this order, and
    # this is the command an agent reaching for --help wants.
    p = sub.add_parser(
        "film",
        help="film any page and get a link: a deployed address, a preview, "
             "or a local port like localhost:3000")
    p.add_argument("target", help="a URL to film, or a job id to check")
    p.add_argument("--brief", default="",
                   help="one line on what changed; titles the film, and aims "
                        "the recorder when no --show is given")
    p.add_argument("--no-wait", action="store_true", help="queue and return")
    p.add_argument("--show", action="append", metavar="WHAT",
                   help="one thing that changed; repeat for each. The film "
                        "plays a beat per --show instead of guessing; "
                        "'drag X to Y' plays a real drag")
    p.add_argument("--page", action="append",
                   help="add a page to the tour; repeat for more pages")
    p.add_argument("--style", choices=["evidence", "presentation"],
                   help="evidence: the exact QA render, strip and all. "
                        "presentation: a watchable overview — camera on, "
                        "no strip, idle tighter")

    # The QA-era surface: these speak to a dashboard running on this
    # machine, which an installed user does not have. They stay for the
    # repo and hide from the wheel.
    dev_surface = bool(os.environ.get("QA_DEV")) or os.path.exists(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "pyproject.toml")
    )
    # The local-recording surface: needs the [local] extra (Playwright,
    # Pillow). A cloud-only install listed seven commands whose first
    # answer was "reinstall with --local", and field-tested agents
    # wandered into them. Present when the stack is, hidden when not.
    import importlib.util as _ilu
    local_surface = dev_surface or (
        _ilu.find_spec("PIL") is not None
        and _ilu.find_spec("playwright") is not None
    )

    if dev_surface:
        p = sub.add_parser("run", help="start a session and follow it", parents=[dash])
        p.add_argument("url")
        p.add_argument("-c", "--charter", required=True)
        p.add_argument("--origins")
        p.add_argument("--allow")
        p.add_argument("--steps", type=int, default=40)
        p.add_argument("--budget", type=int, default=480)
        p.add_argument("--no-follow", action="store_true")

    if local_surface:
        p = sub.add_parser("watch", help="film a browser session that anyone drives")
        p.add_argument("url")
        p.add_argument("--out")
        p.add_argument("--duration", type=float, default=120,
                       help="hard stop in seconds; stop early with the stop file")
        p.add_argument("--interval", type=float, default=0.7)
        p.add_argument("--origins")
        p.add_argument("--attach", action="store_true",
                       help="attach to a running Chrome on :9222; do not launch or reset tabs")
        p.add_argument("--headed", action="store_true",
                       help="use the visible Chrome on :9222 (BYO logged-in profile)")
        p.add_argument("--title", help="one line on what this session is about")
        p.add_argument("--notes", help="notes shown under the film in the dashboard")
        p.add_argument("--no-render", action="store_true",
                       help="record only; ship the record with qa cloud-render")

    if local_surface:
        p = sub.add_parser("author", help="brief in, demo film out, iterated until it passes")
        p.add_argument("url")
        p.add_argument("--brief", required=True)
        p.add_argument("--id")
        p.add_argument("--takes", type=int, default=3,
                       help="critique-loop budget: at most this many takes")
        p.add_argument("--motion", action="store_true",
                       help="the parked motion pipeline (director + HyperFrames)")

    p = sub.add_parser("doctor", help="verify the machine can record")

    p = sub.add_parser("login", help="connect this machine to your account")
    p.add_argument("--no-browser", action="store_true",
                   help="print the link instead of opening a browser")

    p = sub.add_parser("whoami", help="show the signed-in account")

    if local_surface:
        p = sub.add_parser("shot", help="one trustworthy screenshot, with receipts")
        p.add_argument("url")
        p.add_argument("--out", help="output file (.png/.jpg/.webp); default <host>-<ts>@2x.png")
        p.add_argument("--full", action="store_true", help="full page, lazy content loaded first")
        p.add_argument("--selector", help="capture one element (first match, scrolled into view)")
        p.add_argument("--padding", type=int, default=0, help="px of context around --selector")
        p.add_argument("--dark", action="store_true", help="emulate prefers-color-scheme: dark")
        p.add_argument("--width", type=int, help="viewport width override (this tab only)")
        p.add_argument("--wait", type=int, default=0, help="extra ms after the page settles")
        p.add_argument("--json", action="store_true", help="print a JSON result line")

    if local_surface:
        p = sub.add_parser("push", help="publish a watch session to the dashboard")
        p.add_argument("dir")

    if local_surface:
        p = sub.add_parser("cloud-render", help="ship a record; our runners render it")
        p.add_argument("dir")
        p.add_argument("--dry-run", action="store_true",
                       help="pack the record and print the calls; send nothing")

    p = sub.add_parser("connect",
                       help="sign in to a site inside the cloud recorder")
    p.add_argument("url", nargs="?", default="https://github.com/login")

    if local_surface:
        p = sub.add_parser("driver", help="print a driver template for a recording")

    if local_surface:
        p = sub.add_parser("python", help="run a script with questline's python")
        p.add_argument("rest", nargs=argparse.REMAINDER)

    p = sub.add_parser("mcp", help="MCP server over stdio, for editors that speak it")

    p = sub.add_parser("share", help="print embeddable snippets for a published session")
    p.add_argument("session", help="session id or data/watch/<id> path")

    if local_surface:
        p = sub.add_parser("pr", help="post a local recording to a pull request")
        p.add_argument("dir")
        p.add_argument("--pr")
        p.add_argument("--repo")

    p = sub.add_parser("linear", help="post a session to a Linear issue")
    p.add_argument("session", help="session id or data/watch/<id> path")
    p.add_argument("issue", help="issue identifier or URL, like QUE-123")

    if dev_surface:
        p = sub.add_parser("runs", help="list recent sessions", parents=[dash])
        p.add_argument("-n", type=int, default=15)

        p = sub.add_parser("report", help="print a session's findings and verdict", parents=[dash])
        p.add_argument("run_id")

        p = sub.add_parser("stop", help="stop a running session gracefully", parents=[dash])
        p.add_argument("run_id")

        p = sub.add_parser("nudge", help="send the agent a mid-run instruction", parents=[dash])
        p.add_argument("run_id")
        p.add_argument("text")

    args = parser.parse_args()
    base = args.api.rstrip("/")

    if args.cmd == "author":
        from runner.author import authored, one_shot
        sid = args.id or re.sub(r"[^a-z0-9]+", "-", args.brief.lower())[:24].strip("-")
        if getattr(args, "motion", False):
            one_shot(args.url, args.brief, sid)
        else:
            authored(args.url, args.brief, sid, takes_max=max(1, getattr(args, "takes", 3)))
        return

    if args.cmd in ("login", "whoami"):
        cloud = os.environ.get("QA_CLOUD_BASE", "https://app.questline.ai").rstrip("/")
        cred_path = os.path.expanduser("~/.qa-agent/credentials.json")

        if args.cmd == "whoami":
            if not os.path.exists(cred_path):
                sys.exit("qa whoami: not signed in. Run: qa login")
            cred = json.load(open(cred_path))
            data, err = _cloud_api(cloud, "/api/auth/get-session", token=cred.get("token"))
            if isinstance(err, str) or (err is None and data is None):
                # A blocked or offline network is not a dead credential.
                # Agent sandboxes proxy outbound traffic, and calling that
                # a bad token sends the agent to ask for a sign-in that
                # was never needed.
                print(f"{cred.get('email', 'signed in')} (could not reach "
                      f"{cloud} from here, so this is the stored account)")
                return
            if err or not data:
                sys.exit("qa whoami: the stored token no longer works. Run: qa login")
            u = data.get("user", {})
            print(f"{u.get('email')} ({u.get('name')}) via {cred.get('base', cloud)}")
            return

        device_login(cloud, open_browser=not getattr(args, "no_browser", False))
        return

    if args.cmd == "doctor":
        from runner.doctor import main as doctor_main
        return doctor_main()

    if args.cmd == "shot":
        # The caller's cwd is kept, so a relative --out lands where the
        # user expects.
        from runner.shot import shot
        shot(args.url, out=args.out, full=args.full, selector=args.selector,
             padding=args.padding, dark=args.dark, width=args.width,
             wait_ms=args.wait, as_json=args.json)
        return

    if args.cmd == "driver":
        # The template is the part agents improvise worst, so we ship one.
        from pathlib import Path as _P
        tpl = _P(__file__).resolve().parent / "assets" / "driver-template.py"
        print(tpl.read_text(), end="")
        return

    if args.cmd == "python":
        # questline's environment already holds Playwright, so a driver
        # runs without the project installing anything.
        import runpy
        rest = list(args.rest)
        if not rest:
            sys.exit("qa python: give a script to run, for example drive.py")
        sys.argv = rest
        runpy.run_path(rest[0], run_name="__main__")
        return

    if args.cmd == "share":
        sid = os.path.basename(os.path.normpath(args.session))
        cred, base = _cloud_cred("share")
        # Printing a link is not sharing it: films are private, so the
        # command that exists to hand one over has to say so to the
        # server, or the reader gets a page telling them it is private.
        req = urllib.request.Request(
            f"{base}/api/watch/{sid}/visibility",
            data=json.dumps({"shared": True}).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {cred.get('token', '')}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                json.loads(r.read() or b"null")
            print("shared    anyone with the link can watch this film")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print("note      this film is not yours to share, so the "
                      "links below work only for its workspace")
            else:
                print(f"note      could not mark it shared ({e.code}); the "
                      "links below may ask for a sign-in")
        except (urllib.error.URLError, TimeoutError, OSError):
            print("note      could not reach questline, so the links below "
                  "may ask for a sign-in")
        watch = f"{base}/watch/{sid}"
        gif = f"{base}/api/watch/{sid}/film.gif"
        print(f"page      {watch}")
        print(f"moment    {watch}?t=SECONDS")
        print()
        print("markdown (GitHub, Linear, most chats render the GIF inline):")
        print(f"  [![session film]({gif})]({watch})")
        print()
        print("plain gif " + gif)
        return

    if args.cmd == "push":
        from pathlib import Path
        from runner.push import push
        push(Path(args.dir))
        return

    if args.cmd == "cloud-render":
        cmd_cloud_render(args)
        return

    if args.cmd == "film":
        cmd_film(args)
        return

    if args.cmd == "connect":
        cmd_connect(args)
        return

    if args.cmd == "pr":
        from pathlib import Path
        from runner.pr import post
        post(Path(args.dir), args.repo, args.pr)
        return

    if args.cmd == "linear":
        sid = os.path.basename(os.path.normpath(args.session))
        cred_path = os.path.expanduser("~/.qa-agent/credentials.json")
        if not os.path.exists(cred_path):
            sys.exit("qa linear: not signed in. Run: qa login")
        cred = json.load(open(cred_path))
        req = urllib.request.Request(
            f"{cred.get('base', 'https://app.questline.ai')}/api/linear/deliver",
            data=json.dumps({"session": sid, "issue": args.issue}).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {cred.get('token', '')}"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", f"http {e.code}")
            except ValueError:
                msg = f"http {e.code}"
            sys.exit(f"qa linear: {msg}")
        print(f"[linear] commented on {out['issue']} with {sid}")
        print(f"  {out['commentUrl']}")
        return

    if args.cmd == "watch":
        from pathlib import Path
        from runner.style import check
        from runner.watch import watch
        url = args.url if args.url.startswith("http") else f"http://{args.url}"
        out = Path(args.out) if args.out else Path("data/watch") / time.strftime("%Y%m%d-%H%M%S")
        check(args.title or "", what="title")
        check(args.notes or "", what="notes")
        watch(
            url, out, args.duration, args.interval,
            (args.origins or "").split(","), args.attach,
            headed=args.headed, title=args.title or "", notes=args.notes or "",
            render=not args.no_render,
        )
        return

    if args.cmd == "mcp":
        from runner.mcp_cloud import main as mcp_main
        mcp_main()
        return
    if args.cmd == "run":
        cmd_run(args, base)
    elif args.cmd == "runs":
        cmd_runs(args, base)
    elif args.cmd == "report":
        cmd_report(args, base)
    elif args.cmd == "stop":
        api(base, f"/api/runs/{args.run_id}", {"action": "stop"}, method="PATCH")
        print("stop requested — the agent finishes its answer first")
    elif args.cmd == "nudge":
        api(base, f"/api/runs/{args.run_id}", {"action": "nudge", "text": args.text}, method="PATCH")
        print("sent")


if __name__ == "__main__":
    main()
