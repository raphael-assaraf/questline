"""Ensure the dedicated agent Chrome is up on :9222.

The agent only ever drives this profile (~/chrome-for-agents); the user's
everyday browser cannot expose a debug port, which is the isolation guarantee.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.parse
import urllib.request

def _find_chrome() -> str:
    """The browser binary. QA_CHROME overrides; the candidates cover
    macOS and the Linux containers the cloud runner uses. The launch
    flags and the capture constraints in CLAUDE.md apply unchanged."""
    import shutil as _shutil

    env = os.environ.get("QA_CHROME")
    if env:
        return env
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return _shutil.which("google-chrome") or _shutil.which("chromium") or candidates[0]


CHROME = _find_chrome()
PROFILE = os.path.expanduser("~/chrome-for-agents")
WATCH_PROFILE = os.path.expanduser("~/chrome-for-agents-watch")
CDP_HTTP = "http://localhost:9222"


def is_up(port: int = 9222) -> bool:
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/json/version", timeout=2) as r:
            json.loads(r.read())
        return True
    except Exception:
        return False


def reset_tabs(keep_url: str = "about:blank", port: int = 9222) -> bool:
    """Fresh single-tab state: open one tab, close the rest.

    Returns whether the single-tab state was verified. A field test
    (2026-08-24, the GOONS takes) killed the old degrade-quietly stance:
    a wedged Chrome made this fail silently, the tap armed against a
    stale tab, and every capture died with no visible cause. A dirty
    state is a broken take, so the caller must know.
    """
    base = f"http://localhost:{port}"
    try:
        req = urllib.request.Request(
            f"{base}/json/new?{urllib.parse.quote(keep_url, safe='')}", method="PUT"
        )
        fresh = json.loads(urllib.request.urlopen(req, timeout=5).read())
        pages = json.loads(urllib.request.urlopen(f"{base}/json/list", timeout=5).read())
        for t in pages:
            if t.get("type") == "page" and t.get("id") != fresh.get("id"):
                urllib.request.urlopen(f"{base}/json/close/{t['id']}", timeout=5).read()
        # /json/close is asynchronous: a dying tab can linger in the list
        # for a beat. Poll until the closes land before calling it dirty.
        deadline = time.time() + 4.0
        while time.time() < deadline:
            after = json.loads(
                urllib.request.urlopen(f"{base}/json/list", timeout=5).read()
            )
            if sum(1 for t in after if t.get("type") == "page") == 1:
                return True
            time.sleep(0.3)
        return False
    except Exception:
        return False


def ensure_chrome() -> None:
    """The H-driver Chrome: headed, DSF=1, port 9222 (see CLAUDE.md #8)."""
    if is_up(9222):
        return
    subprocess.Popen(
        [
            CHROME,
            "--remote-debugging-port=9222",
            f"--user-data-dir={PROFILE}",
            "--no-first-run",
            "--no-default-browser-check",
            # DSF=1 keeps the driver's screenshot-space coordinates aligned
            # with CSS pixels — on retina (DSF=2) every click lands at 2x the
            # intended position and silently misses its target.
            "--force-device-scale-factor=1",
            "--window-size=1220,1000",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait(9222)


def ensure_watch_chrome(port: int = 9223) -> None:
    """The watch-mode Chrome: headless, invisible, own profile and port.

    Watch drivers click by element, not by screenshot coordinates, so the
    DSF=1 constraint does not apply; headless renders clean at any scale
    and no window ever appears on the desktop. BYO logged-in sessions still
    use the headed 9222 Chrome via --headed/--attach.
    """
    if is_up(port):
        return
    extra = os.environ.get("QA_CHROME_FLAGS", "").split()
    # The fleet points this at a mounted volume so signed-in sessions
    # from Connections persist across containers. Read at call time:
    # the env is set after this module may already be imported.
    profile = os.environ.get("QA_WATCH_PROFILE") or WATCH_PROFILE
    subprocess.Popen(
        [
            CHROME,
            *extra,
            "--headless=new",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1440,930",
            # Software rendering only. With GPU compositing, a playing
            # <video> corrupts every capture on the tab: clip.scale=2
            # frames tile 2x2 or 4x4 at 1x, Page.getLayoutMetrics reports
            # 4-8x viewport sizes, and 311 MP captures crashed the tab
            # (qa-dashboard-1/-2, 2026-08). Headless has no screen; there
            # is nothing for the GPU to win here.
            "--disable-gpu",
            # Native 2x framebuffer. clip.scale=2 captures work through a
            # device-metrics override that Chrome 151 leaks under the tap's
            # 0.7 s cadence: the layout viewport doubles (innerWidth 2880 in
            # a 1440 window), the page reflows, and films plus driver
            # screenshots show content pushed right into a half-window crop.
            # With DSF=2 the tap captures at scale 1 and gets the same sharp
            # 2x pixels with no override machinery at all.
            "--force-device-scale-factor=2",
            # Under --disable-gpu, headless produces frames on demand, and
            # Chrome's animated wheel scrolling starves: a driver's glide
            # crawled 0.5 px while the page believed it was still animating
            # (take3, 2026-08-26 — this is what emptied every scroll after
            # the GPU flag landed). Instant scroll application makes each
            # wheel delta land as sent; the driver's own delta schedule is
            # the easing, and the motion track films it.
            "--disable-smooth-scrolling",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait(port)


def _wait(port: int) -> None:
    deadline = time.time() + 20
    while time.time() < deadline:
        if is_up(port):
            return
        time.sleep(0.5)
    raise RuntimeError(f"could not start Chrome on :{port}")
