"""Connections, fleet side: a live takeover view of the fleet's Chrome.

A connect job opens a sign-in page in the persistent fleet profile and
serves this page through a tunnel. The user sees the remote screen,
clicks and types into it, signs in, and presses "I am done". What
persists is the signed-in session in the Chrome profile; the password
went straight into the remote Chrome and was never stored, logged, or
recorded. Nothing films during takeover: the tap is not running.

The transport is deliberately plain: JPEG frames polled over HTTP and
input events posted back, both gated by a random key that lives only in
the tunnel URL. A login flow is a form and a couple of redirects; it
does not need WebRTC.
"""

from __future__ import annotations

import hmac
import json
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VIEW_W, VIEW_H = 1280, 800

PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>questline — sign in to the recorder</title>
<style>
  body { margin: 0; background: #101014; color: #e8e8ec;
         font: 14px/1.45 -apple-system, system-ui, sans-serif; }
  header { display: flex; gap: 12px; align-items: center; padding: 10px 14px; }
  header b { font-weight: 600; }
  #screen { display: block; width: min(96vw, 1280px); margin: 0 auto 10px;
            border: 1px solid #2a2a32; border-radius: 6px; cursor: crosshair;
            background: #000; }
  .bar { display: flex; gap: 8px; width: min(96vw, 1280px); margin: 0 auto 14px;
         align-items: center; }
  input[type=text] { flex: 1; padding: 8px 10px; border-radius: 6px;
         border: 1px solid #2a2a32; background: #17171d; color: #e8e8ec; }
  button { padding: 8px 14px; border-radius: 6px; border: 1px solid #2a2a32;
         background: #1d1d24; color: #e8e8ec; cursor: pointer; }
  button:hover { background: #26262e; }
  #done { border-color: #3d6; }
  #status { color: #9a9aa4; margin-left: auto; }
</style>
<header>
  <b>Remote sign-in</b>
  <span>Click and type on the screen below. Your keys go to the remote
  Chrome, not to questline. When the site shows you as signed in, press
  the done button.</span>
</header>
<img id="screen" width="1280" height="800" alt="remote screen">
<div class="bar">
  <input id="text" type="text"
    placeholder="Long text (a password from your manager): paste here, then Send">
  <button id="send">Send</button>
  <button id="done">I am done — save the session</button>
  <span id="status">connecting…</span>
</div>
<script>
  const K = new URLSearchParams(location.search).get("k") || "";
  const img = document.getElementById("screen");
  const status = document.getElementById("status");
  const box = document.getElementById("text");
  let stopped = false;

  async function post(cmd) {
    const r = await fetch("/input?k=" + encodeURIComponent(K), {
      method: "POST", body: JSON.stringify(cmd) });
    if (!r.ok) throw new Error("input " + r.status);
  }

  async function frames() {
    while (!stopped) {
      try {
        const r = await fetch("/frame?k=" + encodeURIComponent(K),
                              { cache: "no-store" });
        if (r.status === 410) { status.textContent = "session ended"; return; }
        if (r.ok) {
          const b = await r.blob();
          const old = img.src;
          img.src = URL.createObjectURL(b);
          if (old) URL.revokeObjectURL(old);
          status.textContent = "live";
        }
      } catch (e) { status.textContent = "reconnecting…"; }
      await new Promise(res => setTimeout(res, 650));
    }
  }

  img.addEventListener("click", (e) => {
    const rect = img.getBoundingClientRect();
    post({ kind: "click",
           x: Math.round((e.clientX - rect.left) * (1280 / rect.width)),
           y: Math.round((e.clientY - rect.top) * (800 / rect.height)) })
      .catch(() => {});
  });

  const PASS = new Set(["Enter","Backspace","Tab","Escape","Delete",
    "ArrowLeft","ArrowRight","ArrowUp","ArrowDown","Home","End"]);
  document.addEventListener("keydown", (e) => {
    if (document.activeElement === box) return;  // typing in the local box
    if (e.metaKey || e.ctrlKey) return;          // keep browser shortcuts local
    if (e.key.length === 1) {
      e.preventDefault();
      post({ kind: "text", text: e.key }).catch(() => {});
    } else if (PASS.has(e.key)) {
      e.preventDefault();
      post({ kind: "key", key: e.key }).catch(() => {});
    }
  });

  document.getElementById("send").addEventListener("click", () => {
    if (!box.value) return;
    post({ kind: "text", text: box.value }).then(() => { box.value = ""; })
      .catch(() => {});
  });
  box.addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("send").click();
  });

  document.getElementById("done").addEventListener("click", async () => {
    stopped = true;
    await fetch("/done?k=" + encodeURIComponent(K), { method: "POST" });
    status.textContent = "saved — you can close this tab";
    document.getElementById("done").disabled = true;
  });

  frames();
</script>
"""


def serve_takeover(
    url: str,
    profile_dir: str,
    port: int = 8899,
    key: str = "",
    max_s: float = 600.0,
    chrome_args: list[str] | None = None,
) -> str:
    """Blocks until the user presses done or max_s passes. Returns
    "done" or "timeout". The profile_dir holds whatever sessions the
    sign-in produced."""
    from playwright.sync_api import sync_playwright

    cmds: queue.Queue = queue.Queue()
    state = {"done": False, "reason": "timeout"}
    deadline = time.time() + max_s

    def worker() -> None:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                profile_dir,
                headless=True,
                args=chrome_args or [],
                viewport={"width": VIEW_W, "height": VIEW_H},
                device_scale_factor=1,
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=30000)
            except Exception:
                pass  # the frame loop shows whatever state the page is in
            while not state["done"] and time.time() < deadline:
                try:
                    kind, payload, reply = cmds.get(timeout=0.4)
                except queue.Empty:
                    continue
                try:
                    # Redirect chains and OAuth hops can spawn tabs; the
                    # newest page is the one the user is looking at.
                    pg = ctx.pages[-1] if ctx.pages else page
                    if kind == "frame":
                        reply.put(pg.screenshot(type="jpeg", quality=55))
                    elif kind == "click":
                        pg.mouse.click(float(payload["x"]), float(payload["y"]))
                        reply.put(b"ok")
                    elif kind == "text":
                        pg.keyboard.insert_text(str(payload["text"])[:512])
                        reply.put(b"ok")
                    elif kind == "key":
                        pg.keyboard.press(str(payload["key"])[:24])
                        reply.put(b"ok")
                    else:
                        reply.put(b"err:unknown")
                except Exception as e:
                    reply.put(f"err:{type(e).__name__}".encode())
            ctx.close()  # flushes the profile to disk

    def ask(kind: str, payload: dict) -> bytes:
        reply: queue.Queue = queue.Queue()
        cmds.put((kind, payload, reply))
        try:
            return reply.get(timeout=15)
        except queue.Empty:
            return b"err:busy"

    class Handler(BaseHTTPRequestHandler):
        def _authed(self) -> bool:
            q = parse_qs(urlparse(self.path).query)
            got = (q.get("k") or [""])[0]
            return bool(key) and hmac.compare_digest(got, key)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not self._authed():
                self._send(403, b"forbidden", "text/plain")
                return
            route = urlparse(self.path).path
            if route == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif route == "/frame":
                if state["done"]:
                    self._send(410, b"ended", "text/plain")
                    return
                frame = ask("frame", {})
                if frame.startswith(b"err:"):
                    self._send(503, frame, "text/plain")
                else:
                    self._send(200, frame, "image/jpeg")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self) -> None:
            if not self._authed():
                self._send(403, b"forbidden", "text/plain")
                return
            route = urlparse(self.path).path
            if route == "/done":
                state["done"] = True
                state["reason"] = "done"
                self._send(200, b"ok", "text/plain")
                return
            if route == "/input":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    cmd = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
                except ValueError:
                    self._send(400, b"bad json", "text/plain")
                    return
                kind = cmd.get("kind")
                if kind not in ("click", "text", "key"):
                    self._send(400, b"bad kind", "text/plain")
                    return
                out = ask(kind, cmd)
                self._send(200 if not out.startswith(b"err:") else 503, out, "text/plain")
                return
            self._send(404, b"not found", "text/plain")

        def log_message(self, *a) -> None:  # keystrokes never reach a log
            pass

    wt = threading.Thread(target=worker, daemon=True)
    wt.start()
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    st = threading.Thread(target=server.serve_forever, daemon=True)
    st.start()
    try:
        while not state["done"] and time.time() < deadline:
            time.sleep(0.5)
    finally:
        state["done"] = True
        server.shutdown()
        wt.join(timeout=20)
    return state["reason"]
