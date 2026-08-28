"""qa shot — one trustworthy screenshot, with receipts.

Captures through the same DSF=2 headless Chrome the recorder films, so
every shot is native 2x with no scale overrides (see chrome.py for why
that matters). Unlike every screenshot tool we know of, a shot also
reports what broke while the page loaded: console errors, uncaught
exceptions, failed requests, HTTP errors. The pixels say what the page
looks like; the receipts say whether to trust it.

  qa shot example.com
  qa shot app.dev --full --dark
  qa shot app.dev --selector "#hero" --padding 24
  qa shot app.dev --out hero.png --json

Exit code 0 with a clean load; still 0 with evidence (the shot is the
product), but the JSON/stderr summary lists what fired.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

MAX_FULL_H_CSS = 9000  # texture-size safety, same bound as the tap
SETTLE_JS = """
() => new Promise(done => {
  // Lazy below-fold images never decode until scrolled to; cap the wait
  // so one loading="lazy" tag cannot hang the shot.
  const imgs = [...document.images].filter(i => !i.complete)
    .map(i => i.decode().catch(() => null));
  const settled = Promise.all([document.fonts ? document.fonts.ready : null, ...imgs]);
  const cap = new Promise(r => setTimeout(r, 2500));
  Promise.race([settled, cap])
    .then(() => requestAnimationFrame(() => requestAnimationFrame(done)));
})
"""


def _default_name(url: str) -> str:
    host = re.sub(r"[^a-z0-9.-]", "", urllib.parse.urlsplit(url).netloc.lower()) or "page"
    return f"{host}-{time.strftime('%Y%m%d-%H%M%S')}@2x.png"


def shot(
    url: str,
    out: str | None = None,
    full: bool = False,
    selector: str | None = None,
    padding: int = 0,
    dark: bool = False,
    width: int | None = None,
    wait_ms: int = 0,
    as_json: bool = False,
) -> dict:
    from playwright.sync_api import sync_playwright

    from runner.chrome import ensure_watch_chrome

    t0 = time.time()
    if not url.startswith("http"):
        url = f"https://{url}"
    dest = Path(out) if out else Path(_default_name(url))
    fmt = dest.suffix.lstrip(".").lower() or "png"
    if fmt == "jpg":
        fmt = "jpeg"

    ensure_watch_chrome(9223)
    evidence: list[dict] = []

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://localhost:9223")
        ctx = browser.contexts[0]
        page = ctx.new_page()
        page.on("console", lambda m: evidence.append(
            {"kind": "console", "level": m.type, "text": m.text[:300]})
            if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda e: evidence.append(
            {"kind": "pageerror", "text": str(e)[:300]}))
        # Media elements cancel range requests as a matter of course; an
        # aborted request is not a broken page.
        page.on("requestfailed", lambda r: evidence.append(
            {"kind": "requestfailed", "url": r.url[:200],
             "error": (r.failure or "")[:120]})
            if r.failure and "ERR_ABORTED" not in r.failure else None)
        page.on("response", lambda r: evidence.append(
            {"kind": "http_error", "status": r.status, "url": r.url[:200]})
            if r.status >= 400 else None)

        cdp = ctx.new_cdp_session(page)
        try:
            if dark:
                cdp.send("Emulation.setEmulatedMedia", {
                    "features": [{"name": "prefers-color-scheme", "value": "dark"}]})
            if width:
                # Per-tab emulation is allowed here: this tab is never
                # filmed and dies right after the capture.
                cdp.send("Emulation.setDeviceMetricsOverride", {
                    "width": width, "height": 900, "deviceScaleFactor": 2,
                    "mobile": width < 800})

            page.goto(url, wait_until="load", timeout=30000)
            page.evaluate(SETTLE_JS)
            if wait_ms:
                page.wait_for_timeout(wait_ms)

            params: dict = {"format": fmt}
            if fmt == "jpeg":
                params["quality"] = 90

            if full:
                # Walk the page once so lazy content loads, then capture
                # beyond the viewport in one frame.
                page.evaluate("""async () => {
                    const step = innerHeight * 0.8;
                    for (let y = 0; y < document.body.scrollHeight; y += step) {
                        scrollTo(0, y); await new Promise(r => setTimeout(r, 90));
                    }
                    scrollTo(0, 0);
                }""")
                page.evaluate(SETTLE_JS)
                lm = cdp.send("Page.getLayoutMetrics")
                cs = lm.get("cssContentSize", {})
                params["clip"] = {"x": 0, "y": 0,
                                  "width": cs.get("width", 1440),
                                  "height": min(cs.get("height", 900), MAX_FULL_H_CSS),
                                  "scale": 1}
                params["captureBeyondViewport"] = True
            elif selector:
                loc = page.locator(selector).first
                loc.scroll_into_view_if_needed(timeout=5000)
                page.wait_for_timeout(150)
                box = loc.bounding_box()
                if not box:
                    raise SystemExit(f"qa shot: selector {selector!r} has no box")
                sx, sy = page.evaluate("[scrollX, scrollY]")
                params["clip"] = {
                    "x": max(box["x"] + sx - padding, 0),
                    "y": max(box["y"] + sy - padding, 0),
                    "width": box["width"] + 2 * padding,
                    "height": box["height"] + 2 * padding,
                    "scale": 1}
                params["captureBeyondViewport"] = True

            res = cdp.send("Page.captureScreenshot", params)
            data = base64.b64decode(res["data"])
            dest.write_bytes(data)

            import struct
            w = h = 0
            if fmt == "png" and len(data) > 24:
                w, h = struct.unpack(">II", data[16:24])
        finally:
            page.close()
        browser.close()

    problems = [e for e in evidence if e]
    result = {
        "file": str(dest),
        "url": url,
        "width": w,
        "height": h,
        "scale": 2,
        "bytes": len(data),
        "ms": round((time.time() - t0) * 1000),
        "evidence": problems,
    }
    if problems:
        (dest.with_suffix(dest.suffix + ".evidence.json")).write_text(
            json.dumps(problems, indent=1))
    if as_json:
        print(json.dumps(result))
    else:
        print(f"{dest}  {w}x{h}@2x  {len(data) // 1024} KB  {result['ms']} ms")
        for e in problems[:6]:
            line = e.get("text") or f"{e.get('status', '')} {e.get('url', '')}" or e.get("error", "")
            print(f"  ! {e['kind']}: {line[:110]}", file=sys.stderr)
        if len(problems) > 6:
            print(f"  ! and {len(problems) - 6} more (see {dest.name}.evidence.json)",
                  file=sys.stderr)
    return result


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa shot", description=__doc__)
    ap.add_argument("url")
    ap.add_argument("--out", help="output file (.png/.jpg/.webp); default <host>-<ts>@2x.png")
    ap.add_argument("--full", action="store_true", help="full page, lazy content loaded first")
    ap.add_argument("--selector", help="capture one element (first match, scrolled into view)")
    ap.add_argument("--padding", type=int, default=0, help="px of context around --selector")
    ap.add_argument("--dark", action="store_true", help="emulate prefers-color-scheme: dark")
    ap.add_argument("--width", type=int, help="viewport width override (this tab only)")
    ap.add_argument("--wait", type=int, default=0, help="extra ms after the page settles")
    ap.add_argument("--json", action="store_true", help="print a JSON result line")
    a = ap.parse_args()
    shot(a.url, out=a.out, full=a.full, selector=a.selector, padding=a.padding,
         dark=a.dark, width=a.width, wait_ms=a.wait, as_json=a.json)


if __name__ == "__main__":
    main()
