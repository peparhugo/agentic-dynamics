"""Watchstation v0 — browser-free contract and deterministic projection tests.

Pure projection behavior is exercised through the real ``watchstation.js`` module using
Node's CommonJS export (no DOM needed). The static guards keep the served page wiring and
the read-only boundary locked; the browser keyboard/focus checks live in
``tests/test_control_room_watchstation_ui.py``.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "apps" / "control_room" / "static"
NODE = shutil.which("node")

GLANCE = {
    "control_epoch": 42,
    "source": "control_room:/api/glance",
    "observed_at": "2026-12-15T12:00:00Z",
    "system": {
        "browser": {"state": "up", "age_seconds": 0},
        "control": {"state": "up", "age_seconds": 0},
        "workers": {"state": "up", "age_seconds": 4},
        "projections": {"state": "up", "age_seconds": 4},
    },
    "trust": {
        "epoch": 42,
        "worst_age": 4,
        "projection_state": "current",
        "degraded_count": 0,
        "stale_count": 0,
        "partial_count": 0,
        "unknown_count": 0,
    },
    "run_counts": {"running": 1, "queued": 0, "failed": 0, "live": 1},
    "health_detail": {"workers": "0 unhealthy", "projections": "current · lag 0 · age 4s"},
    "run_sample": [
        {
            "session.identity": "run-a",
            "lifecycle.state": "awaiting_approval",
            "candidate_sha": "a" * 40,
        }
    ],
}
STALE_GLANCE = {
    **GLANCE,
    "trust": {**GLANCE["trust"], "projection_state": "stale", "stale_count": 1},
    "health_detail": {"workers": "0 unhealthy", "projections": "stale · lag 1 · age 900s"},
}
UNKNOWN_GLANCE = {
    **GLANCE,
    "system": {**GLANCE["system"], "control": {"state": "down", "age_seconds": 0}},
    "trust": {**GLANCE["trust"], "projection_state": "unknown", "unknown_count": 1},
}
OPS_A = {
    "decisions": [
        {
            "kind": "approve",
            "action": "approve",
            "run_id": "run-a",
            "spec_name": "flow",
            "gate_id": "gate-1",
            "candidate_sha": "a" * 40,
            "candidate": "a" * 40,
        }
    ]
}
OPS_B = {
    "decisions": [
        {
            "kind": "approve",
            "action": "approve",
            "run_id": "run-a",
            "spec_name": "flow",
            "gate_id": "gate-1",
            "candidate_sha": "b" * 40,
            "candidate": "b" * 40,
        }
    ]
}


def _run_node(body: str, **bindings) -> dict:
    if NODE is None:
        pytest.skip("node runtime unavailable")
    prefix = "\n".join(f"const {name} = {json.dumps(value)};" for name, value in bindings.items())
    script = (
        "const w = require('./apps/control_room/static/watchstation.js');\n" + prefix + "\n" + body
    )
    proc = subprocess.run([NODE, "-e", script], cwd=ROOT, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_watchstation_static_surface_preserves_home_and_is_read_only():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "watchstation.js").read_text(encoding="utf-8")
    css = (STATIC / "style.css").read_text(encoding="utf-8")
    assert html.count('id="my-watch"') == 1
    assert html.count('id="watch-toggle"') == 1
    assert 'data-board="operations"' in html
    assert 'data-board="watch"' not in html
    assert 'id="board-operations"' in html and "hidden" not in re.search(
        r'<section id="board-operations"[^>]*>', html
    ).group(0)
    assert 'data-board="operations" aria-current="page"' in html
    assert html.index('src="/static/app.js"') < html.index('src="/static/watchstation.js"')
    assert "charts.js" not in html and "parity.js" not in html and "visuals.js" not in html
    for endpoint in ("/api/glance", "/api/events", "/api/operations", "/api/runs/"):
        assert endpoint in js, endpoint
    assert "control-room-watch-profile-v1" in js
    assert (
        'data-field = "assigned-responsibility"' in js
        or 'data-field="assigned-responsibility"' in js
    )
    assert "FRESH REVIEW" in js and "VERIFIED RECOVERY" in js and "NO DECISION OWED" in js
    assert "all clear" not in js.lower()
    assert not re.search(r"fetch\([^)]*\{[^}]*method\s*:\s*['\"](?:POST|PUT|PATCH|DELETE)", js)
    assert ".my-watch" in css and "@media (max-width: 759px)" in css
    assert ".watch-shape" in css and ":focus-visible" in css


def test_source_freshness_distinguishes_fresh_stale_and_unknown():
    result = _run_node(
        """
const fresh = w.describeSource(glance, {streamState: "open"});
const stale = w.describeSource(staleGlance, {streamState: "open"});
const unknown = w.describeSource(null, {streamState: "open"});
if (fresh.state !== "fresh" || stale.state !== "stale" || unknown.state !== "unknown") throw new Error("states");
if (!(fresh.shape !== stale.shape && stale.shape !== unknown.shape)) throw new Error("shapes");
if (fresh.label === stale.label || stale.label === unknown.label) throw new Error("labels");
console.log(JSON.stringify({fresh, stale, unknown}));
""",
        glance=GLANCE,
        staleGlance=STALE_GLANCE,
    )
    assert result["fresh"]["label"] == "SOURCE FRESH"
    assert result["stale"]["label"] == "SOURCE STALE"
    assert result["unknown"]["label"] == "SOURCE UNKNOWN"
    assert len({result[k]["shape"] for k in ("fresh", "stale", "unknown")}) == 3


def test_fresh_no_decision_stale_and_unknown_render_distinct_states():
    result = _run_node(
        """
const profile = w.defaultProfile();
const fresh = w.projectWatch({glance, operations: {decisions: []}, profile, streamState: "open", now: 1});
const pending = w.projectWatch({glance, operations: ops, profile, streamState: "open", now: 2});
const stale = w.projectWatch({glance: staleGlance, operations: {decisions: []}, profile, streamState: "open", now: 3, previous: pending});
const unknown = w.projectWatch({glance: unknownGlance, operations: {decisions: []}, profile, streamState: "open", now: 4, previous: pending});
if (fresh.verdict.state !== "none" || pending.verdict.state !== "pending") throw new Error("basic verdicts");
if (stale.verdict.state !== "stale" || unknown.verdict.state !== "unknown") throw new Error("uncertain verdicts");
if (!stale.decisions.every(d => d.unconfirmed) || stale.decisions.length !== 1) throw new Error("stale preservation");
if (!unknown.decisions.every(d => d.unconfirmed)) throw new Error("unknown preservation");
console.log(JSON.stringify({fresh, pending, stale, unknown}));
""",
        glance=GLANCE,
        staleGlance=STALE_GLANCE,
        unknownGlance=UNKNOWN_GLANCE,
        ops=OPS_A,
    )
    assert result["fresh"]["source"]["state"] == "fresh"
    assert result["fresh"]["verdict"]["label"] == "NO DECISION OWED"
    assert result["pending"]["verdict"]["label"] == "1 DECISION WAITING"
    assert result["stale"]["verdict"]["shape"] == "!"
    assert result["unknown"]["verdict"]["shape"] == "?"
    assert result["stale"]["verdict"]["label"] != result["fresh"]["verdict"]["label"]


def test_duplicate_snapshots_keep_identity_and_do_not_reannounce():
    result = _run_node(
        """
const profile = w.defaultProfile();
const first = w.projectWatch({glance, operations: ops, profile, streamState: "open", now: 1000});
const second = w.projectWatch({glance, operations: ops, profile, streamState: "open", now: 2000, previous: first});
const third = w.projectWatch({glance, operations: ops, profile, streamState: "open", now: 3000, previous: second});
const a = first.decisions[0], b = second.decisions[0], c = third.decisions[0];
if (a.key !== b.key || b.key !== c.key) throw new Error("key drift");
if (a.is_new || b.is_new || c.is_new) throw new Error("baseline/duplicate marked new");
if (a.first_seen !== b.first_seen || b.first_seen !== c.first_seen) throw new Error("first_seen drift");
if (second.updates.length !== 0 || third.updates.length !== 0) throw new Error("duplicate update");
console.log(JSON.stringify({first, second, third}));
""",
        glance=GLANCE,
        ops=OPS_A,
    )
    assert result["second"]["updates"] == []
    assert result["third"]["updates"] == []


def test_changed_candidate_is_a_fresh_review_not_a_reused_item():
    result = _run_node(
        """
const profile = w.defaultProfile();
const first = w.projectWatch({glance, operations: opsA, profile, streamState: "open", now: 1000});
const second = w.projectWatch({glance, operations: opsB, profile, streamState: "open", now: 2000, previous: first});
const old = first.decisions[0], next = second.decisions[0];
if (old.key === next.key) throw new Error("candidate change reused key");
if (!next.fresh_review || !next.candidate_changed) throw new Error("not a fresh review");
if (next.previous_candidate_sha !== old.candidate_sha) throw new Error("previous candidate");
if (!second.removed.some(item => item.key === old.key && item.replaced === true)) throw new Error("old not replaced");
if (second.recoveryCandidates.length !== 0) throw new Error("replacement treated as recovery");
if (!second.updates.some(u => u.kind === "candidate_replaced")) throw new Error("no candidate update");
const third = w.projectWatch({glance, operations: opsB, profile, streamState: "open", now: 3000, previous: second});
if (third.updates.filter(u => u.kind === "candidate_replaced").length !== 1) throw new Error("duplicate candidate update");
console.log(JSON.stringify({first, second, third}));
""",
        glance=GLANCE,
        opsA=OPS_A,
        opsB=OPS_B,
    )
    assert result["second"]["decisions"][0]["fresh_review"] is True
    assert result["second"]["decisions"][0]["candidate_sha"] == "b" * 40
    assert result["second"]["decisions"][0]["profile_scope_match"] == ""


def test_profile_persistence_and_unassigned_work_are_separate():
    result = _run_node(
        """
const mem = {};
const storage = {
  getItem(key) { return Object.prototype.hasOwnProperty.call(mem, key) ? mem[key] : null; },
  setItem(key, value) { mem[key] = String(value); },
};
const saved = w.saveProfile(storage, {
  responsibilities: " flow \\n release owner \\nflow ",
  watched_scope: ["run-a"],
  display: { compact: true, show_updates: false },
  protected_focus: true,
});
const loaded = w.loadProfile(storage);
if (!saved) throw new Error("save failed");
if (loaded.responsibilities.join("|") !== "flow|release owner") throw new Error("responsibilities");
if (loaded.watched_scope.join("|") !== "run-a") throw new Error("scope");
if (!loaded.display.compact || loaded.display.show_updates || !loaded.protected_focus) throw new Error("display");
const item = w.normalizeDecision(opsA.decisions[0], loaded);
if (item.assigned_to !== null) throw new Error("inferred owner");
if (!item.assigned_label.includes("unassigned")) throw new Error("unassigned label");
if (item.urgency !== "unknown" || !item.urgency_label.includes("not rated")) throw new Error("urgency");
if (item.legal_action !== "approve") throw new Error("legal action");
if (!["run-a", "flow"].includes(item.profile_scope_match)) throw new Error("profile match " + item.profile_scope_match);
if (!item.profile_scope_label.includes("not assignment")) throw new Error("scope as assignment");
mem[w.PROFILE_KEY] = "{bad json";
const fallback = w.loadProfile(storage);
if (fallback.protected_focus !== false || fallback.watched_scope.length !== 0) throw new Error("malformed fallback");
console.log(JSON.stringify({loaded, item, fallback, mem}));
""",
        opsA=OPS_A,
    )
    assert result["item"]["assigned_to"] is None
    assert result["item"]["legal_action"] == "approve"
    assert result["loaded"]["protected_focus"] is True
    assert set(result["mem"]) == {"control-room-watch-profile-v1"}


def test_verified_recovery_requires_source_evidence_and_never_accepts_queued_retry():
    result = _run_node(
        """
const item = {run_id: "run-a", candidate_sha: "a".repeat(40)};
const verified = w.recoveryFromRunDetail({
  run: {run_id: "run-a", state: "published", candidate_sha: "a".repeat(40)},
  evidence: {measured: "independent tests passed", narration: "done", receipt: "recorded"},
}, item);
const queued = w.recoveryFromRunDetail({
  run: {run_id: "run-a", state: "queued", candidate_sha: "a".repeat(40)},
  evidence: {measured: "independent tests passed", narration: "recovered"},
}, item);
const retry = w.recoveryFromRunDetail({
  run: {run_id: "run-a", state: "retry_3", candidate_sha: "a".repeat(40)},
  evidence: {measured: "independent tests passed", narration: "recovered"},
}, item);
const narrationOnly = w.recoveryFromRunDetail({
  run: {run_id: "run-a", state: "published", candidate_sha: "a".repeat(40)},
  evidence: {measured: "test result unknown", narration: "recovered"},
}, item);
const mismatch = w.recoveryFromRunDetail({
  run: {run_id: "run-a", state: "published", candidate_sha: "b".repeat(40)},
  evidence: {measured: "independent tests passed"},
}, item);
const unknown = w.recoveryFromRunDetail({error: "run not found"}, item);
if (!verified.verified || verified.kind !== "verified_recovery") throw new Error("verified path");
for (const bad of [queued, retry, narrationOnly, mismatch, unknown]) {
  if (bad.verified || bad.kind !== "unverified_removal") throw new Error("false recovery: " + JSON.stringify(bad));
}
if (queued.label === verified.label) throw new Error("same label");
console.log(JSON.stringify({verified, queued, retry, narrationOnly, mismatch, unknown}));
"""
    )
    assert result["verified"]["label"] == "VERIFIED RECOVERY"
    assert result["queued"]["text"].lower().find("queued retry is not recovery") >= 0
    assert "NOT A VERIFIED RECOVERY" in result["retry"]["label"]
