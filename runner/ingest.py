"""Batched HTTP client for the dashboard's ingest endpoint.

Queues steps/events/findings/run-patches from any thread and flushes them to
POST /api/runs/<id>/ingest about once a second. The ingest response is the
control channel back: {stop, nudge}.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from typing import Callable


class IngestClient:
    def __init__(self, api_base: str, run_id: str) -> None:
        self.url = f"{api_base}/api/runs/{run_id}/ingest"
        self.get_url = f"{api_base}/api/runs/{run_id}"
        self._lock = threading.Lock()
        self._steps: list[dict] = []
        self._events: list[dict] = []
        self._findings: list[dict] = []
        self._patch: dict = {}
        self._stop_flag = threading.Event()
        self.on_stop: Callable[[], None] | None = None
        self.on_nudge: Callable[[str], None] | None = None
        self._thread = threading.Thread(target=self._pump, name="ingest", daemon=True)

    # ── producers (any thread) ─────────────────────────────────────────────
    def step(self, **s) -> None:
        with self._lock:
            self._steps.append(s)

    def event(self, e: dict) -> None:
        with self._lock:
            self._events.append({"at": e["at"], "kind": e["kind"], "payload": e.get("payload", {})})

    def finding(self, f: dict) -> None:
        with self._lock:
            self._findings.append(f)

    def patch(self, **fields) -> None:
        with self._lock:
            self._patch.update(fields)

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop_flag.set()
        self._thread.join(timeout=10)
        self._flush()  # final drain

    def fetch_config(self) -> dict:
        with urllib.request.urlopen(self.get_url, timeout=10) as r:
            return json.loads(r.read())["run"]

    # ── internals ──────────────────────────────────────────────────────────
    def _pump(self) -> None:
        while not self._stop_flag.is_set():
            time.sleep(1.0)
            self._flush()

    def _flush(self) -> None:
        with self._lock:
            body = {}
            if self._patch:
                body["run_patch"] = dict(self._patch)
                self._patch.clear()
            if self._steps:
                body["steps"] = self._steps[:]
                self._steps.clear()
            if self._events:
                body["events"] = self._events[:200]
                del self._events[:200]
            if self._findings:
                body["findings"] = self._findings[:]
                self._findings.clear()
        # Always POST (even empty) so the control channel stays live.
        try:
            req = urllib.request.Request(
                self.url,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                ctrl = json.loads(r.read())
        except Exception:
            return  # dashboard briefly down — keep queuing, retry next tick
        if ctrl.get("nudge") and self.on_nudge:
            try:
                self.on_nudge(ctrl["nudge"])
            except Exception:
                pass
        if ctrl.get("stop") and self.on_stop:
            try:
                self.on_stop()
            except Exception:
                pass
