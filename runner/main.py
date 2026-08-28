"""Runner: one exploratory QA session.

Spawned by the dashboard (POST /api/runs). Flow:
  1. fetch run config from the dashboard API
  2. ensure agent Chrome, normalize state, start evidence tap + policy
  3. start H session (local browser) with a report_finding custom tool
  4. stream events -> steps + screenshots; tool calls -> findings w/ evidence
  5. finish: verdict from the final answer, cancel session, drain ingest
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_env() -> None:
    env_file = REPO / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


INSTRUCTIONS = """You are a meticulous exploratory QA tester on a real product.
THE report_finding TOOL IS YOUR DELIVERABLE. An issue that was not filed with
report_finding does not exist for the team — the final answer is only a
summary, never the place issues appear first. File each issue the MOMENT you
notice it (one call per distinct issue; consolidate repeats of the same root
cause). Before you give your final answer, check: every issue your summary
mentions must already be filed via report_finding.
Work like a paid human tester on a new feature:
- Follow the charter. Try the happy path first, then edge cases: empty and
  invalid inputs, boundary values, back-button, refresh mid-flow, double-submit.
- Ground every claim in what you actually see. Never invent findings.
- A finding can be small: a typo, a dead link, a stale date, a confusing
  label. If a human tester would write it down, file it.
- Findings must be self-contained: expected vs actual in plain words, and
  reproduction steps a stranger could follow without any other context.
- Placeholder/example text inside an empty input is NOT entered content —
  before concluding a button or submit is broken, confirm the fields actually
  contain your input.
- If you get stuck (a stuck overlay, an unresponsive page), file the finding,
  then RECOVER: refresh the page or navigate back to the target URL and
  continue with the remaining charter items. Never let one bug end coverage.
- If the charter lists numbered missions, work them in order and call the
  mission_update tool when you START each one and again when it ends
  (done, blocked, or skipped). Later missions matter as much as earlier
  ones — budget your steps so every mission gets attention.
SAFETY POLICY (hard rules):
- Stay on the target application. Do not browse to unrelated sites.
- Read-mostly: do NOT submit forms that create, modify, or delete real data,
  do NOT complete purchases or send messages/emails, unless the charter's
  side-effects grant explicitly allows it.{side_effects}
When you are done (or told to stop), answer with a short markdown report:
one verdict line, what you covered (bullet list), and anything you could not
test and why. No internal reasoning, no step-by-step commentary."""

# The final answer described more issues than were filed via the tool — one
# corrective round-trip before accepting (3/3 real-site dogfood runs hoarded
# issues in the verdict; validation run bqw_h_hV filed 1 of 5).
CORRECTIVE_MSG = (
    "[Owner] Your report describes issues that were never filed with the "
    "report_finding tool — unfiled issues do not reach the team. File each "
    "issue from your report that you have NOT already filed via "
    "report_finding now (one call per issue, with click_x/click_y when it is "
    "visible on screen), then send your final answer again."
)

STALL_MSG = (
    "[Owner] Several steps on the same page with no visible progress. File "
    "any finding you can prove, then refresh or navigate back to the target "
    "and continue with the next mission."
)

PACE_MSG = (
    "[Owner] Call mission_update for the mission you are on, wrap it up, and "
    "move to the next one — later missions matter as much as this one."
)

EVIDENCE_HINT = (
    "[Evidence] Your browser view cannot show this, but since your last action "
    "the page produced these console/network errors:\n{lines}\n"
    "A UI that looked fine may be hiding a failure. Investigate whether an "
    "action silently failed, and file a finding if so (the failed request or "
    "console error IS the evidence)."
)

MISSION_START_MSG = (
    "[Owner] The charter lists missions. Call mission_update now for the one "
    "you are working ('1. <name>', 'started') and keep coverage updated as "
    "you complete each mission."
)

_ISSUE_HINT = re.compile(
    r"bug|broken|issue|error|404|missing|fail|outdated|stale|dead link|"
    r"cannot|can't|does ?n[o']t (work|respond|load)|unresponsive|wrong",
    re.IGNORECASE,
)


def _coverage_from_verdict(verdict: str) -> list[dict]:
    """Fallback when the agent narrated missions in prose but never called
    mission_update (same tool-adoption gap report_finding had). Parses lines
    like '### Mission 1: Save flow - BLOCKED' / 'Mission 2: … NOT COMPLETED'."""
    if not verdict:
        return []
    out: list[dict] = []
    seen: set = set()
    # Only trust lines inside a missions/coverage section — recommendation and
    # findings lists are also numbered and would pollute coverage otherwise.
    heading_re = re.compile(r"^#{1,4}\s+(.*)$")
    in_section = False
    line_re = re.compile(r"^#*\s*(?:mission\s*)?\d+[.:]\s*(.+)$", re.I)
    for raw in verdict.splitlines():
        line = raw.strip()
        h = heading_re.match(line)
        if h and not line_re.match(line.lstrip("-* ")):
            title = h.group(1).lower()
            in_section = any(w in title for w in ("mission", "covered", "coverage", "what was tested", "what i tested"))
            continue
        # An inline 'Mission N:' line is always trustworthy even outside a section.
        inline_mission = re.match(r"^#*\s*mission\s*\d+", line, re.I)
        if not (in_section or inline_mission):
            continue
        m = line_re.match(line.lstrip("-* "))
        if not m:
            continue
        body = m.group(1).strip()
        up = body.upper()
        status = "started"
        if "NOT COMPLET" in up or "NOT TESTED" in up or "SKIP" in up:
            status = "skipped"
        elif "BLOCK" in up or "FAIL" in up:
            status = "blocked"
        elif "COMPLET" in up or "PASS" in up or "DONE" in up or "✓" in body:
            status = "done"
        name = re.split(r"\s[-–—:]\s", body)[0].strip().strip("*").strip()[:120]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({"mission": name, "status": status, "note": "from verdict", "at": time.time()})
    return out


def _issues_listed(answer: str) -> int:
    """Verdicts consistently number their issues as markdown headings
    ('### 1. …') or a '## Findings' numbered list — count them so the
    corrective round fires when the report outruns the filed findings."""
    n = len(re.findall(r"^#{2,4}\s*\d+\.", answer, re.M))
    if n == 0 and re.search(r"^#{2,3}\s*(Findings|Bugs|Issues)", answer, re.M):
        n = len(re.findall(r"^\s*\d+\.\s+\*?\*?", answer, re.M))
    return n


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    load_env()
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(line_buffering=True)
        except Exception:
            pass

    api_base = os.environ.get("QA_API_BASE", "http://localhost:4600")

    from runner.chrome import ensure_chrome, reset_tabs
    from runner.evidence import EvidenceTap, _origin
    from runner.ingest import IngestClient

    ing = IngestClient(api_base, args.run_id)
    run = ing.fetch_config()
    target_url = run["target_url"]
    charter = run["charter"]
    max_steps = int(run.get("max_steps") or 40)
    time_budget_s = int(run.get("time_budget_s") or 480)
    raw_origins = run.get("allowed_origins") or []
    # API serves this pre-parsed (web/lib/db.ts safeParse); tolerate a raw JSON string too
    extra_origins = raw_origins if isinstance(raw_origins, list) else json.loads(raw_origins)
    side_effects = (run.get("allow_side_effects") or "").strip()

    shots_dir = REPO / "data" / "screenshots" / args.run_id
    shots_dir.mkdir(parents=True, exist_ok=True)

    ing.start()
    ing.patch(status="running", started_at=time.time())
    ing.step(idx=-1, at=time.time(), kind="system", narration=f"Preparing agent browser for {target_url}")

    try:
        # Planner (smart static pass) before the browser: files text-provable
        # findings now and turns the charter into a risk-ordered mission list.
        # Degrades to a plain browser session if there is no ANTHROPIC_API_KEY.
        from runner.planner import missions_to_charter, plan

        planned = plan(target_url, charter, extra_origins)
        for f in planned.get("static_findings", []):
            ing.finding(
                {
                    "id": secrets.token_urlsafe(8),
                    "at": time.time(),
                    "step_idx": None,
                    "title": str(f.get("title", ""))[:200],
                    "severity": f.get("severity") if f.get("severity") in ("blocker", "major", "minor", "nit") else "minor",
                    "category": f.get("category") if f.get("category") in ("functional", "visual", "copy", "ux", "perf", "a11y", "console") else "copy",
                    "expected": str(f.get("expected", ""))[:1000],
                    "actual": str(f.get("actual", ""))[:1000],
                    "repro": [f"Open {f.get('url', target_url)}", "Observe the issue in the page source/content"],
                    "confidence": "certain",
                    "anchor": None,
                    "screenshot": None,
                    "evidence": [{"at": time.time(), "kind": "static", "payload": {"url": f.get("url", ""), "quote": str(f.get("evidence", ""))[:400]}}],
                }
            )
        if planned.get("static_findings"):
            ing.step(idx=-1, at=time.time(), kind="system",
                     narration=f"Static pass filed {len(planned['static_findings'])} finding(s) before the browser started")
        charter = missions_to_charter(charter, planned.get("missions", []), planned.get("surface_notes", ""))

        ensure_chrome()
        reset_tabs()

        allowed = [_origin(target_url)] + [
            o if o.startswith("http") else f"https://{o}" for o in extra_origins
        ]
        allowed = [_origin(o) if o.startswith("http") else o for o in allowed]
        tap = EvidenceTap(allowed_origins=[o for o in allowed if o], emit=ing.event)
        tap.start()
        tap.normalize_scroll()  # H SDK fractional-scroll crash workaround

        run_session(ing, tap, args.run_id, target_url, charter, max_steps, time_budget_s, side_effects, shots_dir)
        tap.stop()
    except Exception as exc:  # noqa: BLE001 — report, don't crash silently
        ing.patch(status="failed", error=str(exc)[:500], finished_at=time.time())
    finally:
        ing.close()


def run_session(
    ing, tap, run_id: str, target_url: str, charter: str,
    max_steps: int, time_budget_s: int, side_effects: str, shots_dir: Path,
) -> None:
    from hai_agents import Client

    client = Client()
    obs_counter = {"n": 0}
    latest_shot = {"file": None, "url": None}
    findings_count = {"n": 0}
    coverage: list[dict] = []
    mission_track = {"last_obs": 0, "pace_nudges": 0}
    stall = {"url": None, "count": 0, "nudges": 0}
    evidence_wm = {"ts": time.time(), "sent": 0}
    stopping = threading.Event()

    def report_finding(
        title: str,
        severity: str,
        category: str,
        expected: str,
        actual: str,
        repro_steps: list[str],
        confidence: str = "likely",
        click_x: int | None = None,
        click_y: int | None = None,
    ) -> str:
        """Record a QA finding the moment you notice it. severity: blocker|major|minor|nit.
        category: functional|visual|copy|ux|perf|a11y|console. confidence: certain|likely|speculative.
        Whenever the finding involves ANYTHING visible on screen you MUST pass click_x
        and click_y (viewport pixels of the element) so the report pins it on the screenshot."""
        sev = severity if severity in ("blocker", "major", "minor", "nit") else "minor"
        cat = category if category in ("functional", "visual", "copy", "ux", "perf", "a11y", "console") else "functional"
        anchor = None
        if click_x is not None and click_y is not None:
            anchor = tap.resolve_anchor(int(click_x), int(click_y)) or {"x": int(click_x), "y": int(click_y)}
            anchor.setdefault("x", int(click_x))
            anchor.setdefault("y", int(click_y))
        ing.finding(
            {
                "id": secrets.token_urlsafe(8),
                "at": time.time(),
                "step_idx": obs_counter["n"] - 1,
                "title": title[:200],
                "severity": sev,
                "category": cat,
                "expected": expected[:1000],
                "actual": actual[:1000],
                "repro": [str(s)[:300] for s in (repro_steps or [])][:12],
                "confidence": confidence if confidence in ("certain", "likely", "speculative") else "likely",
                "anchor": anchor,
                "screenshot": latest_shot["file"],
                "evidence": tap.window(45.0),
            }
        )
        findings_count["n"] += 1
        return "finding recorded — continue testing"

    def mission_update(mission: str, status: str, note: str = "") -> str:
        """Track progress on the charter's missions. Call when you START a
        mission and again when it ends. status: started|done|blocked|skipped.
        mission: the mission's short name from the charter, e.g. '2. deck import'.
        note: one line — what happened, or why blocked/skipped."""
        st = status if status in ("started", "done", "blocked", "skipped") else "started"
        entry = {
            "mission": str(mission)[:120],
            "status": st,
            "note": str(note)[:300],
            "at": time.time(),
        }
        for i, c in enumerate(coverage):
            if c["mission"] == entry["mission"]:
                coverage[i] = entry
                break
        else:
            coverage.append(entry)
        mission_track["last_obs"] = obs_counter["n"]
        ing.patch(coverage=json.dumps(coverage))
        ing.step(
            idx=obs_counter["n"] - 1, at=time.time(), kind="system",
            narration=f"mission {st}: {entry['mission']}"
            + (f" — {entry['note']}" if entry["note"] else ""),
        )
        return "noted — continue"

    task = (
        f"Target application: {target_url}\n\nCharter from the product owner:\n{charter}\n\n"
        "Explore and test accordingly. Report findings via the report_finding tool as you go."
    )
    session = client.start_session(
        agent={
            "name": "qa-tester",
            "description": "Exploratory QA tester running on the local browser.",
            "instructions": INSTRUCTIONS.format(
                side_effects=(
                    f"\n- The owner grants these side effects: {side_effects}" if side_effects else ""
                )
            ),
            "environments": [
                {"id": "local-web", "kind": "web", "host": "user_device", "start_url": target_url}
            ],
        },
        messages=task,
        tools=[report_finding, mission_update],
        max_steps=max_steps,
        max_time_s=time_budget_s,
        idle_timeout_s=20,
    )
    try:
        info = session.get()
        info_d = info.model_dump() if hasattr(info, "model_dump") else dict(info)
    except Exception:
        info_d = {}
    ing.patch(
        h_session_id=str(info_d.get("id") or getattr(session, "id", "") or ""),
        agent_view_url=str(info_d.get("agent_view_url") or ""),
    )

    # Control channel: nudges + stop from the dashboard.
    ing.on_nudge = lambda text: _safe(lambda: session.send_message({"type": "user_message", "message": f"[Owner nudge] {text}"}))

    def do_stop() -> None:
        if not stopping.is_set():
            stopping.set()
            _safe(session.force_answer)

    ing.on_stop = do_stop

    # Stream thread: observations -> steps + screenshots; policy/actions -> narration.
    def pump_stream() -> None:
        hai_key = os.environ["HAI_API_KEY"]
        try:
            for event in session.stream(until="terminal"):
                data = getattr(event, "data", None) or {}
                if not isinstance(data, dict):
                    try:
                        data = data.model_dump()  # pydantic event payloads
                    except Exception:
                        continue
                kind = data.get("kind")
                if kind == "observation_event":
                    idx = obs_counter["n"]
                    obs_counter["n"] += 1
                    meta = data.get("metadata") or {}
                    # Stall: many observations of one URL with nothing filed.
                    obs_url = (meta.get("url") or "").split("#")[0]
                    if obs_url and obs_url == stall["url"]:
                        stall["count"] += 1
                    else:
                        stall["url"], stall["count"] = obs_url, 0
                    if stall["count"] >= 7 and stall["nudges"] < 2:
                        stall["nudges"] += 1
                        stall["count"] = 0
                        _safe(lambda: session.send_message({"type": "user_message", "message": STALL_MSG}))
                    # Adoption: charter lists missions but none was declared.
                    if (
                        not coverage
                        and "mission" in charter.lower()
                        and obs_counter["n"] == 8
                        and mission_track["pace_nudges"] == 0
                    ):
                        mission_track["pace_nudges"] += 1
                        _safe(lambda: session.send_message({"type": "user_message", "message": MISSION_START_MSG}))
                    # Pacing: missions declared but none updated for a while.
                    if (
                        coverage
                        and obs_counter["n"] - mission_track["last_obs"] >= 14
                        and mission_track["pace_nudges"] < 2
                    ):
                        mission_track["pace_nudges"] += 1
                        mission_track["last_obs"] = obs_counter["n"]
                        _safe(lambda: session.send_message({"type": "user_message", "message": PACE_MSG}))
                    # Feed back console/network errors the agent's view can't
                    # show — the console-net gauntlet proved it trusts a green
                    # UI over a 404 it never sees. Skip the first observation
                    # (page-load boot noise) and rate-limit.
                    if idx >= 1 and evidence_wm["sent"] < 8:
                        concerning = tap.concerning_since(evidence_wm["ts"])
                        evidence_wm["ts"] = time.time()
                        if concerning:
                            evidence_wm["sent"] += 1
                            lines = "\n".join(f"- {c}" for c in concerning[:6])
                            msg = EVIDENCE_HINT.format(lines=lines)
                            _safe(lambda: session.send_message({"type": "user_message", "message": msg}))
                    fname = f"step-{idx}.png"
                    tap.capture_to(str(shots_dir / fname))
                    latest_shot["file"] = fname
                    latest_shot["url"] = meta.get("url")
                    ing.step(
                        idx=idx, at=time.time(), kind="observation",
                        narration=_obs_narration(meta), url=meta.get("url"), screenshot=fname,
                    )
                elif kind == "policy_event":
                    text = (data.get("content") or "").strip()
                    if not text:
                        text = _describe_actions(data.get("tool_reqs") or [])
                    if text:
                        ing.step(idx=obs_counter["n"] - 1, at=time.time(), kind="action", narration=text[:400])
                elif kind == "error_event":
                    ing.step(idx=obs_counter["n"] - 1, at=time.time(), kind="system",
                             narration=f"Agent error: {str(data.get('error'))[:200]}")
        except Exception as exc:  # stream drop is non-fatal; completion loop continues
            ing.step(idx=obs_counter["n"] - 1, at=time.time(), kind="system",
                     narration=f"Live stream ended: {str(exc)[:150]}")

    streamer = threading.Thread(target=pump_stream, name="h-stream", daemon=True)
    streamer.start()

    # Sessions blip through 'idle' at startup; wait_for_completion treats idle
    # as settled and returns with no answer. Re-arm until a real end: an answer,
    # a terminal status, or an owner stop.
    TERMINAL = {"completed", "failed", "timed_out", "interrupted"}
    status, outcome, answer = "", None, None
    corrected = False
    deadline = time.time() + time_budget_s + 120
    while time.time() < deadline:
        result = session.wait_for_completion(tools=[report_finding, mission_update])
        status = str(getattr(result, "status", ""))
        outcome = getattr(result, "outcome", None)
        answer = getattr(result, "answer", None)
        if (
            answer
            and not corrected
            and not stopping.is_set()
            and status not in TERMINAL  # sessions end idle — still messageable
            and _ISSUE_HINT.search(str(answer))
            and findings_count["n"] < max(1, _issues_listed(str(answer)))
        ):
            corrected = True
            print(
                f"[runner] answer lists {_issues_listed(str(answer))} issues but "
                f"{findings_count['n']} filed — corrective round",
                file=sys.stderr, flush=True,
            )
            _safe(lambda: session.send_message({"type": "user_message", "message": CORRECTIVE_MSG}))
            answer = None
            time.sleep(2)
            continue
        if answer or status in TERMINAL or stopping.is_set():
            break
        time.sleep(2)  # spurious idle settle — re-arm the tool loop
    streamer.join(timeout=5)
    verdict = answer if isinstance(answer, str) else json.dumps(answer) if answer else None
    if not coverage and verdict:  # tool unused but missions narrated in prose
        parsed = _coverage_from_verdict(verdict)
        if parsed:
            coverage[:] = parsed
            ing.patch(coverage=json.dumps(coverage))
    _safe(session.cancel)  # idle sessions hold concurrency slots — always free

    final_status = "stopped" if stopping.is_set() else (
        "completed" if status in ("completed", "idle") else "failed"
    )
    ing.step(idx=obs_counter["n"] - 1, at=time.time(), kind="answer",
             narration="Run finished — report ready" if final_status != "failed" else f"Run ended: {status}")
    ing.patch(
        status=final_status,
        outcome=str(outcome) if outcome else None,
        verdict=verdict,
        finished_at=time.time(),
        error=None if final_status != "failed" else f"H session ended in {status}",
    )


def _obs_narration(meta: dict) -> str:
    title = (meta.get("title") or "").strip()
    url = meta.get("url") or ""
    host_path = re.sub(r"^https?://", "", url)[:80]
    return f"Looking at {title or host_path}" if (title or host_path) else "Observing page"


def _describe_actions(tool_reqs: list) -> str:
    out = []
    for t in tool_reqs[:3]:
        name = t.get("tool_name", "action") if isinstance(t, dict) else str(t)
        args = t.get("args", {}) if isinstance(t, dict) else {}
        brief = ", ".join(f"{k}={str(v)[:40]}" for k, v in list(args.items())[:2])
        out.append(f"{name}({brief})" if brief else name)
    return " · ".join(out)


def _download(url: str, dest: Path, api_key: str) -> None:
    # Presigned S3 URLs reject extra Authorization headers; platform URLs
    # require the API key. Try bare first, fall back to Bearer.
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            dest.write_bytes(r.read())
            return
    except Exception:
        pass
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        dest.write_bytes(r.read())


def _safe(fn) -> None:
    try:
        fn()
    except Exception:
        pass


if __name__ == "__main__":
    main()
