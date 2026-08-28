"""Generic preview tour: the driver for cloud URL mode.

Films a page nobody wrote a driver for: load, read the top, glide down
the full page in paced stops, return, then work a few controls so the
film shows the thing behaving rather than just sitting there. Our own
rule is that a film with no interaction proves nothing, so the tour
clicks.

What it will never touch, because a cloud film must not change
anyone's data: forms and anything that submits one, and any control
whose own words say it deletes, buys, pays, sends, or signs you out.
The candidate list is built in the page and filtered before a single
click happens. A click that opens a new tab or popup is contained:
the tab is closed at once and the log names it, because the capture
follows the newest tab within a frame tick and a lingering popup
hijacks the rest of the film.

Clicks go through the mouse at real coordinates rather than through
the DOM, so the cursor track, the click rings, and the input record
all show what a person would have seen.

  .venv/bin/python -m runner.preview_tour <url> [cdp_port]
"""

from __future__ import annotations

import re
import sys
import time


def tour(
    url: str,
    port: int = 9223,
    max_stops: int = 6,
    brief: str = "",
    shots: list[str] | None = None,
) -> None:
    """Film a page. With shots, film the things the caller named.

    A recap is only useful if it covers what changed. An agent that
    touched five things asks for five shots and the film plays a beat
    for each. An agent that changed one button asks for one, and the
    film goes there, puts the cursor on it, and stops. Without shots
    the tour falls back to reading the page and working a few controls,
    which is all it can do when nobody said what to look at."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{port}")
        context = browser.contexts[0]
        host = url.split("//", 1)[-1].split("/", 1)[0]
        page = next((pg for pg in context.pages if host in pg.url), None)
        if page is None:
            page = context.new_page()
            # The first request can catch a channel relay mid-attach or
            # a dev server mid-compile. The health check retries its
            # navigation for the same reason; the driver deserves the
            # same patience before the film is declared impossible.
            last_err = None
            for _ in range(3):
                try:
                    page.goto(url, wait_until="load")
                    last_err = None
                    break
                except Exception as e:
                    last_err = e
                    page.wait_for_timeout(1500)
            if last_err is not None:
                raise last_err
        page.wait_for_timeout(1800)

        def mark(label: str) -> None:
            page.evaluate("l => window.__qaMark && window.__qaMark(l)", label)

        def wheel_to(target: float) -> None:
            # A glide, not steps: deltas follow a raised cosine so the
            # page accelerates and settles the way a hand scrolls.
            # Bails when the window is not what scrolls (an app shell
            # with an overflow panel keeps window.scrollY at 0, and the
            # old loop burned 21 to 27 s a call doing nothing).
            for _ in range(4):
                cur = page.evaluate("window.scrollY")
                delta = target - cur
                if abs(delta) < 50:
                    return
                # 400 to 800 px/s reads as a person (see
                # docs/research/human-feel-and-computer-use-2026-08.md).
                _glide_wheel(page, delta,
                             over_ms=int(min(2400, max(500, abs(delta) * 1.5))))
                page.wait_for_timeout(160)
                if abs(page.evaluate("window.scrollY") - cur) < 1:
                    return  # the window does not scroll here

        # The chapter card names where the film is, so it reads as a
        # label on a share page. "The page" named nothing.
        host = url.split("//", 1)[-1].split("/", 1)[0]
        mark(host)
        _human_move(page, 700, 360)
        time.sleep(2.2)

        if shots:
            _clear_wall(page, mark)
            for shot in shots[:MAX_SHOTS]:
                _play_shot(page, shot, wheel_to, mark, url)
            time.sleep(2.5)
            browser.close()
            return

        _clear_wall(page, mark)

        total = page.evaluate(
            "Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)"
        )
        viewport = page.evaluate("window.innerHeight")
        travel = max(total - viewport, 0)
        if travel > 100:
            stops = min(max_stops, max(1, round(travel / (viewport * 0.9))))
            for i in range(1, stops + 1):
                wheel_to(travel * i / stops)
                time.sleep(1.6)
            wheel_to(0)
            time.sleep(1.2)
        else:
            panel = None
            try:
                panel = page.evaluate(FIND_PANEL)
            except Exception:
                pass
            if panel:
                _human_move(page, panel["x"], panel["y"])
                stops = min(max_stops, max(1, round(panel["travel"] / 700)))
                step = min(panel["travel"] / stops, 700)
                for _ in range(stops):
                    _glide_wheel(page, step, over_ms=800)
                    time.sleep(1.5)
                _glide_wheel(page, -step * stops, over_ms=1100)
                time.sleep(0.8)

        _work_the_controls(page, wheel_to, brief=brief)
        time.sleep(2.5)
        browser.close()


# Words that mean a click costs somebody something. Matched against the
# control's own visible text and its accessible name.
UNSAFE_WORDS = (
    "delete", "remove", "destroy", "erase", "clear all", "reset",
    "buy", "pay", "checkout", "purchase", "order", "subscribe", "upgrade",
    "sign out", "log out", "logout", "sign up", "register",
    "submit", "confirm", "send", "publish", "deploy", "invite",
    "cancel", "unsubscribe", "delete account", "danger",
)

# The page returns candidates already filtered, because deciding in the
# page is the only way to see computed style, disabled state, and the
# form ancestry that makes a control unsafe.
FIND_CONTROLS = r"""
(unsafe) => {
  const out = [];
  const all = document.querySelectorAll('body *');
  const sel = 'button, [role="button"], summary, [role="tab"], [aria-expanded]';
  for (const el of document.querySelectorAll(sel)) {
    if (el.closest('form')) continue;                 // never submit anything
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    // A <button> with no type attribute reports type "submit", so
    // testing that alone rejects every ordinary button. Only a button
    // inside a form can submit one, and that is checked above.
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || +cs.opacity === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 24 || r.height < 16) continue;      // too small to read on film
    const name = ((el.innerText || '') + ' ' + (el.getAttribute('aria-label') || ''))
      .trim().toLowerCase();
    if (!name) continue;
    if (unsafe.some(w => name.includes(w))) continue;
    out.push({
      name: name.split('\n')[0].slice(0, 40),
      idx: Array.prototype.indexOf.call(all, el),
      top: r.top + window.scrollY,
      left: r.left + window.scrollX,
      w: r.width, h: r.height,
    });
    if (out.length >= 6) break;
  }
  return out;
}
"""


# A fixed element covering most of the viewport is a wall: a consent
# card, an onboarding modal, a newsletter scrim. Nothing behind it can
# be filmed until it goes. The click allowlist is affirmative words
# only, checked against UNSAFE_WORDS too, and the attempt happens once.
FIND_WALL = r"""
(affirm) => {
  for (const el of document.querySelectorAll('body *')) {
    const cs = getComputedStyle(el);
    if (cs.position !== 'fixed' && cs.position !== 'sticky') continue;
    if (cs.visibility === 'hidden' || cs.display === 'none' || +cs.opacity === 0) continue;
    const r = el.getBoundingClientRect();
    if (r.width * r.height < innerWidth * innerHeight * 0.6) continue;
    // The wall is up. Find its affirmative button.
    const scope = el.querySelectorAll('button, [role="button"], a');
    for (const b of scope) {
      const br = b.getBoundingClientRect();
      if (br.width < 24 || br.height < 16) continue;
      const name = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || ''))
        .trim().toLowerCase();
      if (!name) continue;
      if (affirm.some((w) => name.includes(w))) {
        return {x: br.left + br.width / 2, y: br.top + br.height / 2,
                name: name.slice(0, 40)};
      }
    }
    return {x: -1, y: -1, name: ''};  // a wall with no affirmative way out
  }
  return null;
}
"""

AFFIRM_WORDS = ("accept", "agree", "got it", "allow all", "continue",
                "i understand", "okay", "ok", "dismiss", "close")


def _clear_wall(page, mark) -> None:
    """One pass at a full-screen wall, before the film reads the page."""
    try:
        hit = page.evaluate(FIND_WALL, list(AFFIRM_WORDS))
    except Exception:
        return
    if not hit:
        return
    if hit["x"] < 0:
        print("[tour] a full-screen overlay has no affirmative button; "
              "filming what is visible", flush=True)
        return
    from runner.preview_tour import UNSAFE_WORDS as _uw  # self, explicit
    if any(w in hit["name"] for w in _uw):
        return
    _human_move(page, hit["x"], hit["y"])
    page.wait_for_timeout(300)
    page.mouse.click(hit["x"], hit["y"])
    page.wait_for_timeout(900)
    try:
        again = page.evaluate(FIND_WALL, list(AFFIRM_WORDS))
    except Exception:
        again = None
    if not again:
        print(f"[tour] dismissed an overlay via {hit['name']!r}", flush=True)


# The app-shell glide: when the window does not scroll, the content
# lives in an overflow container, and a glide over the window showed
# none of it. Playwright wheel events scroll whatever sits under the
# cursor, so the glide moves onto the tallest scrollable panel.
FIND_PANEL = r"""
() => {
  let best = null;
  for (const el of document.querySelectorAll('body *')) {
    if (el.scrollHeight - el.clientHeight < 200) continue;
    const cs = getComputedStyle(el);
    if (!/(auto|scroll|overlay)/.test(cs.overflowY)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 200 || r.height < 200) continue;
    const area = r.width * r.height;
    if (!best || area > best.area) {
      best = {area, x: r.left + r.width / 2, y: r.top + r.height / 2,
              travel: el.scrollHeight - el.clientHeight};
    }
  }
  return best;
}
"""


# A film nobody watches to the end is not a recap. Eight beats at about
# six seconds each, plus the intro, lands under a minute, which is also
# where the GIF stops.
MAX_SHOTS = 8

# Anything on the page a shot could be about, not just controls. A shot
# can name a heading, a badge, a chart or an empty state, so the search
# is over visible text, and interactive elements only score higher.
# Raw string: Python must not eat the \n in the text handling.
FIND_ANYTHING = r"""
([words, unsafe]) => {
  const hits = [];
  const inter = new Set(['BUTTON', 'A', 'SUMMARY', 'SELECT', 'INPUT', 'TEXTAREA']);
  const walk = document.querySelectorAll('body *');

  // How often each word appears on this page. A shot saying "currency
  // picker on the invoice form" is about the currency: "invoice" is
  // everywhere and carries no signal here. Counting matches alone tied
  // the Currency label with the Save invoice button and the tiebreak
  // handed it to the button.
  const df = new Map();
  for (const w of (document.body.innerText.toLowerCase().match(/[\p{L}\p{N}]{2,}/gu) || [])) {
    df.set(w, (df.get(w) || 0) + 1);
  }
  const weight = (w) => 1 / Math.log(2 + (df.get(w) || 0));

  let walkIdx = -1;
  for (const el of walk) {
    walkIdx += 1;
    const r = el.getBoundingClientRect();
    if (r.width < 16 || r.height < 12) continue;
    if (r.width > innerWidth * 1.5 || r.height > innerHeight * 3) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || +cs.opacity === 0) continue;
    // Own text only: a wrapper inherits every child's words and would
    // always outscore the thing actually named.
    let own = '';
    for (const n of el.childNodes) {
      if (n.nodeType === 3) own += n.nodeValue + ' ';
    }
    // A select or an input carries no text of its own. Its label is
    // how a person names it, so the beat has to see that too.
    let tied = '';
    if (inter.has(el.tagName) && !own.trim()) {
      const byFor = el.id ? document.querySelector('label[for="' + CSS.escape(el.id) + '"]') : null;
      tied = ((byFor || el.closest('label'))?.innerText || '');
    }
    const label = (own + ' ' + tied
      + ' ' + (el.getAttribute('aria-label') || '')
      + ' ' + (el.getAttribute('title') || '')
      + ' ' + (el.getAttribute('placeholder') || '')
      + ' ' + (el.getAttribute('name') || '')).trim().toLowerCase();
    if (!label) continue;
    const bag = new Set(label.match(/[\p{L}\p{N}]{2,}/gu) || []);
    let score = 0;
    for (const w of words) if (bag.has(w)) score += weight(w);
    if (!score) continue;
    const isInter = inter.has(el.tagName) || el.getAttribute('role') === 'button'
      || el.hasAttribute('aria-expanded');
    // Worth clicking on film: the click shows the page doing something.
    // A text field only takes focus, and a native select opens a menu
    // the compositor draws outside the page, which the capture misses.
    const clickable = el.tagName === 'BUTTON' || el.tagName === 'SUMMARY'
      || el.tagName === 'A' || el.getAttribute('role') === 'button'
      || el.getAttribute('role') === 'tab' || el.hasAttribute('aria-expanded');
    const name = label.split('\n')[0].slice(0, 60);
    const risky = unsafe.some(w => name.includes(w));
    hits.push({
      score, isInter, clickable, risky, name, idx: walkIdx,
      area: r.width * r.height,
      top: r.top + scrollY, left: r.left + scrollX, w: r.width, h: r.height,
      inForm: !!el.closest('form'),
    });
  }
  // Best word overlap wins. Then an interactive element, because a
  // click shows behaviour. Then the smallest, because a tight element
  // is the thing named and a big one is its container.
  hits.sort((a, b) =>
    (b.score - a.score) > 1e-6 ? 1 : (a.score - b.score) > 1e-6 ? -1 :
    (b.isInter ? 1 : 0) - (a.isInter ? 1 : 0) || a.area - b.area);
  return hits.slice(0, 5);
}
"""


DRAG_RE = re.compile(
    r"\bdrags?\s+(?:the\s+)?(.+?)\s+(?:on)?(?:to|into|onto)\s+(?:the\s+)?(.+)$",
    re.IGNORECASE,
)


def _shot_drag(shot: str) -> tuple[str, str] | None:
    """A shot written as "drag X to Y" names a directed drag.

    Round 3 (docs/PLAN.md, the GOONS card table) settled who may drag:
    only a driver that can read the app. The tour cannot, so it never
    invents one. The coding agent that wrote the change can, so a shot
    that says drag is performed exactly as directed."""
    text = shot.split(" on /")[0]  # a route suffix is not the target
    m = DRAG_RE.search(text)
    if not m:
        return None
    src, dst = m.group(1).strip(), m.group(2).strip()
    return (src, dst) if src and dst else None


def _shot_path(shot: str) -> str | None:
    """A path written inside a shot routes the beat to that page."""
    m = re.search(r"(?<![\w:/])(/[A-Za-z0-9._~\-/]*)", shot)
    if not m:
        return None
    path = m.group(1).rstrip(".,;")
    # A lone slash is the page we are already on, and a date or a
    # fraction is not a route.
    return path if len(path) > 1 else None


CENTER_AND_RECT = r"""
([idx, name, block]) => {
  const el = document.querySelectorAll('body *')[idx];
  if (!el) return null;
  let own = '';
  for (const n of el.childNodes) if (n.nodeType === 3) own += n.nodeValue + ' ';
  const label = (own + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
  // The page may have changed since the search; a wrong element is
  // worse than a missed beat.
  if (name && !label.includes(name.slice(0, 24))) return null;
  el.scrollIntoView({block: block || 'center', inline: 'nearest', behavior: 'smooth'});
  const r = el.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height};
}
"""


def _frames_of(page):
    """Every frame with its offset in page coordinates. The main frame
    is (0, 0); a subframe is wherever its <iframe> element sits."""
    out = []
    for fr in page.frames:
        if fr == page.main_frame:
            out.append((fr, 0.0, 0.0))
            continue
        try:
            fe = fr.frame_element()
            box = fe.bounding_box()
        except Exception:
            continue
        if box:
            out.append((fr, box["x"], box["y"]))
    return out


def _search_frames(page, words: list) -> tuple | None:
    """The best FIND_ANYTHING hit across every frame. A Storybook
    canvas is an iframe, and a search that only saw the top document
    either missed the shot or confidently hovered a top-page element
    that shared a word with it."""
    best = None
    for fr, ox, oy in _frames_of(page):
        try:
            hits = fr.evaluate(FIND_ANYTHING, [words, list(UNSAFE_WORDS)])
        except Exception:
            continue
        if hits:
            h = hits[0]
            key = (h["score"], 1 if h["clickable"] else 0, -h["area"])
            if best is None or key > best[0]:
                best = (key, h, fr)
    if best is None:
        return None
    return best[1], best[2]


def _center(page, fr, hit: dict, block: str = "center") -> dict | None:
    """Scroll the hit into view in its frame; final page coordinates."""
    try:
        rect = fr.evaluate(CENTER_AND_RECT,
                           [hit["idx"], hit["name"][:24], block])
    except Exception:
        return None
    if not rect:
        return None
    page.wait_for_timeout(650)  # let the smooth scroll land
    try:
        rect = fr.evaluate(
            "([idx]) => { const el = document.querySelectorAll('body *')[idx];"
            " if (!el) return null; const r = el.getBoundingClientRect();"
            " return {x: r.left + r.width/2, y: r.top + r.height/2,"
            " w: r.width, h: r.height}; }", [hit["idx"]])
    except Exception:
        return None
    if not rect:
        return None
    ox, oy = 0.0, 0.0
    if fr != page.main_frame:
        try:
            box = fr.frame_element().bounding_box()
            if box:
                ox, oy = box["x"], box["y"]
        except Exception:
            return None
    return {"x": ox + rect["x"], "y": oy + rect["y"],
            "w": rect["w"], "h": rect["h"]}



def _play_drag(page, label: str, ends: tuple[str, str], wheel_to,
               mark_safe) -> None:
    """A directed drag: press the named thing, carry it, drop it.

    Real mouse events at real coordinates, so the film carries the
    cursor track and the app sees what a hand would send. A 6 px nudge
    after the press breaks the movement thresholds drag libraries use
    (the GOONS table needed one), and the carry is slow enough to read.
    """
    src_q, dst_q = ends

    def q(query):
        words = _words(query)
        return _search_frames(page, words) if words else None

    src = q(src_q)
    dst = q(dst_q)
    if not src or not dst:
        missing = src_q if not src else dst_q
        mark_safe(f"{label} (not found)")
        print(f"[tour] drag end not found on {page.url}: {missing}", flush=True)
        time.sleep(2.0)
        return
    src_hit, src_fr = src
    dst_hit, dst_fr = dst
    if src_hit.get("risky") or dst_hit.get("risky"):
        # A directed drag is still bound by the cost words. The film
        # says why the beat did not play.
        mark_safe(f"{label} (not played: names a risky control)")
        print(f"[tour] drag refused, risky: {src_hit['name']!r} -> "
              f"{dst_hit['name']!r}", flush=True)
        time.sleep(2.0)
        return

    # Both ends on screen together, or the mouse cannot make the trip.
    # Centering the source can move the destination and centering the
    # destination can move the source, so bring the source to center,
    # nudge the destination into view gently, then re-read the source.
    vh = page.evaluate("window.innerHeight")
    spos = _center(page, src_fr, src_hit)
    dpos = _center(page, dst_fr, dst_hit, block="nearest")
    spos = _center(page, src_fr, src_hit, block="nearest") or spos
    if not spos or not dpos:
        mark_safe(f"{label} (not found)")
        time.sleep(2.0)
        return
    sx, sy, dx, dy = spos["x"], spos["y"], dpos["x"], dpos["y"]
    if not (8 < sy < vh - 8 and 8 < dy < vh - 8):
        mark_safe(f"{label} (not played: ends do not fit on one screen)")
        print(f"[tour] drag ends do not fit together: {src_q} -> {dst_q}",
              flush=True)
        time.sleep(2.0)
        return

    mark_safe(label)
    _human_move(page, sx, sy)
    page.wait_for_timeout(400)
    page.mouse.down()
    page.mouse.move(sx + 6, sy + 6, steps=4)   # break the threshold
    page.wait_for_timeout(300)
    page._qa_cursor = (sx + 6, sy + 6)
    _human_move(page, dx, dy)                  # the carry, eased
    page.wait_for_timeout(400)
    page.mouse.up()
    # The result is the beat: hold on what the drop changed.
    time.sleep(2.2)


import math


def _ease(t: float) -> float:
    """Raised cosine: still at 0, fastest mid-travel, settles at 1."""
    return 0.5 - 0.5 * math.cos(math.pi * min(max(t, 0.0), 1.0))


def _human_move(page, x: float, y: float) -> None:
    """Move the cursor the way a hand does: a slightly bowed path,
    accelerating out and settling in. Short hops stay direct."""
    last = getattr(page, "_qa_cursor", None) or (700.0, 360.0)
    dx, dy = x - last[0], y - last[1]
    dist = math.hypot(dx, dy)
    if dist < 60:
        page.mouse.move(x, y, steps=6)
        page._qa_cursor = (x, y)
        return
    # Bow perpendicular to the travel, a few percent of the distance,
    # alternating side by position so repeated moves do not arc alike.
    bow = min(dist * 0.06, 38.0) * (1 if (int(last[0] + x) % 2) else -1)
    px, py = -dy / dist * bow, dx / dist * bow
    mx, my = last[0] + dx / 2 + px, last[1] + dy / 2 + py
    samples = max(12, min(34, int(dist / 28)))
    for i in range(1, samples + 1):
        s = _ease(i / samples)
        # Quadratic bezier through the bowed midpoint.
        u = 1 - s
        cx = u * u * last[0] + 2 * u * s * mx + s * s * x
        cy = u * u * last[1] + 2 * u * s * my + s * s * y
        page.mouse.move(cx, cy)
        page.wait_for_timeout(9)
    page._qa_cursor = (x, y)


def _glide_wheel(page, total: float, over_ms: int = 900) -> None:
    """One eased scroll glide: wheel deltas follow the raised cosine,
    so the page accelerates and settles instead of stepping."""
    ticks = max(8, min(30, int(abs(total) / 60)))
    sent = 0.0
    for i in range(1, ticks + 1):
        want = total * _ease(i / ticks)
        page.mouse.wheel(0, want - sent)
        sent = want
        page.wait_for_timeout(max(12, over_ms // ticks))


def _close_popups(page, before_ids: set) -> None:
    """Close pages a click opened. A new tab produces no navigated
    event (measured: 0 of 19), so the film keeps showing the old tab
    while the popup lingers where a later navigation could steal the
    capture. The film says what happened instead of showing nothing."""
    try:
        for pg in page.context.pages:
            if id(pg) in before_ids or pg == page:
                continue
            url = pg.url
            pg.close()
            print(f"[tour] closed a tab the click opened: {url[:100]}",
                  flush=True)
    except Exception:
        pass


def _play_shot(page, shot: str, wheel_to, mark, base_url: str) -> None:
    """One beat: go where the shot says, find what it names, show it.

    Showing is the cursor arriving on the thing and staying long enough
    to read. A click follows only when the element is interactive and
    its own words do not say it costs somebody something. A shot that
    finds nothing still holds on the page, because a missing beat must
    not take the rest of the film with it."""
    label = re.sub(r"\s+", " ", shot).strip()[:60]

    def _mark_safe(text: str) -> None:
        # The chapter is the beat's record. Writing it must survive a
        # page the beat itself broke.
        try:
            mark(text)
        except Exception:
            pass

    try:
        path = _shot_path(shot)
        if path:
            origin = re.match(r"https?://[^/]+", base_url)
            if origin and not page.url.endswith(path):
                # In-page navigation, never goto: a second client's
                # Page.navigate on the recorder's tab kills wheel
                # scrolling for that tab+site (CLAUDE.md, motion
                # forensics 2026-08-26).
                try:
                    page.evaluate(
                        "u => { location.href = u }", origin.group(0) + path
                    )
                except Exception:
                    pass  # context died mid-redirect; the wait below settles
                page.wait_for_load_state("load")
                page.wait_for_timeout(1500)

        drag = _shot_drag(shot)
        if drag:
            _play_drag(page, label, drag, wheel_to, _mark_safe)
            return

        words = _words(shot)
        found = _search_frames(page, words) if words else None
        if not found:
            # The chapter says so. A beat that quietly held on the page
            # let the film claim coverage the matcher never delivered:
            # five --show lines produced five confident chapters even
            # when the page had none of the five.
            _mark_safe(f"{label} (not found)")
            print(f"[tour] shot not found on {page.url}: {label}", flush=True)
            _human_move(page, 700, 400)
            time.sleep(2.4)
            return
        _mark_safe(label)

        c, fr = found
        pos = _center(page, fr, c)
        vh = page.evaluate("window.innerHeight")
        if not pos or not (8 < pos["y"] < vh - 8):
            time.sleep(1.6)
            return
        x, y = pos["x"], pos["y"]

        # The cursor arrives the way a hand would, then rests. This is
        # the whole beat for a change you only need to look at.
        _human_move(page, x, y)
        time.sleep(1.8)

        if c["clickable"] and not c["risky"] and not c["inForm"]:
            before = page.url
            tabs = {id(pg) for pg in page.context.pages}
            page.mouse.click(x, y)
            page.wait_for_timeout(400)
            _close_popups(page, tabs)
            time.sleep(1.6)
            if page.url != before:
                page.go_back(wait_until="load")
                page.wait_for_timeout(1200)
        else:
            time.sleep(0.8)
    except Exception as e:
        # A beat that throws costs its own shot and nothing else, but
        # it must not vanish: a dropped chapter reads as a covered one.
        _mark_safe(f"{label} (failed)")
        print(f"[tour] shot failed: {label}: {e}", flush=True)
        return


def _words(text: str) -> list[str]:
    """Query words: unicode letter-or-digit runs of two or more,
    lowercased, stopwords out. A shot quoting a CJK or Hebrew label
    matches the run exactly; [a-z] alone matched nothing at all."""
    return [w for w in re.findall(r"[^\W_]{2,}", text.lower())
            if w not in STOPWORDS and not w.isdigit()]


# Words that carry no signal about which control a brief means.
STOPWORDS = frozenset("""
a an the and or of to for on in at is are was were be been new fix fixes
fixed add adds added update updates updated change changes changed page
app after before with without from into this that it its now then when
""".split())


def _rank_by_brief(controls: list, brief: str) -> tuple[list, bool]:
    """Put the control the brief describes first, and say whether one
    matched.

    A brief is a changelog line, so its words are usually the words on
    the control that changed. Matching them beats clicking whatever
    happens to be nearest, which is how a film of "New: bulk export"
    ended up clicking End Turn."""
    words = set(_words(brief))
    if not words:
        return controls, False

    def score(c) -> int:
        name = set(re.findall(r"[^\W_]{2,}", str(c.get("name", "")).lower()))
        return len(words & name)

    ranked = sorted(controls, key=score, reverse=True)
    return (ranked, True) if score(ranked[0]) else (controls, False)


def _work_the_controls(page, wheel_to, limit: int = 3, brief: str = "") -> None:
    """Work a few controls so the film shows the page behaving.

    Every candidate is filtered in the page first. The brief decides
    the order, so a film of a named change opens on that change.
    Clicking is done with the mouse at real coordinates so the record
    carries the cursor track and the ring, and the page is left where
    the film can see the result."""
    try:
        controls = page.evaluate(FIND_CONTROLS, list(UNSAFE_WORDS))
    except Exception:
        return
    if not controls:
        return
    controls, matched = _rank_by_brief(controls, brief)
    if matched:
        # The film is about the thing the brief names. Working other
        # controls after it buries the result the viewer came for, so
        # the matched one is the whole interaction.
        limit = 1

    before_url = page.url
    for c in controls[:limit]:
        try:
            # Center the control in its own scroll container and read
            # fresh viewport coordinates. The old math stored absolute
            # positions and re-derived them after a window scroll,
            # which was wrong by the whole scroll distance for a fixed
            # header or bar, and never reached an overflow panel.
            box = _center(page, page.main_frame, c)
            if not box:
                continue
            if box["y"] < 8 or box["y"] > page.evaluate("window.innerHeight") - 8:
                continue
            _human_move(page, box["x"], box["y"])
            page.wait_for_timeout(350)
            tabs = {id(pg) for pg in page.context.pages}
            page.mouse.click(box["x"], box["y"])
            page.wait_for_timeout(400)
            _close_popups(page, tabs)
            # Long enough for the result to be on screen in the film.
            page.wait_for_timeout(1200)
            if page.url != before_url:
                # A click that navigated is a different page; come back so
                # the film stays about the thing we were asked to film.
                page.go_back(wait_until="load")
                page.wait_for_timeout(1200)
        except Exception:
            continue


if __name__ == "__main__":
    tour(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 9223)
