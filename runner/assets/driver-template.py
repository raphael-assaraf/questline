"""Driver template for a questline recording.

Printed by `qa driver`. Edit the two marked lines, then run it with
`qa python drive.py` while `qa watch` is recording.

The recorder owns the film; this script only drives the page. Move the
mouse in steps so the cursor track reads as motion, pause after each
click so the result is on screen, and name chapters as you go.
"""

import time

from playwright.sync_api import sync_playwright

URL = "http://localhost:3000"        # EDIT: the page under test


def run() -> None:
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://localhost:9223")
        context = browser.contexts[0]
        # The recorder's tab is the one already on the target; a blank
        # first tab is common, so match on the URL.
        host = URL.split("//", 1)[-1].split("/", 1)[0]
        page = next((pg for pg in context.pages if host in pg.url), None)
        if page is None:
            page = context.new_page()
            page.goto(URL, wait_until="load")
        time.sleep(1.5)

        def mark(label: str) -> None:
            """Name a chapter; it becomes a card in the film. Call it
            BEFORE the click or navigation that changes the screen — the
            card introduces the section."""
            page.evaluate("l => window.__qaMark && window.__qaMark(l)", label)

        def nav(url: str, settle: float = 2.0) -> None:
            """Go to another page. In-page navigation, never page.goto:
            a second client's goto kills wheel scrolling on this tab."""
            try:
                page.evaluate("u => { location.href = u }", url)
            except Exception:
                pass
            page.wait_for_load_state("load")
            time.sleep(settle)

        def zoom(selector: str, label: str) -> None:
            """Direct the presentation camera at an element for ~2.6 s."""
            loc = page.locator(selector).first
            loc.evaluate(
                "(el, l) => { const r = el.getBoundingClientRect();"
                " window.__qaZoom && window.__qaZoom(l, r.x, r.y, r.width, r.height); }",
                label,
            )

        def click(selector: str, settle: float = 2.0) -> None:
            loc = page.locator(selector).first
            loc.wait_for(state="visible", timeout=8000)
            box = loc.bounding_box()
            cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            page.mouse.move(cx, cy, steps=24)
            time.sleep(0.3)
            page.mouse.click(cx, cy)
            time.sleep(settle)

        def scroll_to(y: float) -> None:
            for _ in range(120):
                cur = page.evaluate("window.scrollY")
                delta = y - cur
                if abs(delta) < 50:
                    return
                page.mouse.wheel(0, max(min(delta, 90), -90))
                page.wait_for_timeout(60)

        # EDIT: the flow that shows the change.
        mark("The change")
        click("#your-button")

        time.sleep(4)  # the last screen stays readable
        browser.close()


if __name__ == "__main__":
    run()
