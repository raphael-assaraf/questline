"""Raw-CDP evidence tap + origin policy.

Two independent layers on one websocket:

POLICY (browser session, race-free): Fetch.enable on the ROOT browser session
pauses every document request browser-wide — including the very first request
of a tab created externally (target=_blank, window.open, /json/new) — before
any per-target attach exists. Per-target interception loses that race: on
doorbell.io run OeIn3dxV, footer links opened new tabs whose first navigation
outran Fetch.enable and off-allowlist subdomains loaded unblocked. A paused
request waits for our verdict, so target discovery can lag without a hole.
Top-frame test: a page's main-frame id EQUALS its targetId, so frameId ∈
discovered page targets ⇔ top frame; OOPIF subframes appear as type "iframe"
targets and are allowed (embeds); unknown frames FAIL CLOSED when off-origin.

EVIDENCE (per-target sessions): console/network/screenshots via auto-attach +
initial sweep. Sessions are pruned on destroy/detach; capture falls back to
the next live session (run O0OzAfrv lost every screenshot to a stale session).

Runs an asyncio loop in a dedicated thread; the public methods are thread-safe.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from typing import Any, Callable

import websockets

CDP_HTTP = "http://localhost:9222"

# Event kinds that count as Tier-1 objective evidence.
EVIDENCE_KINDS = {
    "console",
    "pageerror",
    "http_error",
    "requestfailed",
    "browser_log",
    "policy_block",
}

# Origins that are always fine (browser plumbing, blank tabs).
ALWAYS_ALLOWED = {"about:", "chrome:", "chrome-extension:", "devtools:", "data:"}

# Passive input recorder, injected into every document. Capture-phase
# listeners push {k, t, x, y, ...} batches through the __qaInput binding:
# 'm' move (50ms throttle), 'd' pointerdown, 'c' click (with the element hit
# and isTrusted), 'k' keydown (label only — printable keys are recorded as
# '•', never their character), 's' scroll, 'u' DOM mutation count (250ms).
# Strictly read-only: no preventDefault, no DOM writes, element text is read
# only from buttons/links (never from inputs). This is the film's cursor
# track AND the independent proof that a click actually reached an element.
_INPUT_JS = """
(() => { try {
  if (window.__qaInputArmed) return; window.__qaInputArmed = 1;
  const buf = [];
  const flush = () => { if (!buf.length || !window.__qaInput) return;
    try { window.__qaInput(JSON.stringify(buf.splice(0))) } catch (e) {} };
  setInterval(flush, 180);
  const now = () => Date.now() / 1000;
  // Drivers may name what they are doing; the film renders these as
  // chapter cards. Harness-owned channel, same as every other record.
  window.__qaMark = (label) => { try {
    buf.push({k:'g', t: now(), label: String(label).slice(0, 80)}); flush();
  } catch (e) {} };
  // Drivers may direct the camera at a region: label + viewport-CSS rect,
  // or a selector resolved here. The record carries the box; what a
  // renderer does with it is that renderer's grammar (the presentation
  // camera eases onto it, the evidence render ignores it).
  window.__qaZoom = (label, x, y, w, h) => { try {
    if (x === undefined) { const el = document.querySelector(label);
      if (!el) return; const r = el.getBoundingClientRect();
      x = r.x; y = r.y; w = r.width; h = r.height; }
    buf.push({k:'z', t: now(), label: String(label || '').slice(0, 80),
      bb: [Math.round(x), Math.round(y), Math.round(w), Math.round(h)]});
    flush();
  } catch (e) {} };
  const sel = el => { let s = el.tagName.toLowerCase();
    if (el.id) s += '#' + el.id;
    else if (el.classList && el.classList.length) s += '.' + el.classList[0];
    return s; };
  const txt = el => {
    if (el.tagName === 'BUTTON' || el.tagName === 'A')
      return (el.innerText || '').trim().slice(0, 40);
    // Form fields are named by their static UI copy (label, placeholder),
    // never by what the user typed into them.
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT')
      return (el.getAttribute('aria-label') || el.getAttribute('placeholder')
              || el.name || '').trim().slice(0, 40);
    return '';
  };
  // Durable anchor for clicks: a short selector path, the ARIA role and
  // accessible name, and the CSS-px bounding box. Ties the click to a
  // code-findable node and to screenshot pixels.
  const anchor = el => { try {
    const parts = []; let n = el;
    for (let i = 0; n && n.tagName && i < 4; i++) {
      let p = n.tagName.toLowerCase();
      if (n.id) { parts.unshift(p + '#' + n.id); break; }
      const ti = n.getAttribute && (n.getAttribute('data-testid') || n.getAttribute('data-test'));
      if (ti) { parts.unshift(p + '[data-testid="' + ti + '"]'); break; }
      if (n.classList && n.classList.length) p += '.' + n.classList[0];
      const par = n.parentElement;
      if (par) { const sib = [...par.children].filter(c => c.tagName === n.tagName);
        if (sib.length > 1) p += ':nth-of-type(' + (sib.indexOf(n) + 1) + ')'; }
      parts.unshift(p); n = par;
    }
    const r = el.getBoundingClientRect();
    return { path: parts.join(' > ').slice(0, 160),
             role: el.getAttribute('role') || ({A:'link',BUTTON:'button',INPUT:'textbox',
               SELECT:'combobox',TEXTAREA:'textbox'})[el.tagName] || '',
             name: (el.getAttribute('aria-label') || txt(el)
                    || el.getAttribute('placeholder') || '').slice(0, 60),
             bb: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)] };
  } catch (e) { return null; } };
  let lm = 0;
  addEventListener('pointermove', e => { const t = now();
    if (t - lm < 0.05) return; lm = t;
    buf.push({k:'m', t, x: Math.round(e.clientX), y: Math.round(e.clientY)});
  }, {passive: true, capture: true});
  addEventListener('pointerdown', e => buf.push({k:'d', t: now(),
    x: Math.round(e.clientX), y: Math.round(e.clientY)}),
    {passive: true, capture: true});
  addEventListener('click', e => { const el = e.target;
    const hit = (el && el.closest)
      ? (el.closest('button,a,[role="button"],input,select,label') || el) : el;
    buf.push({k:'c', t: now(), x: Math.round(e.clientX), y: Math.round(e.clientY),
      el: hit && hit.tagName ? sel(hit) : '', txt: hit && hit.tagName ? txt(hit) : '',
      a: hit && hit.tagName ? anchor(hit) : null,
      tr: e.isTrusted ? 1 : 0});
    flush(); }, {passive: true, capture: true});
  addEventListener('keydown', e => buf.push({k:'k', t: now(),
    key: e.key && e.key.length > 1 ? e.key : '•'}), {passive: true, capture: true});
  let ls = 0;
  addEventListener('scroll', () => { const t = now();
    if (t - ls < 0.06) return; ls = t;
    buf.push({k:'s', t, y: Math.round(window.scrollY)});
  }, {passive: true, capture: true});
  // A playing <video> repaints without input or DOM mutations; this
  // heartbeat is what keeps the motion track filming it.
  setInterval(() => { try {
    if ([...document.querySelectorAll('video')].some(
        v => !v.paused && !v.ended && v.readyState > 2))
      buf.push({k:'v', t: now()});
  } catch (e) {} }, 500);
  let mn = 0, mt = null;
  const armObs = () => { try {
    new MutationObserver(ms => { mn += ms.length; if (mt) return;
      mt = setTimeout(() => { if (mn) buf.push({k:'u', t: now(), n: mn});
        mn = 0; mt = null; }, 250);
    }).observe(document.documentElement,
      {subtree: true, childList: true, attributes: true, characterData: true});
  } catch (e) {} };
  if (document.documentElement) armObs();
  else addEventListener('DOMContentLoaded', armObs, {once: true});
} catch (e) {} })()
"""


LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]", "0.0.0.0"}


def same_family(a: str, b: str) -> bool:
    """The same site owner: exact origin, apex and its www, http and
    its https, or the localhost family. The trust boundary a canonical
    redirect itself asserts, and no wider."""
    import urllib.parse as _up
    pa, pb = _up.urlsplit(a.lower()), _up.urlsplit(b.lower())
    ha, hb = pa.hostname or "", pb.hostname or ""
    if not ha or not hb:
        return False
    if ha in LOCAL_HOSTS and hb in LOCAL_HOSTS:
        return (pa.port or 80) == (pb.port or 80)
    strip = lambda h: h[4:] if h.startswith("www.") else h
    if strip(ha) == strip(hb):
        return True
    tail = lambda h: ".".join(h.split(".")[-2:])
    return "." in ha and "." in hb and tail(ha) == tail(hb)


def _origin(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        return f"{p.scheme}://{p.netloc}".lower()
    except ValueError:
        return ""


class EvidenceTap:
    def __init__(
        self,
        allowed_origins: list[str],
        emit: Callable[[dict], None],
        buffer_s: float = 30.0,
        ring_max: int = 2000,
        record_input: bool = False,
        cdp_http: str = CDP_HTTP,
        body_dir: str | None = None,
    ) -> None:
        # Entries arrive as full origins or as bare hosts (the pages
        # list sends hosts). The policy compares full origins, so a
        # bare host expands to both schemes here or it never matches.
        self.allowed = set()
        for o in allowed_origins:
            o = o.lower().rstrip("/")
            if "://" in o:
                self.allowed.add(o)
            else:
                self.allowed.add(f"https://{o}")
                self.allowed.add(f"http://{o}")
        self.emit = emit  # called from tap thread with each evidence event
        self.buffer_s = buffer_s
        self.record_input = record_input  # inject _INPUT_JS + __qaInput binding
        self.cdp_http = cdp_http
        self.ring: deque[dict] = deque(maxlen=ring_max)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        # Dismiss JS dialogs when nobody is at the keyboard. A headed
        # session leaves them to the human.
        self.auto_dialogs = True
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._sessions: dict[str, str] = {}  # target_id -> session_id (evidence)
        self._page_targets: set[str] = set()  # page targetIds == their main frame ids
        self._iframe_targets: set[str] = set()  # OOPIF targets (never policy-blocked)
        self._last_nav: dict[str, float] = {}  # session_id -> last top-frame nav ts
        self._req_urls: dict[str, str] = {}  # requestId -> url (for loadingFailed)
        # Response bodies for same-origin JSON, written out-of-line and
        # referenced by file. The API payload behind a UI bug is the one
        # thing screenshots cannot show. Body files are secret material,
        # like everything else in the session directory.
        self._body_dir = None
        if body_dir:
            from pathlib import Path

            self._body_dir = Path(body_dir)
            self._body_dir.mkdir(parents=True, exist_ok=True)
        self._body_wanted: dict[str, dict] = {}  # requestId -> response meta
        self._bodies_saved = 0
        # Motion track: burst JPEG captures while the page moves. The
        # 0.7 s PNG stills stay the sharp anchors; these are the truth
        # BETWEEN them — a scroll, a playing video, a transition — which
        # no still cadence and no fullpage synthesis can represent on a
        # page that animates with scroll. Page.startScreencast was tried
        # and rejected: its ack-clocked BeginFrames stall compositor
        # scrolling in headless (wheel input went dead under the stream),
        # and the mode can outlive the client. Bursting the proven
        # fire-and-forget capture path changes nothing about how the
        # page runs.
        self._motion_busy = False
        self._motion_deadline = 0.0
        self._motion_n = 0
        # Clip metrics for motion frames, refreshed at most twice a
        # second: the per-frame getLayoutMetrics round-trip was ~15% of
        # the motion cadence.
        self._motion_clip: tuple[str, dict, float] | None = None
        # First sane viewport seen per session. captureBeyondViewport sets a
        # device-metrics override while it works; a regular capture that reads
        # metrics inside that window gets inflated numbers, and a clip larger
        # than the window then RESIZES the headless window until the next
        # navigation (qa-dashboard-3: every fullpage was followed by 70 s of
        # 2560x1600 layouts). Clips never exceed this baseline.
        self._base_vp: dict[str, tuple[float, float]] = {}
        self._fullpage_busy = False
        self._send = None  # set inside the loop

    # ── public, thread-safe ────────────────────────────────────────────────

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="evidence-tap", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise RuntimeError("evidence tap failed to connect to Chrome :9222")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def window(self, seconds: float = 12.0) -> list[dict]:
        """Frozen copies of evidence events from the last N seconds, in the
        contract shape: {at, kind, payload}."""
        cutoff = time.time() - seconds
        out = []
        for e in list(self.ring):
            if e["at"] >= cutoff and e["kind"] in EVIDENCE_KINDS:
                payload = {k: v for k, v in e.items() if k not in ("at", "kind")}
                out.append({"at": e["at"], "kind": e["kind"], "payload": payload})
        return out

    # Kinds that mean "something broke the UI may be hiding" — the evidence
    # the agent's brain cannot see on its own (it only gets screenshots).
    CONCERNING_KINDS = ("http_error", "pageerror", "console", "requestfailed")

    def concerning_since(self, ts: float) -> list[dict]:
        """Error-class evidence recorded after ts, one compact line each.
        Feeds the agent the network/console truth behind a UI that may be
        lying (the console-net gauntlet fixture proved the agent trusts a
        green success message over a 404 it never sees)."""
        out = []
        for e in list(self.ring):
            if e["at"] <= ts or e["kind"] not in self.CONCERNING_KINDS:
                continue
            if e["kind"] == "http_error":
                out.append(f"HTTP {e.get('status')} {e.get('url', '')[:120]}")
            elif e["kind"] == "pageerror":
                out.append(f"uncaught: {e.get('text', '')[:140]}")
            elif e["kind"] == "console":
                out.append(f"console.{e.get('level', 'error')}: {e.get('text', '')[:140]}")
            elif e["kind"] == "requestfailed":
                err = e.get("error", "")
                # skip our own policy blocks — those are expected, not site bugs
                if e.get("blocked_reason") or "BlockedByClient" in str(err):
                    continue
                out.append(f"request failed: {err[:80]} {e.get('url', '')[:100]}")
        return out

    def resolve_anchor(self, x: int, y: int) -> dict | None:
        """Element at viewport (x, y) on the active page → {selector, x, y, w, h}."""
        if not self._loop:
            return None
        fut = asyncio.run_coroutine_threadsafe(self._resolve_anchor(x, y), self._loop)
        try:
            return fut.result(timeout=5)
        except Exception:
            return None

    def normalize_scroll(self) -> None:
        """Work around H SDK crash on fractional scroll offsets."""
        if not self._loop:
            return
        fut = asyncio.run_coroutine_threadsafe(self._eval_all("window.scrollTo(0,0)"), self._loop)
        try:
            fut.result(timeout=5)
        except Exception:
            pass

    def navigate(self, url: str) -> None:
        """Point the active page at url, through the tap's own session.

        Arming used to happen after the first navigation, and
        Network.enable is not retroactive: the film of a broken first
        paint had an empty evidence strip for the one moment that broke
        it. The recorder now arms on about:blank and navigates here.

        Fire-and-settle on purpose: a cross-origin navigation swaps the
        renderer process, the old session dies mid-command, and the
        Page.navigate reply is simply lost (measured: both Fetch hops
        continued, the page landed, the reply never came). The health
        check that follows is the confirmation.
        """
        if not self._loop:
            return
        asyncio.run_coroutine_threadsafe(self._navigate(url), self._loop)

    async def _navigate(self, url: str) -> None:
        # Wait for the attach: on a cold fleet container the session
        # lands later than any fixed settle. Firing into an empty
        # session list sent nothing, the tab never left about:blank,
        # and the health check refused every channel film after the
        # 2026-08-25 20:31 deploy. The wait is bounded; the health
        # check remains the judge of the outcome.
        for _ in range(40):
            sids = self._live_sessions()
            if sids:
                await self._send("Page.navigate", {"url": url},
                                 session_id=sids[-1], timeout=3)
                return
            await asyncio.sleep(0.25)

    def page_has_content(self) -> bool:
        """Whether the active document has real text: the second signal
        for the health probe, because a dark boot screen compresses
        under the byte floor while being perfectly alive."""
        if not self._loop:
            return False
        fut = asyncio.run_coroutine_threadsafe(self._text_len(), self._loop)
        try:
            return (fut.result(timeout=5) or 0) > 40
        except Exception:
            return False

    async def _text_len(self) -> int:
        # Text or a painted image: a static kit page of large PNGs has
        # under 40 chars of text and is fully rendered (2026-08-26).
        for sid in reversed(self._live_sessions()):
            res = await self._send(
                "Runtime.evaluate",
                {"expression":
                 "(document.body && document.body.innerText || '').length"
                 " + ([...document.images].some(i => i.complete && i.naturalWidth > 32) ? 1000 : 0)",
                 "returnByValue": True},
                session_id=sid, timeout=4,
            )
            try:
                return int(res["result"]["value"])
            except (KeyError, TypeError, ValueError):
                return 0
        return 0

    def capture_to(self, dest: str) -> None:
        """Fire-and-forget PNG of the active page to dest (our own artifact —
        H's local-session image URLs are broken as of v1.0.7). Never blocks:
        mid-interaction captures can take a while; the file lands when ready."""
        if not self._loop:
            return
        self._loop.call_soon_threadsafe(
            lambda: self._loop.create_task(self._capture_to(dest))
        )

    def motion_burst_until(self, dir_path: str, until: float) -> None:
        """The motion track: back-to-back JPEG captures into
        dir_path/motion-<ms>.jpg while the page moves. Self-scheduling —
        each capture starts as the previous lands, so cadence is the
        capture round-trip (~150-170 ms), not the caller's tick. Calling
        again only extends the deadline. The budget stops a page that
        never settles from flooding the record."""
        self._motion_deadline = max(self._motion_deadline, until)
        if not self._loop or self._motion_busy or self._motion_n >= 1500:
            return
        self._motion_busy = True
        self._loop.call_soon_threadsafe(
            lambda: self._loop.create_task(self._motion_loop(dir_path))
        )

    async def _motion_loop(self, dir_path: str) -> None:
        try:
            while (time.time() < self._motion_deadline
                   and self._motion_n < 1500
                   and not self._stop.is_set()):
                await self._capture_to("", fast_dir=dir_path)
                await asyncio.sleep(0.01)
        finally:
            self._motion_busy = False

    def capture_fullpage_to(self, dest: str) -> None:
        """Fire-and-forget FULL-PAGE PNG (captureBeyondViewport). One per page
        state lets a renderer synthesize smooth scroll at any offset instead
        of jumping between viewport stills."""
        if not self._loop:
            return
        self._loop.call_soon_threadsafe(
            lambda: self._loop.create_task(self._capture_fullpage(dest))
        )

    def capture_ax_to(self, dest: str) -> None:
        """Fire-and-forget accessibility-tree snapshot: the page structure as
        compact text an agent can grep, the way chrome-devtools-mcp presents
        pages. One per page state, alongside the full-page capture."""
        if not self._loop:
            return
        self._loop.call_soon_threadsafe(
            lambda: self._loop.create_task(self._capture_ax(dest))
        )

    async def _capture_ax(self, dest: str) -> None:
        if not self._send:
            return
        for sid in reversed(self._live_sessions()):
            res = await self._send(
                "Accessibility.getFullAXTree", {"depth": 24}, session_id=sid, timeout=15
            )
            nodes = (res or {}).get("nodes")
            if not nodes:
                if res and (res.get("error") or {}).get("code") == -32001:
                    self._prune_session(sid)
                    continue
                return
            by_id = {n["nodeId"]: n for n in nodes}
            lines: list[str] = []

            def walk(node_id: str, depth: int) -> None:
                if len(lines) > 1500 or depth > 24:
                    return
                n = by_id.get(node_id)
                if n is None:
                    return
                if n.get("ignored"):
                    for c in n.get("childIds", []):
                        walk(c, depth)
                    return
                role = ((n.get("role") or {}).get("value")) or ""
                name = ((n.get("name") or {}).get("value")) or ""
                if role and role not in ("none", "generic", "InlineTextBox"):
                    label = f' "{name[:80]}"' if name else ""
                    lines.append(f"{'  ' * depth}{role}{label} [{node_id}]")
                    depth += 1
                for c in n.get("childIds", []):
                    walk(c, depth)

            roots = [n for n in nodes if not n.get("parentId")]
            for r in roots:
                walk(r["nodeId"], 0)
            try:
                with open(dest, "w") as f:
                    f.write("\n".join(lines[:1500]))
            except OSError:
                return
            import os

            self._record("ax_snapshot", file=os.path.basename(dest), lines=min(len(lines), 1500))
            return

    # ── session bookkeeping (loop thread) ──────────────────────────────────

    def _prune_session(self, sid: str) -> None:
        for tid, s in list(self._sessions.items()):
            if s == sid:
                self._sessions.pop(tid, None)
        self._last_nav.pop(sid, None)
        self._base_vp.pop(sid, None)

    def _prune_target(self, tid: str) -> None:
        self._page_targets.discard(tid)
        self._iframe_targets.discard(tid)
        sid = self._sessions.pop(tid, None)
        if sid:
            self._last_nav.pop(sid, None)
            self._base_vp.pop(sid, None)

    def _live_sessions(self) -> list[str]:
        """Live evidence sessions, best capture candidate LAST: prefer the most
        recent top-frame navigation, fall back to attach order."""
        live = [sid for sid in self._sessions.values() if sid]
        return sorted(live, key=lambda s: (self._last_nav.get(s, 0.0), 0))

    async def _capture_to(self, dest: str, fast_dir: str | None = None) -> None:
        import base64

        if not self._send:
            return
        if self._fullpage_busy:
            return  # never race captureBeyondViewport's metrics override
        candidates = list(reversed(self._live_sessions()))
        if not candidates:
            if fast_dir is None:
                print(f"[tap] capture skipped (no session) {dest}", file=sys.stderr, flush=True)
            return
        for sid in candidates:
            # Sharp 2x pixels come from the watch Chrome's native DSF=2.
            # (The headed 9222 Chrome runs DSF=1 for click accuracy, so its
            # captures are 1x for now — clip.scale=2 is banned since the
            # Chrome 151 override leak, see chrome.py.)
            params: dict = {"format": "png"}
            if fast_dir is not None:
                # Motion frames trade compression for cadence.
                params = {"format": "jpeg", "quality": 45, "optimizeForSpeed": True}
                cached = self._motion_clip
                if cached and cached[0] == sid and time.time() - cached[2] < 0.5:
                    params.update(cached[1])
                    t_req = time.time()
                    res = await self._send(
                        "Page.captureScreenshot", params, session_id=sid, timeout=6
                    )
                    if res and "data" in res:
                        try:
                            raw = base64.b64decode(res["data"])
                            with open(f"{fast_dir}/motion-{int((t_req + 0.05) * 1000)}.jpg", "wb") as f:
                                f.write(raw)
                            self._motion_n += 1
                        except (OSError, ValueError):
                            pass
                        return
                    if res and (res.get("error") or {}).get("code") == -32001:
                        self._prune_session(sid)
                        continue
                    return
            lm = await self._send("Page.getLayoutMetrics", session_id=sid, timeout=5)
            lm = await self._heal_metrics(sid, lm)
            try:
                vv = lm.get("cssVisualViewport") or lm.get("visualViewport") or {}
                lv = lm.get("cssLayoutViewport") or {}
                w, h = vv.get("clientWidth"), vv.get("clientHeight")
                # While a <video> plays, headless viewport metrics can glitch
                # to 4-8x the real size; the resulting 311 MP captures crashed
                # the tab (qa-dashboard-1, 2026-08). Bound by the layout
                # viewport and an absolute cap — never trust a single source.
                if w and lv.get("clientWidth"):
                    w = min(w, lv["clientWidth"])
                if h and lv.get("clientHeight"):
                    h = min(h, lv["clientHeight"])
                if w and h:
                    w, h = min(w, 2560), min(h, 1600)
                    base = self._base_vp.get(sid)
                    if base is None:
                        self._base_vp[sid] = (w, h)
                    else:
                        w, h = min(w, base[0]), min(h, base[1])
                    # Clip coordinates are DOCUMENT-absolute. Pin the clip to
                    # the current scroll offset or every scrolled capture
                    # renders the offscreen top region as pure white (this
                    # blanked the site-pivot film, 2026-08-19). Scale stays 1:
                    # the 2x pixels come from the window's native DSF=2 —
                    # clip.scale=2 works through a device-metrics override
                    # that Chrome 151 leaks under continuous capture.
                    params["clip"] = {
                        "x": vv.get("pageX", 0),
                        "y": vv.get("pageY", 0),
                        "width": w,
                        "height": h,
                        "scale": 1,
                    }
            except AttributeError:
                pass  # metrics unavailable — plain 1x capture
            if fast_dir is not None:
                self._motion_clip = (
                    sid,
                    {"clip": params["clip"]} if "clip" in params else {},
                    time.time(),
                )
            t_req = time.time()
            res = await self._send(
                "Page.captureScreenshot", params, session_id=sid,
                timeout=6 if fast_dir is not None else 30,
            )
            if res and "error" in res:
                # -32001 = session gone (tab closed); prune and try the next one.
                if res["error"].get("code") == -32001:
                    self._prune_session(sid)
                    continue
                if fast_dir is None:
                    print(f"[tap] capture FAILED {dest}: {str(res)[:200]}", file=sys.stderr, flush=True)
                return
            try:
                data = base64.b64decode(res["data"])
            except (KeyError, TypeError):
                continue  # timeout or malformed — try an older session
            # Stamp by when the pixels COMMITTED (~50 ms after the command;
            # encode and transfer are the rest). One clock for stills and
            # motion frames, or the stitch mis-registers anchors of mixed
            # types: a reply-time stamp lagged ~0.25 s = ~125 px at glide
            # speed, and the film oscillated.
            commit_ms = int((t_req + 0.05) * 1000)
            if fast_dir is not None:
                dest = f"{fast_dir}/motion-{commit_ms}.jpg"
                self._motion_n += 1
            else:
                head, _, tail = dest.rpartition("/")
                if re.fullmatch(r"frame-\d+\.png", tail):
                    dest = f"{head}/frame-{commit_ms}.png"
            with open(dest, "wb") as f:
                f.write(data)
            return
        if fast_dir is None:
            print(f"[tap] capture FAILED {dest}: no live session", file=sys.stderr, flush=True)

    async def _heal_metrics(self, sid: str, lm: dict) -> dict:
        """Chrome 151 headless sometimes leaks the device-metrics override
        that clip.scale=2 captures use internally: the layout viewport doubles
        (innerWidth 2880 in a 1440 window), the page reflows, and every film
        and driver screenshot shows content pushed right into a half-window
        crop (qa-dashboard-4 inflated at +1.9 s, before any driver action).
        Detect drift from the session's baseline and clear the override."""
        try:
            vv = lm.get("cssVisualViewport") or {}
            base = self._base_vp.get(sid)
            w = vv.get("clientWidth")
            if not base or not w or w <= base[0] * 1.2:
                return lm
        except AttributeError:
            return lm
        await self._send("Emulation.clearDeviceMetricsOverride", session_id=sid, timeout=5)
        healed = await self._send("Page.getLayoutMetrics", session_id=sid, timeout=5)
        try:
            nw = (healed.get("cssVisualViewport") or {}).get("clientWidth")
            print(f"[tap] healed leaked metrics override ({w} -> {nw} css)", file=sys.stderr, flush=True)
            return healed
        except AttributeError:
            return lm

    async def _save_body(self, request_id: str, meta: dict) -> None:
        """Fetch one response body and write it out-of-line, capped."""
        import base64
        import hashlib

        if not self._send or self._body_dir is None:
            return
        res = await self._send(
            "Network.getResponseBody", {"requestId": request_id},
            session_id=meta["sid"], timeout=10,
        )
        try:
            body = res["body"]
            if res.get("base64Encoded"):
                body = base64.b64decode(body).decode("utf-8", "replace")
        except (KeyError, TypeError):
            return  # body evicted or session gone — not worth a retry
        truncated = len(body) > 32_768
        body = body[:32_768]
        name = f"{hashlib.sha1((request_id + meta['url']).encode()).hexdigest()[:12]}.json"
        try:
            (self._body_dir / name).write_text(body)
        except OSError:
            return
        self._bodies_saved += 1
        self._record(
            "response_body", url=meta["url"], status=meta["status"],
            file=f"bodies/{name}", truncated=truncated,
        )

    async def _capture_fullpage(self, dest: str) -> None:
        import base64

        if not self._send:
            return
        for sid in reversed(self._live_sessions()):
            lm = await self._send("Page.getLayoutMetrics", session_id=sid, timeout=5)
            lm = await self._heal_metrics(sid, lm)
            try:
                cs = lm.get("cssContentSize") or lm.get("contentSize") or {}
                w = min(cs.get("width", 0), 2560)  # same metrics-glitch guard
                h = min(cs.get("height", 0), 9000)  # texture-size safety
                base = self._base_vp.get(sid)
                if base:
                    w = min(w, base[0])  # content wider than the window is a lie
                if not w or not h:
                    return
            except AttributeError:
                return
            self._fullpage_busy = True
            try:
                res = await self._send(
                    "Page.captureScreenshot",
                    {
                        "format": "png",
                        "clip": {"x": 0, "y": 0, "width": w, "height": h, "scale": 1},
                        "captureBeyondViewport": True,
                    },
                    session_id=sid,
                    timeout=45,
                )
                # captureBeyondViewport works through a device-metrics
                # override; make sure none of it outlives the capture.
                await self._send(
                    "Emulation.clearDeviceMetricsOverride", session_id=sid, timeout=5
                )
            finally:
                self._fullpage_busy = False
            if res and "error" in res:
                if res["error"].get("code") == -32001:
                    self._prune_session(sid)
                    continue
                return
            try:
                data = base64.b64decode(res["data"])
            except (KeyError, TypeError):
                continue
            with open(dest, "wb") as f:
                f.write(data)
            self._record(
                "fullpage",
                file=dest.rsplit("/", 1)[-1],
                h_css=round(h),
                w_css=round(w),
            )
            return

    # ── tap internals (asyncio thread) ─────────────────────────────────────

    def _record(self, kind: str, **data) -> None:
        evt = {"at": time.time(), "kind": kind, "payload": data}
        self.ring.append({"at": evt["at"], "kind": kind, **data})
        if kind in EVIDENCE_KINDS or kind == "navigated":
            try:
                self.emit(evt)
            except Exception:
                pass

    def _run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        self._loop = asyncio.get_running_loop()
        version = json.loads(urllib.request.urlopen(f"{self.cdp_http}/json/version").read())
        ids = itertools.count(1)
        pending: dict[int, asyncio.Future] = {}

        async with websockets.connect(
            version["webSocketDebuggerUrl"], max_size=100 * 1024 * 1024
        ) as ws:

            async def send(method: str, params: dict | None = None, session_id: str | None = None, timeout: float = 10):
                mid = next(ids)
                msg: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
                if session_id:
                    msg["sessionId"] = session_id
                fut: asyncio.Future = self._loop.create_future()
                pending[mid] = fut
                await ws.send(json.dumps(msg))
                try:
                    return await asyncio.wait_for(fut, timeout)
                except asyncio.TimeoutError:
                    pending.pop(mid, None)
                    return None

            self._send = send

            async def arm(sid: str) -> None:
                """Evidence domains + scroll-heal on a page session. Policy
                does NOT live here (see browser-level Fetch below), so late
                arming can only cost evidence, never safety."""
                for d in ("Runtime.enable", "Network.enable", "Log.enable", "Page.enable", "Accessibility.enable"):
                    await send(d, session_id=sid)
                # H SDK (≤1.0.7) rejects fractional scroll offsets in its
                # observation validation. Snap every scroll to whole pixels so
                # the driver never sees one. Injected into current + future docs.
                heal = (
                    "(() => { if (window.__qaScrollHeal) return; window.__qaScrollHeal = 1;"
                    " let t = null; addEventListener('scroll', () => {"
                    " if (t) return; t = setTimeout(() => { t = null;"
                    " const x = window.scrollX, y = window.scrollY;"
                    " if (x % 1 || y % 1) window.scrollTo(Math.round(x), Math.round(y));"
                    " }, 60); }, { passive: true, capture: true }); })()"
                )
                await send(
                    "Page.addScriptToEvaluateOnNewDocument", {"source": heal}, session_id=sid
                )
                await send("Runtime.evaluate", {"expression": heal}, session_id=sid)
                if self.record_input:
                    await send("Runtime.addBinding", {"name": "__qaInput"}, session_id=sid)
                    await send(
                        "Page.addScriptToEvaluateOnNewDocument",
                        {"source": _INPUT_JS}, session_id=sid,
                    )
                    await send("Runtime.evaluate", {"expression": _INPUT_JS}, session_id=sid)

            async def attach(target_id: str) -> None:
                """Manual attach — only for targets that already existed when
                the tap connected (new ones arrive via auto-attach)."""
                if target_id in self._sessions:
                    return
                self._sessions[target_id] = ""  # reserve
                res = await send("Target.attachToTarget", {"targetId": target_id, "flatten": True})
                if not res or "sessionId" not in res:
                    self._sessions.pop(target_id, None)
                    return
                sid = res["sessionId"]
                self._sessions[target_id] = sid
                await arm(sid)

            async def on_auto_attached(p: dict) -> None:
                sid = p["sessionId"]
                info = p.get("targetInfo", {})
                tid = info.get("targetId", "")
                if info.get("type") != "page":
                    await send("Target.detachFromTarget", {"sessionId": sid})
                    return
                self._page_targets.add(tid)
                if tid in self._sessions:
                    return  # manual attach already owns it
                self._sessions[tid] = sid
                await arm(sid)

            def allowed_nav(url: str) -> bool:
                if any(url.startswith(p) for p in ALWAYS_ALLOWED):
                    return True
                if _origin(url) in self.allowed:
                    return True
                # A canonical redirect (apex to www, http to https)
                # stays within the owner the allowlist named. Blocking
                # it killed the take on most production domains.
                return any(same_family(url, a) for a in self.allowed)

            async def on_paused(p: dict) -> None:
                """Browser-session document interception — the policy layer.
                The request stays paused while we classify its frame, so
                discovery lag cannot become an allowlist hole."""
                req = p.get("request", {})
                req_id = p["requestId"]
                url = req.get("url", "")
                frame_id = p.get("frameId", "")
                if allowed_nav(url):
                    await send("Fetch.continueRequest", {"requestId": req_id})
                    return
                # The policy blocks OFF-ORIGIN TOP-FRAME navigations only —
                # subframe embeds (changelog widgets, chat, analytics iframes)
                # are always allowed, or a normal app breaks. Sec-Fetch-Dest is
                # the decisive signal: 'document' = top-frame nav, anything else
                # (iframe/frame/embed/object) = a subframe. Blocking legitimate
                # embeds (headway-widget.net on doorbell.io) was the regression.
                hdrs = {k.lower(): v for k, v in (req.get("headers") or {}).items()}
                dest = hdrs.get("sec-fetch-dest", "")
                if dest and dest != "document":
                    await send("Fetch.continueRequest", {"requestId": req_id})
                    return
                # No/‘document’ dest: could be top-frame. Give discovery a moment
                # to classify a brand-new tab (pausing buys the time).
                is_top = frame_id in self._page_targets
                is_oopif = frame_id in self._iframe_targets
                for _ in range(12):
                    if is_top or is_oopif:
                        break
                    await asyncio.sleep(0.1)
                    is_top = frame_id in self._page_targets
                    is_oopif = frame_id in self._iframe_targets
                if is_oopif:  # cross-origin OOPIF inside an allowed page
                    await send("Fetch.continueRequest", {"requestId": req_id})
                    return
                # Block only when POSITIVELY top-frame: a known page target's
                # frame, or an explicit Sec-Fetch-Dest=document. An unknown frame
                # with no dest signal after the grace window is far more likely a
                # stray subframe than a missed top-frame nav — fail OPEN there so
                # embeds never break; real agent navigations are always in a
                # known page target and caught above.
                if not (is_top or dest == "document"):
                    await send("Fetch.continueRequest", {"requestId": req_id})
                    return
                self._record("policy_block", url=url[:300])
                print(f"[tap] BLOCK doc {url[:120]}", file=sys.stderr, flush=True)
                await send(
                    "Fetch.failRequest",
                    {"requestId": req_id, "errorReason": "BlockedByClient"},
                )

            async def handle(m: dict) -> None:
                method = m.get("method", "")
                sid = m.get("sessionId", "")
                p = m.get("params", {})
                if method == "Target.attachedToTarget":
                    asyncio.create_task(on_auto_attached(p))
                elif method == "Target.detachedFromTarget":
                    self._prune_session(p.get("sessionId", ""))
                elif method in ("Target.targetCreated", "Target.targetInfoChanged"):
                    info = p.get("targetInfo", {})
                    if info.get("type") == "page":
                        self._page_targets.add(info.get("targetId", ""))
                    elif info.get("type") == "iframe":
                        self._iframe_targets.add(info.get("targetId", ""))
                elif method in ("Target.targetDestroyed", "Target.targetCrashed"):
                    self._prune_target(p.get("targetId", ""))
                elif method == "Fetch.requestPaused" and not sid:
                    asyncio.create_task(on_paused(p))
                elif method == "Runtime.bindingCalled":
                    if p.get("name") == "__qaInput":
                        try:
                            batch = json.loads(p.get("payload", "[]"))
                        except (ValueError, TypeError):
                            batch = []
                        for ev in batch:
                            if not isinstance(ev, dict):
                                continue
                            t = ev.pop("t", None)
                            self.ring.append({
                                "at": float(t) if t else time.time(),
                                "kind": "input",
                                **ev,
                            })
                elif method == "Runtime.consoleAPICalled":
                    if p.get("type") in ("error", "assert"):
                        text = " ".join(
                            str(a.get("value", a.get("description", "")))[:300]
                            for a in p.get("args", [])
                        )
                        self._record("console", level=p.get("type"), text=text[:600])
                elif method == "Runtime.exceptionThrown":
                    d = p.get("exceptionDetails", {})
                    self._record(
                        "pageerror",
                        text=str(d.get("exception", {}).get("description") or d.get("text", ""))[:600],
                    )
                elif method == "Log.entryAdded":
                    e = p.get("entry", {})
                    if e.get("level") == "error":
                        self._record(
                            "browser_log", source=e.get("source"), text=str(e.get("text", ""))[:400]
                        )
                elif method == "Network.requestWillBeSent":
                    if len(self._req_urls) > 2048:
                        self._req_urls.pop(next(iter(self._req_urls)))
                    self._req_urls[p.get("requestId", "")] = p.get("request", {}).get("url", "")
                elif method == "Network.responseReceived":
                    r = p.get("response", {})
                    status = r.get("status", 0)
                    mime = r.get("mimeType", "")
                    kind = "http_error" if status >= 400 else "response"
                    self._record(kind, status=status, url=r.get("url", "")[:300],
                                 ct=mime[:60])
                    # Mark bodies worth keeping: same-origin JSON, or any
                    # same-origin error response (the payload behind the bug).
                    if (self._body_dir is not None
                            and self._bodies_saved < 200
                            and _origin(r.get("url", "")) in self.allowed
                            and ("json" in mime or status >= 400)):
                        self._body_wanted[p.get("requestId", "")] = {
                            "sid": sid, "url": r.get("url", "")[:300],
                            "status": status,
                        }
                        if len(self._body_wanted) > 64:
                            self._body_wanted.pop(next(iter(self._body_wanted)))
                elif method == "Network.loadingFinished":
                    meta = self._body_wanted.pop(p.get("requestId", ""), None)
                    if meta is not None and self._loop is not None:
                        # Never await from the reader loop — spawn.
                        self._loop.create_task(
                            self._save_body(p.get("requestId", ""), meta)
                        )
                elif method == "Network.loadingFailed":
                    if not p.get("canceled"):
                        self._record(
                            "requestfailed",
                            error=p.get("errorText", "")[:200],
                            url=self._req_urls.pop(p.get("requestId", ""), "")[:300],
                            blocked_reason=p.get("blockedReason", "")[:100],
                        )
                elif method == "Page.javascriptDialogOpening":
                    # An open dialog freezes Page.captureScreenshot, so
                    # the film went black with no evidence saying why.
                    # Record it, and unattended sessions dismiss it:
                    # accept for alert (its only button) and
                    # beforeunload (lets the navigation finish), cancel
                    # for confirm/prompt (the safe answer).
                    dtype = p.get("type", "")
                    self._record(
                        "dialog", dialog_type=dtype,
                        message=str(p.get("message", ""))[:300],
                    )
                    if self.auto_dialogs:
                        asyncio.get_running_loop().create_task(send(
                            "Page.handleJavaScriptDialog",
                            {"accept": dtype in ("alert", "beforeunload")},
                            session_id=sid,
                        ))
                elif method == "Page.frameNavigated":
                    f = p.get("frame", {})
                    if not f.get("parentId"):
                        self._last_nav[sid] = time.time()
                        self._record("navigated", url=f.get("url", "")[:300])

            async def reader() -> None:
                async for raw in ws:
                    m = json.loads(raw)
                    if "id" in m and m["id"] in pending:
                        pending.pop(m["id"]).set_result(m.get("result", m))
                    else:
                        await handle(m)

            rtask = asyncio.create_task(reader())
            # POLICY FIRST: browser-wide document interception is armed before
            # any target work, so even a tab created this instant is covered.
            await send(
                "Fetch.enable",
                {"patterns": [{"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}]},
            )
            await send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True})
            await send("Target.setDiscoverTargets", {"discover": True})
            existing = await send("Target.getTargets") or {}
            for info in existing.get("targetInfos", []):
                if info.get("type") == "page":
                    self._page_targets.add(info["targetId"])
                    asyncio.create_task(attach(info["targetId"]))
                elif info.get("type") == "iframe":
                    self._iframe_targets.add(info["targetId"])
            print(
                f"[tap] armed — allowlist {sorted(self.allowed)}, "
                f"{len(self._page_targets)} existing page(s)",
                file=sys.stderr, flush=True,
            )
            self._ready.set()

            while not self._stop.is_set():
                await asyncio.sleep(0.25)
            rtask.cancel()

    async def _resolve_anchor(self, x: int, y: int) -> dict | None:
        if not self._send:
            return None
        expr = (
            "(() => { const el = document.elementFromPoint(%d, %d); if (!el) return null;"
            " const r = el.getBoundingClientRect();"
            " let sel = el.tagName.toLowerCase();"
            " if (el.id) sel += '#' + el.id;"
            " else if (el.classList.length) sel += '.' + [...el.classList].slice(0,2).join('.');"
            " return JSON.stringify({selector: sel, x: Math.round(r.x), y: Math.round(r.y),"
            " w: Math.round(r.width), h: Math.round(r.height)}); })()" % (x, y)
        )
        for sid in reversed(self._live_sessions()):
            res = await self._send(
                "Runtime.evaluate", {"expression": expr, "returnByValue": True}, session_id=sid
            )
            if res and "error" in res:
                if res["error"].get("code") == -32001:
                    self._prune_session(sid)
                    continue
                return None
            try:
                val = res["result"]["value"]
                return json.loads(val) if val else None
            except (KeyError, TypeError, json.JSONDecodeError):
                return None
        return None

    async def _eval_all(self, expression: str) -> None:
        if not self._send:
            return
        for sid in list(self._sessions.values()):
            if sid:
                await self._send("Runtime.evaluate", {"expression": expression}, session_id=sid)
