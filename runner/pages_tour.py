"""Multi-page tour: the driver for url-mode films with a pages list.

Walks each page in order inside the watch Chrome: load, mark, read the
top, one gentle scroll down and back, dwell. No clicks and no form
input, so nothing is mutated on any origin. Signed-in pages work when
the profile holds a session (Connections); the tap's allowlist must
carry every origin in the list.

  .venv/bin/python -m runner.pages_tour <url> [<url> ...]
"""

from __future__ import annotations

import sys
import time


def _label(url: str) -> str:
    host = url.split("//", 1)[-1].split("/", 1)[0]
    path = url.split(host, 1)[-1].strip("/")
    seg = path.split("/")[0][:24] if path else ""
    return f"{host}/{seg}" if seg else host


def tour_pages(pages: list[str], port: int = 9223) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{port}")
        context = browser.contexts[0]
        host0 = pages[0].split("//", 1)[-1].split("/", 1)[0]
        page = next((pg for pg in context.pages if host0 in pg.url), None)
        if page is None:
            page = context.new_page()
            page.goto(pages[0], wait_until="load")

        def mark(label: str) -> None:
            page.evaluate("l => window.__qaMark && window.__qaMark(l)", label)

        for i, url in enumerate(pages):
            if i:
                # In-page navigation, never goto on the recorder's tab
                # (CLAUDE.md, motion forensics 2026-08-26: a second
                # client's Page.navigate kills wheel scrolling there).
                try:
                    page.evaluate("u => { location.href = u }", url)
                except Exception:
                    pass
                page.wait_for_load_state("load")
            page.wait_for_timeout(2200)
            mark(_label(url))
            page.mouse.move(700, 360, steps=16)
            time.sleep(1.8)
            viewport = page.evaluate("window.innerHeight")
            total = page.evaluate(
                "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
            )
            if total > viewport * 1.2:
                for _ in range(3):
                    page.mouse.wheel(0, viewport * 0.5)
                    page.wait_for_timeout(900)
                page.wait_for_timeout(800)
                page.evaluate("window.scrollTo({top: 0, behavior: 'smooth'})")
                page.wait_for_timeout(1200)
            time.sleep(1.6)
        time.sleep(2.5)
        browser.close()


if __name__ == "__main__":
    tour_pages(sys.argv[1:])
