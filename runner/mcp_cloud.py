"""qa mcp: the recorder as an MCP server over stdio.

Editors that speak MCP (Cursor, Claude Code, Claude Desktop, VS Code)
get two tools: film, which queues a cloud film and waits for the link,
and film_status, which reads one job. Both call the same dashboard API
the CLI uses, with the credential the machine already holds, so no
token is ever written into a project file.

The transport is newline-delimited JSON-RPC on stdio, per the MCP
spec's stdio transport. Stdout carries protocol messages only; anything
human goes to stderr. Stdlib only: this ships in the base wheel.

Sign-in stays out of band on purpose. A browser opening mid-protocol
would hang the client, so a machine with no credential gets a text
error naming the one command that fixes it.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

PROTOCOL = "2025-06-18"

# MCP Apps (the io.modelcontextprotocol/ui extension): when the client
# says it renders text/html;profile=mcp-app, the film tool carries a
# ui resource and the editor shows a playing film inline instead of a
# still image. Everything else about the tool is unchanged, so a
# client without the extension gets exactly the old behavior.
APP_MIME = "text/html;profile=mcp-app"
PLAYER_URI = "ui://questline/player.html"
UI_CAPABLE = False


def _player_html() -> str:
    path = os.path.join(os.path.dirname(__file__), "assets", "player.html")
    with open(path, encoding="utf-8") as f:
        return f.read()

TOOLS = [
    {
        "name": "film",
        "description": (
            "Film a web page with the questline recorder and return the "
            "watch link plus a local animated image to embed. The target "
            "is a deployed URL, a preview URL, or a port on this machine "
            "like localhost:3000. Name each thing that changed in shots: "
            "the film plays a beat per shot, and a shot written "
            "'drag <thing> to <thing>' performs a real drag. Takes about "
            "two minutes; the call waits and returns the finished film."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "what to film: URL, preview, or localhost:PORT",
                },
                "brief": {
                    "type": "string",
                    "description": "one changelog line; titles the film",
                },
                "shots": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 8,
                    "description": "one line per change; each becomes a beat",
                },
            },
            "required": ["target", "brief"],
        },
    },
    {
        "name": "film_status",
        "description": "Status of one film job by id, with the watch link when done.",
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
]


def _cred() -> dict | None:
    try:
        with open(os.path.expanduser("~/.qa-agent/credentials.json")) as f:
            c = json.load(f)
        return c if c.get("token") else None
    except (OSError, ValueError):
        return None


def _text(payload: str, is_error: bool = False) -> dict:
    out: dict = {"content": [{"type": "text", "text": payload}]}
    if is_error:
        out["isError"] = True
    return out


NO_ACCOUNT = (
    "This machine is not signed in to questline. Run `qa film <target> "
    "--brief \"...\"` once in a terminal; the first run opens a browser "
    "for the human to approve. After that this tool works."
)


def _call_film(args: dict) -> dict:
    cred = _cred()
    if not cred:
        return _text(NO_ACCOUNT, is_error=True)
    target = str(args.get("target", "")).strip()
    brief = str(args.get("brief", "")).strip()
    shots = [str(s).strip() for s in args.get("shots") or [] if str(s).strip()][:8]
    if not target:
        return _text("film needs a target.", is_error=True)

    # The CLI already knows every path: channel for this machine's
    # ports, direct for public addresses, refusals with reasons. Run it
    # as a subprocess so its prints (protocol-unsafe on stdout) land in
    # a pipe we read, and its waiting loop does the waiting.
    import subprocess

    cmd = [sys.executable, "-m", "runner.cli", "film", target, "--brief", brief]
    for s in shots:
        cmd += ["--show", s]
    try:
        run = subprocess.run(
            cmd, capture_output=True, text=True, timeout=560,
            env={**os.environ, "QA_NONINTERACTIVE": "1"},
        )
    except subprocess.TimeoutExpired:
        return _text("the film did not finish within 9 minutes.", is_error=True)
    out = (run.stdout or "") + (("\n" + run.stderr) if run.stderr else "")
    if run.returncode != 0:
        return _text(out.strip() or "qa film failed with no output.", is_error=True)

    # The paste block is the deliverable: watch link plus the local
    # animated image path the editor can embed.
    lines = [l for l in out.splitlines() if l.strip()]
    keep = []
    for i, l in enumerate(lines):
        if l.startswith("ready") or "paste this into your reply:" in l:
            keep = lines[i:]
            break
    result = _text("\n".join(keep) if keep else out.strip())

    # For the inline player: the watch URL plus 24 h signed artifact
    # URLs, because the app's iframe carries no cookies. Small JSON;
    # the film bytes never enter the tool result.
    import re as _re
    m = _re.search(r"https://\S+/watch/(film-[A-Za-z0-9_-]+)", out)
    if m:
        sid = m.group(1)
        jid = sid[len("film-"):]
        base = cred.get("base", "https://app.questline.ai")
        try:
            req = urllib.request.Request(
                f"{base}/api/film/{jid}",
                headers={"Authorization": f"Bearer {cred['token']}"})
            with urllib.request.urlopen(req, timeout=15) as r:
                job = json.loads(r.read() or b"null") or {}
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            job = {}
        pt = job.get("playback")
        sc = {"title": brief or sid, "watchUrl": f"{base}/watch/{sid}"}
        if pt:
            sc["film"] = f"{base}/api/watch/{sid}/film.webm?pt={pt}"
            sc["poster"] = f"{base}/api/watch/{sid}/poster.jpg?pt={pt}"
        result["structuredContent"] = sc
    return result


def _call_status(args: dict) -> dict:
    cred = _cred()
    if not cred:
        return _text(NO_ACCOUNT, is_error=True)
    base = cred.get("base", "https://app.questline.ai")
    jid = str(args.get("job_id", "")).strip().replace("film-", "")
    if not jid:
        return _text("film_status needs a job_id.", is_error=True)
    req = urllib.request.Request(
        f"{base}/api/film/{jid}",
        headers={"Authorization": f"Bearer {cred['token']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            job = json.loads(r.read() or b"null") or {}
    except urllib.error.HTTPError as e:
        return _text(f"the fleet answered {e.code} for job {jid}.", is_error=True)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return _text(f"cannot reach questline ({e}).", is_error=True)
    bits = [f"status: {job.get('status', 'unknown')}"]
    if job.get("watchUrl"):
        bits.append(f"watch: {job['watchUrl']}")
    if job.get("error"):
        bits.append(f"error: {job['error']}")
    return _text("\n".join(bits))


def _handle(msg: dict) -> dict | None:
    mid = msg.get("id")
    method = msg.get("method", "")
    if method == "initialize":
        global UI_CAPABLE
        caps = (msg.get("params") or {}).get("capabilities") or {}
        ext = (caps.get("extensions") or {}).get("io.modelcontextprotocol/ui") or {}
        UI_CAPABLE = APP_MIME in (ext.get("mimeTypes") or [])
        try:
            from importlib.metadata import version
            v = version("questline")
        except Exception:
            v = "dev"
        return {
            "jsonrpc": "2.0", "id": mid,
            "result": {
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "questline", "version": v},
            },
        }
    if method in ("notifications/initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        tools = TOOLS
        if UI_CAPABLE:
            tools = [dict(t) for t in TOOLS]
            for t_ in tools:
                if t_["name"] == "film":
                    t_["_meta"] = {"ui": {"resourceUri": PLAYER_URI}}
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}
    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"resources": [{
            "uri": PLAYER_URI,
            "name": "questline film player",
            "description": "plays the finished film inline",
            "mimeType": APP_MIME,
            "_meta": {"ui": {"csp": {
                "resourceDomains": ["https://app.questline.ai"],
                "connectDomains": [],
            }}},
        }]}}
    if method == "resources/read":
        uri = (msg.get("params") or {}).get("uri")
        if uri != PLAYER_URI:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": f"no resource {uri}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": {"contents": [{
            "uri": PLAYER_URI, "mimeType": APP_MIME, "text": _player_html(),
        }]}}
    if method == "tools/call":
        name = (msg.get("params") or {}).get("name")
        args = (msg.get("params") or {}).get("arguments") or {}
        if name == "film":
            result = _call_film(args)
        elif name == "film_status":
            result = _call_status(args)
        else:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32602, "message": f"no tool named {name}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    if mid is None:
        return None  # unknown notification: ignore per spec
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": f"method {method} not found"}}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            reply = _handle(msg)
        except Exception as e:  # a tool crash must not kill the server
            reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                     "error": {"code": -32603, "message": str(e)[:300]}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
