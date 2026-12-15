"""Phase-stall watchdog and transcript activity detection.

Extracted from :mod:`agentic_dynamics.runtime.workflow_runner` so the stall monitor
and its event vocabulary have one focused owner. Public names are re-exported from
``workflow_runner`` for existing callers and tests.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PHASE_WATCHDOG_ENV = "FINOPS_PHASE_WATCHDOG_MIN"
PHASE_WATCHDOG_DEFAULT_MIN = 20.0


def _resolve_activity_db() -> Path | None:
    """The per-attempt opencode store for child-session liveness, or None (never the host store).

    The fleet cell sets ``XDG_DATA_HOME`` into its own ``/state`` namespace (spawn_wrapper's
    STATE_ENV_KEYS) — that store is the cell's alone, so its newest message/part across all
    sessions is legitimate phase activity. Without an explicit XDG_DATA_HOME (an in-process
    run against the operator's shared store) the probe is DISABLED: an unrelated session's
    writes must never keep a stalled phase alive.
    """
    base = os.environ.get("XDG_DATA_HOME", "").strip()
    if not base:
        return None
    return Path(base).expanduser() / "opencode" / "opencode.db"


class PhaseWatchdog:
    """Stall monitor for one agent phase (cap_runner_hardening p1).

    The agent's steps land in ``<workdir>/.instrument/session.jsonl`` — the adapters append
    each event line to that file LIVE while the seam is present, so the file's mtime IS the
    last-step time. The monitor polls that age — NOT wall time — so a phase that keeps
    producing steps never fires no matter how long it runs, while an agent whose last step
    is stale past the threshold is SIGTERM'd (via the ``kill`` handle the adapter registered
    in the seam) and the phase fails with reason ``STALLED`` plus the evidence (last-step
    timestamp, stale age, transcript tail).

    Threshold: ``FINOPS_PHASE_WATCHDOG_MIN`` env / CLI ``--phase-watchdog-min``, default 20
    minutes (the measured stalls were 45-65 min; no legit step gap observed beyond ~10 min).
    A threshold <= 0 disables the watchdog — agent phases then run unwrapped, byte-identical
    to the pre-hardening runner. Non-agent phases never construct one (test phases run
    in-process via ``test_runner``).

    The monitor is cheap: each poll reads only the bytes appended to the transcript since the
    previous poll (a few lines), so it adds no meaningful overhead to a compliant phase.

    CHILD-SESSION COVERAGE (2026-09-22, the delegation false positive): the adapter's
    transcript carries only the TOP-LEVEL session's events, so a phase whose agent blocks on
    delegated subagents (the roster's ``explore``/specialist children — normal since the agent
    layer landed) looked STALLED while its children streamed tokens: L33's execute was
    SIGTERM'd at exactly 20.0 min with three child sessions actively working. When the
    per-attempt state namespace is EXPLICIT (``XDG_DATA_HOME`` points into the cell's
    ``/state`` — the fleet's own isolation), the monitor ALSO probes that namespace's opencode
    SQLite store for the newest message/part update ACROSS ALL SESSIONS: real child activity
    advances the stall clock; a genuinely hung tree (no new rows anywhere) still fires. The
    probe is deliberately DISABLED when ``XDG_DATA_HOME`` is unset (an in-process run on a
    shared store must never be kept alive by an unrelated session), and every probe failure is
    a no-op — the transcript remains the primary clock.

    Adversarial note (cap_runner_hardening p5): the stall clock advances ONLY on MEANINGFUL
    step events — a valid session event line whose ``type`` is in :data:`_MEANINGFUL_EVENT_TYPES`
    (the vocabulary the adapters emit: step_start/step_finish/text/reasoning/tool_use/…). A
    junk heartbeat — a non-JSON line or a dict without a recognized event type — touches the
    file but does NOT reset the clock, so an agent that writes keep-alive garbage without real
    progress is still SIGTERM'd. Accepted limitation: a heartbeat forged to LOOK like a real
    event (``{"type":"step_start"}``) cannot be distinguished from a genuine one — the
    transcript is the model's own output channel, and the measured disease was total silence.
    """

    def __init__(
        self,
        workdir: str | Path,
        threshold_min: float,
        *,
        poll_interval_s: float | None = None,
        activity_db: str | Path | None = None,
    ) -> None:
        self.workdir = Path(workdir)
        self.threshold_min = float(threshold_min)
        #: the child-session liveness source: the per-attempt namespace's opencode SQLite
        #: store. Explicit path wins; otherwise resolved ONLY from an explicit XDG_DATA_HOME
        #: (the fleet cell's /state mount) — never from the shared host store.
        self.activity_db = Path(activity_db) if activity_db else _resolve_activity_db()
        self.threshold_s = self.threshold_min * 60.0
        if self.threshold_s <= 0:
            raise ValueError("phase watchdog threshold must be > 0")
        #: the transcript the phase's agent writes its steps to (run_workflow passes the same
        #: path as ``transcript_path`` so the adapter writes exactly the file being watched)
        self.transcript = self.workdir / ".instrument" / "session.jsonl"
        #: adaptive poll interval: short enough to catch small test thresholds promptly, long
        #: enough to be negligible in production (<= 10s for the default 20-min threshold)
        self.poll_interval_s = poll_interval_s or max(0.25, min(self.threshold_s / 8.0, 10.0))
        #: the shared kill seam — ``stream_subprocess`` populates ``["kill"]`` the moment the
        #: agent process spawns, so this monitor can SIGTERM a process it never spawned
        self.seam: dict[str, Any] = {"kill": None, "killed": False}
        self._start = time.time()
        #: the stall clock — the last time a MEANINGFUL step event landed (not the file mtime):
        #: a junk heartbeat must not reset it (adversarial p5). The transcript is re-read only
        #: from the last offset, so the poll stays cheap as the file grows.
        self._last_activity = self._start
        self._last_offset = 0
        self._last_size = 0

    def _poll_transcript(self) -> None:
        """Read newly-appended transcript lines and advance the stall clock for meaningful steps.

        Only bytes added since the last poll are read (a cheap incremental tail); a truncated
        file (the adapter's end-of-phase rewrite) resets the offset so the rescan starts clean.
        """
        try:
            size = self.transcript.stat().st_size
        except OSError:
            return
        if size < self._last_size:  # truncated — the adapter's final write_text; rescan from top
            self._last_offset = 0
        self._last_size = size
        if size <= self._last_offset:
            return
        with open(self.transcript, "rb") as fh:
            fh.seek(self._last_offset)
            new = fh.read()
        if new.endswith(b"\n"):
            complete = new[:-1].split(b"\n") if len(new) > 1 else []
            self._last_offset = size
        else:
            # keep a possibly-partial trailing line for the next poll
            pieces = new.split(b"\n")
            complete = pieces[:-1] if len(pieces) > 1 else []
            self._last_offset = size - len(pieces[-1])
        for line in complete:
            if _is_meaningful_step_event(line):
                self._last_activity = time.time()

    def _last_step_age(self) -> float:
        """Seconds since the transcript's last MEANINGFUL step event (phase start if none yet)."""
        return time.time() - self._last_activity

    def _last_step_at_iso(self) -> str:
        return datetime.fromtimestamp(self._last_activity, timezone.utc).isoformat()

    def _transcript_tail(self, max_lines: int = 5, max_chars: int = 400) -> str:
        try:
            lines = self.transcript.read_text().splitlines()
        except OSError:
            return ""
        tail = "\n".join(lines[-max_lines:])
        if len(tail) > max_chars:
            tail = tail[-max_chars:]
        return tail or "(no transcript yet)"

    def _poll_activity_probe(self) -> None:
        """Advance the stall clock on ANY session's newest message/part update (child work).

        Read-only, fail-open: a missing/unreadable store is a no-op (the transcript clock
        stands). Timestamps are epoch milliseconds in the store; the newest across the
        ``message`` and ``part`` tables is the phase tree's last real activity.
        """
        if self.activity_db is None:
            return
        if not self.activity_db.is_file():
            return
        try:
            import sqlite3

            con = sqlite3.connect(f"file:{self.activity_db}?mode=ro", uri=True, timeout=1.0)
            try:
                newest = 0.0
                for table in ("message", "part"):
                    row = con.execute(f"select max(time_updated) from {table}").fetchone()
                    value = float(row[0]) if row and row[0] is not None else 0.0
                    newest = max(newest, value)
            finally:
                con.close()
        except Exception:  # noqa: BLE001 — an unreadable store never fabricates activity
            return
        if newest <= 0:
            return
        seconds = newest / 1000.0 if newest > 1e11 else newest
        if seconds > self._last_activity:
            self._last_activity = seconds

    def check_stall(self) -> dict[str, Any] | None:
        """Return the STALLED evidence when no MEANINGFUL step has landed past the threshold."""
        self._poll_transcript()
        self._poll_activity_probe()
        age = self._last_step_age()
        if age < self.threshold_s:
            return None
        return {
            "reason": "STALLED",
            "last_step_at": self._last_step_at_iso(),
            "stale_age_s": round(age, 1),
            "stale_min": round(age / 60.0, 1),
            "threshold_min": self.threshold_min,
            "transcript_tail": self._transcript_tail(),
        }

    def kill_agent(self) -> None:
        """SIGTERM the stalled agent via the seam the adapter registered (best-effort)."""
        self.seam["killed"] = True
        kill = self.seam.get("kill")
        if kill is not None:
            with contextlib.suppress(Exception):  # the agent may have already exited
                kill()


#: The session-event vocabulary the adapters write to the transcript. ONLY a line whose
#: ``type`` is in this set counts as a meaningful step for the stall clock (adversarial p5):
#: a real session emits step boundaries + the events of each step, so continuous work keeps
#: the watchdog alive; a junk heartbeat line does not. Kept generous so a legitimate long tool
#: call (whose ``tool_use``/``text``/``reasoning`` events keep landing) never looks stalled.
_MEANINGFUL_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "step_start",
        "step_finish",
        "message",
        "text",
        "reasoning",
        "tool_use",
        "tool",
        "file",
        "add",
        "snapshot",
    }
)


def _is_meaningful_step_event(line: bytes) -> bool:
    """True when ``line`` parses as a session event with a recognized ``type``."""
    try:
        event = json.loads(line)
    except (ValueError, TypeError):
        return False
    if not isinstance(event, dict):
        return False
    kind = event.get("type")
    return isinstance(kind, str) and kind in _MEANINGFUL_EVENT_TYPES


def _resolve_watchdog_min(cli_value: float | None) -> float:
    """Resolve the phase-watchdog threshold: explicit arg > env > default (cap p1 hard rule 5)."""
    if cli_value is not None:
        return float(cli_value)
    raw = os.environ.get(PHASE_WATCHDOG_ENV, "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return PHASE_WATCHDOG_DEFAULT_MIN
