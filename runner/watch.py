"""qa watch — film a browser session that any driver runs.

The harness owns the recorder. A coding agent, a person, or a storyboard
drives the browser; this process captures frames, inputs, console, and
network through the same raw-CDP tap the QA runner uses. The driver cannot
edit the record.

Usage (normally through bin/qa):
  .venv/bin/python -m runner.watch <url> [--out DIR] [--duration S]
      [--interval S] [--origins a.com,b.com] [--attach]

Stop conditions, first wins: a file named `stop` appears in the out dir,
--duration elapses, or Ctrl+C. On stop it writes manifest.json and renders
film.webm, film.gif, poster.jpg, and report.html via runner.film.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from runner.chrome import ensure_chrome, ensure_watch_chrome, reset_tabs
from runner.evidence import EvidenceTap, same_family

TICK_S = 0.1
# Extra captures after each click so the failure moment has frames.
BURST_OFFSETS_S = (0.12, 0.45)
# Health gate: the whole gate fits in this budget, and a capture under this
# size is a dead tab. The floor is NOT a broken-app test: measured on the
# watch Chrome (headless, DSF=2), the connection-refused page weighs 66 KB
# and example.com weighs 43 KB, so an error page is the bigger file. It
# catches a blank or wedged tab. Load failures are caught by _reachable and
# by the tap's own network events.
# Overridable: a fleet container reaching a cold dev server through
# the channel legitimately needs longer than a laptop reaching its own
# port. A field take of a static page of large images (2026-08-26) hit
# 200s for every asset and still missed the 8 s window on first try.
HEALTH_TIMEOUT_S = float(os.environ.get("QA_HEALTH_TIMEOUT_S", "8"))
HEALTH_MIN_BYTES = 20_000


def _origin(url: str) -> str:
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}".lower()


def _origin_key(url: str) -> tuple:
    """Scheme, host, and port. A target that redirects (http://localhost:3000
    landing on /login) keeps the same key, so the health gate passes it."""
    p = urllib.parse.urlsplit(url.lower())
    default = {"http": 80, "https": 443}.get(p.scheme)
    try:
        port = p.port or default
    except ValueError:
        port = default
    return (p.scheme, p.hostname, port)


def _reachable(url: str) -> str:
    """Empty when a server answers at url. Otherwise the connection error.

    The recorder Chrome runs on this machine, so a URL this process cannot
    open is a URL the recorded tab cannot show. Only two errors are fatal:
    the connection is refused, and the host does not resolve. A slow answer,
    a timeout, a TLS complaint, or any HTTP status means a server is there,
    and the browser decides what the tab shows. A cold Next dev server that
    compiles for 15 s must keep its take.
    """
    req = urllib.request.Request(url, headers={"User-Agent": "qa-watch/healthcheck"})
    try:
        urllib.request.urlopen(req, timeout=4).close()
    except urllib.error.HTTPError:
        pass  # 401, 404, 500: a server answered
    except urllib.error.URLError as e:
        if isinstance(e.reason, ConnectionRefusedError):
            return "connection refused"
        if isinstance(e.reason, socket.gaierror):
            return f"the host does not resolve ({e.reason.strerror or e.reason})"
        return ""
    except Exception:
        return ""
    return ""


def _load_failed(tap, page_url: str) -> str:
    """The tab's own verdict: a failed request for the document itself.

    Reads the tap ring, which holds what Chrome reported (a TLS refusal or
    a proxy failure that a plain HTTP client tolerates lands here). Only the
    document URL counts; a failed image is a finding for the report, and the
    take is still worth filming.
    """
    want = page_url.rstrip("/")
    for e in list(tap.ring):
        if e.get("kind") != "requestfailed" or e.get("blocked_reason"):
            continue
        if str(e.get("url", "")).rstrip("/") == want:
            return f"the tab reported {e.get('error', 'a failed request')} for {page_url}"
    return ""


def _page_targets(port: int) -> list[dict]:
    try:
        raw = urllib.request.urlopen(
            f"http://localhost:{port}/json/list", timeout=3
        ).read()
        return [t for t in json.loads(raw) if t.get("type") == "page"]
    except Exception:
        return []


def _health_check(tap, url: str, out_dir: Path, port: int, attach_only: bool) -> tuple:
    """Prove the recorded tab shows the app before the take starts.

    A field test filmed six minutes of a connection-refused page because
    nothing looked at the tab. Four checks answer that, in the order that
    names the cause fastest: the URL answers, the CDP target list holds a
    page on the target origin (the tap opened it), one probe capture is
    large enough to be a live tab, and the tab reported no failure for its
    own document. Returns (page_url, reason); reason is empty on success.
    """
    deadline = time.time() + HEALTH_TIMEOUT_S
    probe = out_dir / "healthcheck.png"
    probe.unlink(missing_ok=True)
    want = _origin_key(url)
    page_url = ""
    seen: list[str] = []

    # (a) the server. --attach records a browser this process never pointed
    # at the target, and that browser can sit on a network this one cannot
    # reach, so the URL test belongs to the modes that navigate.
    if not attach_only:
        err = _reachable(url)
        if err:
            return "", f"{url} does not answer ({err})"

    # (b) the tab itself. --attach records a browser this process never
    # reset, so it only needs a live page, not one on the target origin.
    while time.time() < deadline:
        pages = _page_targets(port)
        seen = [t.get("url", "") for t in pages]
        hit = [
            u for u in seen
            if u and (attach_only or _origin_key(u) == want)
        ]
        if not hit:
            # The server may have redirected to its canonical host.
            # Adopt a landing in the same family and say so, instead of
            # failing the take with an error that blames the app.
            kin = [u for u in seen if u and same_family(u, url)]
            if kin:
                hit = kin
                print(f"[watch] target redirected: filming {kin[-1][:100]}",
                      flush=True)
        if hit:
            page_url = hit[-1]
            break
        time.sleep(0.25)
    if not page_url:
        if attach_only:
            return "", f"no page target on the Chrome at :{port}"
        return "", (
            f"no tab on {_origin(url)} after {HEALTH_TIMEOUT_S:.0f}s "
            f"(open tabs: {', '.join(s[:60] for s in seen) or 'none'})"
        )

    # (c) probe captures through the tap. capture_to is fire-and-forget,
    # so poll for the file the same way the take does. A page that
    # answered but has not painted yet (github.com takes a beat) makes a
    # near-blank first capture, so an undersized probe re-arms until the
    # deadline instead of failing on the first white frame.
    size = 0
    while time.time() < deadline:
        probe.unlink(missing_ok=True)
        tap.capture_to(str(probe))
        while time.time() < deadline and not probe.exists():
            time.sleep(0.2)
        if not probe.exists():
            break
        size = probe.stat().st_size
        # A dark boot screen compresses under the byte floor while
        # being perfectly alive (measured: a solid dark page is 18 KB
        # at this window). Text in the document is the second signal.
        if size >= HEALTH_MIN_BYTES or tap.page_has_content():
            probe.unlink(missing_ok=True)
            # (d) the browser's own verdict on the document. A failed
            # FIRST document deserves one more try before the take is
            # refused: a cold dev server 500s its first hit while it
            # compiles, and the channel relay can answer the very first
            # request before the far end has attached. Retrying is what
            # a person at the keyboard would do.
            reason = _load_failed(tap, page_url)
            if reason and not attach_only:
                want = page_url.rstrip("/")
                for _ in range(2):
                    time.sleep(1.5)
                    # Drop only the stale document-failure entries; the
                    # rest of the first-load evidence stays in the record.
                    kept = [e for e in tap.ring
                            if not (e.get("kind") == "requestfailed"
                                    and str(e.get("url", "")).rstrip("/") == want)]
                    tap.ring.clear()
                    tap.ring.extend(kept)
                    tap.navigate(url)
                    time.sleep(2.0)
                    reason = _load_failed(tap, page_url)
                    if not reason:
                        print("[watch] first load failed; the retry "
                              "rendered", flush=True)
                        break
            return page_url, reason
        time.sleep(0.8)
    if not size:
        return page_url, f"the probe capture wrote no file in {HEALTH_TIMEOUT_S:.0f}s"
    return page_url, (
        f"the probe capture is {size / 1000:.1f} KB, under the "
        f"{HEALTH_MIN_BYTES // 1000} KB floor for a rendered page"
    )


def watch(
    url: str,
    out_dir: Path,
    duration_s: float,
    interval_s: float,
    extra_origins: list[str],
    attach_only: bool,
    headed: bool = False,
    title: str = "",
    notes: str = "",
    render: bool = True,
) -> Path:
    # One recorder per browser. Two watches on the same port drive the
    # same tabs and close each other's pages mid-take, which produces a
    # half-recorded session and no error worth reading.
    lock = Path.home() / ".qa-agent" / f"watch-{9222 if headed or attach_only else 9223}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    if lock.exists():
        try:
            other_pid, other_dir = lock.read_text().split("\n", 1)
            os.kill(int(other_pid), 0)  # raises if that process is gone
            sys.exit(
                f"qa watch: a recording is already running on this Chrome "
                f"(pid {other_pid}, out {other_dir}). Stop it first, or record "
                f"the other session to a different browser."
            )
        except (ProcessLookupError, ValueError):
            lock.unlink(missing_ok=True)  # stale lock from a killed run
    lock.write_text(f"{os.getpid()}\n{out_dir}")

    out_dir.mkdir(parents=True, exist_ok=True)
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(exist_ok=True)
    stop_file = out_dir / "stop"
    if stop_file.exists():
        stop_file.unlink()

    events_log = (out_dir / "events.jsonl").open("a")

    def emit(evt: dict) -> None:
        events_log.write(json.dumps(evt) + "\n")
        events_log.flush()

    # Default: an invisible headless Chrome on :9223 with its own profile —
    # nothing appears on the desktop and rendering is clean. --headed keeps
    # the 9222 agent Chrome (BYO logged-in sessions live there). --attach
    # records whatever already listens on :9222.
    port = 9222 if (headed or attach_only) else 9223
    if not attach_only:
        if headed:
            ensure_chrome()
        else:
            ensure_watch_chrome(port)
        if not reset_tabs("about:blank", port=port):
            # One retry against a fresh Chrome; a wedged one produces a
            # take where every capture dies with no visible cause.
            subprocess.run(["pkill", "-f", "chrome-for-agents-watch" if port == 9223
                            else "chrome-for-agents"], capture_output=True)
            time.sleep(2)
            if headed:
                ensure_chrome()
            else:
                ensure_watch_chrome(port)
            if not reset_tabs("about:blank", port=port):
                lock.unlink(missing_ok=True)
                sys.exit(
                    "qa watch: the recorder Chrome is unhealthy (a stale or "
                    "wedged tab survived two resets). Close it and rerun:\n"
                    f"  pkill -f chrome-for-agents{'-watch' if port == 9223 else ''}"
                )

    allowed = [_origin(url)] + [o.strip() for o in extra_origins if o.strip()]
    tap = EvidenceTap(
        allowed, emit=emit, ring_max=200_000, record_input=True,
        cdp_http=f"http://localhost:{port}",
        body_dir=str(out_dir / "bodies"),
    )
    tap.auto_dialogs = not headed
    tap.start()

    # Navigate AFTER the tap is armed. Network.enable is not
    # retroactive: navigating first meant the film of a broken first
    # paint had an empty evidence strip for the one moment that broke
    # it (a stale-chunk 404 on a deploy preview never reached the
    # record). The tap owns the navigation now.
    if not attach_only:
        time.sleep(0.7)  # let the attach settle on the blank tab
        tap.navigate(url)

    page_url, reason = _health_check(tap, url, out_dir, port, attach_only)
    if reason:
        tap.stop()  # stops the loop first, so a late capture cannot land
        (out_dir / "healthcheck.png").unlink(missing_ok=True)
        events_log.close()
        lock.unlink(missing_ok=True)
        sys.exit(
            f"qa watch: the recorded tab does not show the app, so this take "
            f"stopped before it filmed an error page.\n"
            f"  check: {reason}\n"
            f"  two common causes:\n"
            f"    1. the app is not running at {url}. Start the dev server "
            f"and open the URL in a browser to confirm.\n"
            f"    2. the recorder Chrome is unhealthy. Close it and rerun:\n"
            f"       pkill -f chrome-for-agents"
            f"{'-watch' if port == 9223 else ''}"
        )
    print(f"[watch] page verified: {page_url}", flush=True)

    started_at = time.time()
    mode = "attached" if attach_only else ("headed" if headed else "headless, invisible")
    print(f"[watch] recording {url} ({mode}, cdp :{port})", flush=True)
    print(f"[watch] out: {out_dir}", flush=True)
    print(f"[watch] stop: touch {stop_file}  (or wait {duration_s:.0f}s)", flush=True)

    stopping = {"now": False}
    # Signal handlers only install in the main thread; the cloud runner
    # records in a worker thread, where the stop file is the only stop.
    import threading as _threading

    if _threading.current_thread() is _threading.main_thread():
        signal.signal(signal.SIGINT, lambda *_: stopping.update(now=True))
        signal.signal(signal.SIGTERM, lambda *_: stopping.update(now=True))

    def capture() -> None:
        tap.capture_to(str(frames_dir / f"frame-{int(time.time() * 1000)}.png"))

    ax_dir = out_dir / "ax"
    ax_dir.mkdir(parents=True, exist_ok=True)

    def capture_fullpage() -> None:
        ts = int(time.time() * 1000)
        tap.capture_fullpage_to(str(frames_dir / f"fullpage-{ts}.png"))
        tap.capture_ax_to(str(ax_dir / f"ax-{ts}.txt"))

    seen = 0  # ring index already scanned (ring_max is large; no eviction)
    last_capture = 0.0
    bursts: list[float] = []
    clicks = 0
    # Full-page captures: once per settled page state, so a renderer can
    # synthesize smooth scroll from any offset. Triggers: navigation settle,
    # and the first scroll of a page state that has no capture yet.
    fullpage_due: list[float] = [started_at + 1.8]
    last_fullpage = 0.0
    epoch_has_fullpage = False
    # A fullpage taken MID-gesture bakes sticky chrome at the capture
    # moment's offset and every synthesized crop inherits the lie, so the
    # scroll-triggered capture waits for the gesture to settle.
    last_scroll_at = 0.0
    scroll_full_wanted = False
    # The motion track: while inputs, mutations or a playing video say the
    # screen is moving, the tap bursts JPEG captures back to back (its own
    # loop — the cadence is the capture round-trip, not this tick). This
    # loop only extends the deadline; the tap owns the budget.
    motion_until = 0.0

    while not stopping["now"]:
        now = time.time()
        if stop_file.exists() or now - started_at >= duration_s:
            break
        # Chrome serializes captures per target, so a 2x PNG still mid-burst
        # would stall the motion track for its whole encode; while motion is
        # filming, the JPEGs are the record and the stills wait.
        if now - last_capture >= interval_s and now >= motion_until:
            last_capture = now
            capture()
        snap = list(tap.ring)
        for evt in snap[seen:]:
            k = evt.get("k")
            if evt.get("kind") == "input":
                if k in ("s", "c", "d", "k", "v"):
                    motion_until = max(motion_until, now + 0.9)
                elif k == "m":
                    motion_until = max(motion_until, now + 0.4)
                elif k == "u" and evt.get("n", 0) >= 3:
                    motion_until = max(motion_until, now + 0.6)
            if evt.get("kind") == "input" and k == "c":
                clicks += 1
                bursts.extend(now + o for o in BURST_OFFSETS_S)
            elif evt.get("kind") == "navigated":
                fullpage_due.append(now + 1.6)
                epoch_has_fullpage = False
                scroll_full_wanted = False
            elif evt.get("kind") == "input" and k == "s":
                last_scroll_at = now
                if not epoch_has_fullpage:
                    scroll_full_wanted = True
            elif evt.get("kind") == "fullpage":
                epoch_has_fullpage = True
        seen = len(snap)
        if now < motion_until:
            tap.motion_burst_until(str(frames_dir), motion_until)
        if scroll_full_wanted and now - last_scroll_at >= 0.7:
            scroll_full_wanted = False
            epoch_has_fullpage = True
            fullpage_due.append(now)
        while bursts and bursts[0] <= now:
            bursts.pop(0)
            capture()
        while fullpage_due and fullpage_due[0] <= now:
            fullpage_due.pop(0)
            if now - last_fullpage >= 3.0:
                last_fullpage = now
                capture_fullpage()
            else:
                # Too soon after the last one: retry, never drop — a
                # dropped settle capture left mid-gesture fullpages as a
                # page state's only scroll source.
                fullpage_due.append(now + 1.2)
        time.sleep(TICK_S)

    ended_at = time.time()
    time.sleep(1.2)  # let fire-and-forget captures land
    tap.stop()
    events_log.close()
    lock.unlink(missing_ok=True)

    frames = sorted(
        (
            {"file": f.name, "at": int(f.stem.split("-")[1]) / 1000.0}
            for pattern in ("frame-*.png", "motion-*.jpg")
            for f in frames_dir.glob(pattern)
            if f.stat().st_size > 0
        ),
        key=lambda d: d["at"],
    )
    manifest = {
        "schema": 1,
        "url": url,
        "title": title,
        "notes": notes,
        "started_at": started_at,
        "ended_at": ended_at,
        "clicks": clicks,
        "frames": frames,
        "events": list(tap.ring),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest))

    # session.jsonl: the unified timeline. Everything the tap holds plus
    # the frames, one JSON line per event, sorted by time. The structured
    # half of the record — greppable, slice-able, agent-consumable —
    # while the film is the human half.
    timeline = [dict(e) for e in manifest["events"]]
    timeline += [{"at": f["at"], "kind": "frame", "file": f["file"]} for f in frames]
    timeline.sort(key=lambda e: e.get("at", 0))
    with (out_dir / "session.jsonl").open("w") as sj:
        for e in timeline:
            sj.write(json.dumps(e) + "\n")

    print(
        f"[watch] recorded {ended_at - started_at:.0f}s — "
        f"{len(frames)} frames, {clicks} clicks, {len(manifest['events'])} events",
        flush=True,
    )

    if not render:
        # Hybrid mode: the record is complete and the render belongs to
        # whoever has the cycles for it (docs/CLOUD.md mode 2). The film
        # module never loads, so this machine pays for the capture only.
        print(
            f"[watch] recorded without render; qa cloud-render {out_dir} "
            f"ships it for rendering",
            flush=True,
        )
        return out_dir

    from runner import film

    render_started = time.time()
    artifacts = film.render(out_dir)
    render_s = round(time.time() - render_started, 2)
    for name, path in artifacts.items():
        print(f"[watch] {name}: {path}", flush=True)

    # Render cost, back into the record. The manifest above is written
    # before the render, so this second write adds the two numbers once
    # they exist. A render that throws leaves the first write intact.
    manifest["render_s"] = render_s
    film_s = None
    try:
        film_s = json.loads((out_dir / "timeline.json").read_text()).get("duration_s")
    except (ValueError, OSError):
        pass
    if film_s is not None:
        manifest["film_s"] = film_s
    (out_dir / "manifest.json").write_text(json.dumps(manifest))
    print(
        f"[watch] render {render_s:.0f}s"
        + (f" for a {film_s:.0f}s film" if film_s else ""),
        flush=True,
    )
    return out_dir


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa watch")
    ap.add_argument("url")
    ap.add_argument("--out", default=None)
    ap.add_argument("--duration", type=float, default=120.0)
    ap.add_argument("--interval", type=float, default=0.7)
    ap.add_argument("--origins", default="")
    ap.add_argument("--attach", action="store_true", help="attach to a running Chrome on :9222; do not launch or reset tabs")
    ap.add_argument("--headed", action="store_true", help="use the visible 9222 agent Chrome (BYO logged-in profile)")
    ap.add_argument("--title", default="", help="one line on what this session is about")
    ap.add_argument("--notes", default="", help="notes shown under the film in the dashboard")
    ap.add_argument("--no-render", action="store_true",
                    help="record only; ship the record with qa cloud-render")
    args = ap.parse_args()

    url = args.url if args.url.startswith("http") else f"http://{args.url}"
    out = Path(args.out) if args.out else Path("data/watch") / time.strftime("%Y%m%d-%H%M%S")
    from runner.style import check
    check(args.title, what="title")
    check(args.notes, what="notes")
    watch(url, out, args.duration, args.interval, args.origins.split(","), args.attach,
          headed=args.headed, title=args.title, notes=args.notes,
          render=not args.no_render)


if __name__ == "__main__":
    main()
