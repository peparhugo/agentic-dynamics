"""Watchstation v0 — focused browser checks for the in-app My Watch HUD.

Uses the real served Control Room shell with deterministic API routes and a tiny fake
EventSource so snapshots/transitions/reconnects can be driven without touching live
services. Skipped where Playwright or Chromium is unavailable.
"""

from __future__ import annotations

import copy
import json
from urllib.parse import urlparse

import pytest

pytest.importorskip("playwright.sync_api")

from scripts import verify_control_room_rendering as gate  # noqa: E402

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
    "attention": {
        "decision": {
            "state": "none",
            "target": "none",
            "kind": "none",
            "epoch": 42,
            "authority": "none",
            "eligibility": "none",
        },
        "risk": {"identity": "none", "state": "all-clear", "action": "none"},
        "next": {"identity": "none", "state": "clear", "action": "none"},
        "items": [],
    },
    "run_counts": {"running": 1, "queued": 0, "failed": 0, "live": 1},
    "run_sample": [],
    "cost": {},
    "health_detail": {"workers": "0 unhealthy", "projections": "current · lag 0 · age 4s"},
    "composition": {},
}
STALE_GLANCE = {
    **GLANCE,
    "trust": {**GLANCE["trust"], "projection_state": "stale", "stale_count": 1},
    "health_detail": {"workers": "0 unhealthy", "projections": "stale · lag 1 · age 900s"},
}
RUN_A_DETAIL = {
    "schema": "control-room-run-detail/v1",
    "run": {
        "run_id": "run-a",
        "spec_name": "flow",
        "state": "awaiting_approval",
        "candidate_sha": "a" * 40,
        "model": "m",
        "ledger_path": "",
    },
    "attempts": [],
    "gates": [],
    "approvals": [],
    "commands": [],
    "cost": {"provenance": "unknown"},
    "evidence": {
        "measured": "independent tests passed",
        "narration": "agent claims success",
        "receipt": "missing",
    },
    "recorded": {"ledger_path": None, "present": False},
    "delivered_knowledge": {
        "state": "absent",
        "reason": "no ledger recorded",
        "use": "not_established",
        "phases": [],
    },
    "prepared": {"state": "absent", "reason": "no ledger recorded", "phases": []},
    "timings": [],
    "logs": {"state": "unbound"},
}


def _decision(run_id: str, candidate: str, action: str = "approve", spec: str = "flow") -> dict:
    return {
        "kind": action,
        "action": action,
        "run_id": run_id,
        "spec_name": spec,
        "gate_id": "gate-1",
        "candidate_sha": candidate,
        "candidate": candidate,
    }


def _operations(decisions: list[dict]) -> dict:
    return {
        "schema": "control-room-operations/v1",
        "source": {
            "packet_schema": "control-status/v1",
            "control_epoch": 42,
            "repo_head_sha": "b" * 40,
        },
        "attention": decisions,
        "decisions": decisions,
        "summary": {
            "active_runs": {"state": "recorded", "value": 1, "reason": ""},
            "decisions_owed": {"state": "recorded", "value": len(decisions), "reason": ""},
            "failed_run_count": {"state": "recorded", "value": 0, "reason": ""},
            "promotable_runs": {"state": "recorded", "value": 0, "reason": ""},
        },
        "active_runs": [],
        "promotable_runs": [],
        "unhealthy_workers": [],
        "worker_health": {"state": "recorded", "count": 0, "workers": [], "reason": ""},
        "state_screens": [],
        "projection_lag": {},
        "safe_actions": [
            {
                "action": row["action"],
                "run_id": row["run_id"],
                "gate_id": row["gate_id"],
                "candidate_sha": row["candidate_sha"],
            }
            for row in decisions
        ],
        "degraded": [],
    }


FAKE_EVENT_SOURCE = r"""
(() => {
  window.__eventSources = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = {};
      this.readyState = 1;
      this.closed = false;
      this.onopen = null;
      this.onerror = null;
      this.onmessage = null;
      window.__eventSources.push(this);
    }
    addEventListener(type, fn) {
      (this.listeners[type] || (this.listeners[type] = [])).push(fn);
    }
    removeEventListener(type, fn) {
      this.listeners[type] = (this.listeners[type] || []).filter((item) => item !== fn);
    }
    close() {
      this.readyState = 2;
      this.closed = true;
    }
    emit(type, payload) {
      const event = { data: JSON.stringify(payload) };
      for (const fn of this.listeners[type] || []) fn(event);
      if (type === "message" && this.onmessage) this.onmessage(event);
    }
  }
  FakeEventSource.CLOSED = 2;
  FakeEventSource.OPEN = 1;
  FakeEventSource.CONNECTING = 0;
  window.EventSource = FakeEventSource;
})();
"""


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as playwright:
            instance = playwright.chromium.launch(args=["--no-sandbox"])
            yield instance
            instance.close()
    except Exception as exc:  # pragma: no cover - host-specific browser availability
        pytest.skip(f"chromium unavailable: {exc}")


@pytest.fixture(scope="module")
def base_url():
    url, httpd = gate.serve_app()
    yield url
    if httpd is not None:
        httpd.shutdown()


def _new_page(browser, base_url: str, state: dict):
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        reduced_motion="reduce",
    )
    context.add_init_script(FAKE_EVENT_SOURCE)
    page = context.new_page()
    errors: list[str] = []
    page.on(
        "console", lambda message: errors.append(message.text) if message.type == "error" else None
    )
    page.on("pageerror", lambda error: errors.append(str(error)))
    records: list[dict[str, str]] = []
    base_router = gate._boards_router(records)

    def router(route):
        path = urlparse(route.request.url).path
        if path == "/api/glance":
            route.fulfill(
                status=200, content_type="application/json", body=json.dumps(state["glance"])
            )
        elif path == "/api/operations":
            route.fulfill(
                status=200, content_type="application/json", body=json.dumps(state["operations"])
            )
        elif path.startswith("/api/runs/"):
            run_id = path.rsplit("/", 1)[-1]
            detail = state["runs"].get(run_id)
            if detail is None:
                route.fulfill(
                    status=404,
                    content_type="application/json",
                    body=json.dumps({"error": "run not found", "run_id": run_id}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(detail))
        else:
            base_router(route)

    page.route("**/api/**", router)
    page.goto(base_url, wait_until="domcontentloaded")
    page.wait_for_function("Boolean(window.ControlRoomWatch)")
    return context, page, errors, state


def _emit(page, event: str, payload: dict) -> None:
    page.evaluate(
        """([eventName, payload]) => {
            const live = (window.__eventSources || []).filter((source) => source.url === "/api/events" && !source.closed);
            const source = live[live.length - 1];
            if (!source) throw new Error("no open /api/events source");
            source.emit(eventName, payload);
        }""",
        [event, payload],
    )


def test_my_watch_candidate_evidence_focus_and_profile(browser, base_url):
    state = {
        "glance": copy.deepcopy(GLANCE),
        "operations": _operations([_decision("run-a", "a" * 40)]),
        "runs": {"run-a": copy.deepcopy(RUN_A_DETAIL)},
    }
    context, page, errors, state = _new_page(browser, base_url, state)
    try:
        assert page.locator("#my-watch").is_hidden()
        page.click("#watch-toggle")
        page.wait_for_selector("#my-watch-decisions [data-decision-key]")
        assert page.evaluate("document.activeElement.id") == "my-watch-close"
        page.wait_for_selector('#my-watch-source[data-source-state="fresh"]')

        _emit(page, "snapshot", {"control_epoch": 42, "glance": state["glance"]})
        _emit(page, "replay_complete", {"control_epoch": 42})
        page.wait_for_selector('#my-watch-verdict[data-verdict="pending"]')
        assert page.locator("#my-watch-verdict-label").inner_text() == "1 DECISION WAITING"

        item = page.locator("#my-watch-decisions [data-decision-key]").first
        assert item.get_attribute("data-candidate-sha") == "a" * 40
        assert item.locator('[data-field="legal-action"]').inner_text() == "Legal action: approve"
        assert "unassigned" in item.locator('[data-field="assigned-responsibility"]').inner_text()
        assert (
            item.locator('[data-field="assigned-responsibility"]').get_attribute(
                "data-assigned-state"
            )
            == "unknown"
        )
        assert "not rated" in item.locator('[data-field="urgency"]').inner_text()
        assert item.locator('[data-field="urgency"]').get_attribute("data-urgency") == "unknown"
        assert item.get_attribute("data-is-new") == "false"
        first_seen = item.get_attribute("data-first-seen")

        # Duplicate snapshot / same-epoch health update do not re-present the decision as new.
        _emit(page, "snapshot", {"control_epoch": 42, "glance": state["glance"]})
        page.wait_for_timeout(60)
        assert page.locator("#my-watch-decisions [data-decision-key]").count() == 1
        assert (
            page.locator("#my-watch-decisions [data-decision-key]").first.get_attribute(
                "data-first-seen"
            )
            == first_seen
        )

        # A reconnect resynchronizes from a fresh snapshot without making the old decision new.
        page.evaluate(
            """() => {
                const live = (window.__eventSources || []).filter((source) => source.url === "/api/events" && !source.closed);
                const source = live[live.length - 1];
                if (!source || typeof source.onerror !== "function") throw new Error("no watch source");
                source.onerror();
            }"""
        )
        page.wait_for_selector('#my-watch-source[data-source-state="stale"]')
        _emit(page, "snapshot", {"control_epoch": 42, "glance": state["glance"]})
        page.wait_for_selector('#my-watch-source[data-source-state="fresh"]')
        assert page.locator("#my-watch-decisions [data-decision-key]").count() == 1
        assert (
            page.locator("#my-watch-decisions [data-decision-key]").first.get_attribute(
                "data-is-new"
            )
            == "false"
        )
        assert (
            page.locator("#my-watch-decisions [data-decision-key]").first.get_attribute(
                "data-first-seen"
            )
            == first_seen
        )

        health_glance = copy.deepcopy(state["glance"])
        health_glance["system"]["workers"] = {"state": "degraded", "age_seconds": 4}
        health_glance["health_detail"]["workers"] = "1 unhealthy"
        _emit(page, "transition", {"control_epoch": 42, "kind": "health", "glance": health_glance})
        page.wait_for_function(
            "document.querySelector('#my-watch-health-summary').textContent.includes('workers degraded')"
        )
        assert page.locator("#my-watch-verdict").get_attribute("data-verdict") == "pending"
        assert (
            page.locator("#my-watch-decisions [data-decision-key]").first.get_attribute(
                "data-is-new"
            )
            == "false"
        )

        # Candidate replacement is a fresh review for the new exact candidate.
        state["operations"] = _operations([_decision("run-a", "b" * 40)])
        state["runs"]["run-a"]["run"]["candidate_sha"] = "b" * 40
        state["glance"] = {
            **copy.deepcopy(GLANCE),
            "control_epoch": 43,
            "trust": {**GLANCE["trust"], "epoch": 43},
        }
        _emit(page, "transition", {"control_epoch": 43, "kind": "epoch", "glance": state["glance"]})
        page.wait_for_selector(f'#my-watch-decisions [data-candidate-sha="{"b" * 40}"]')
        fresh_item = page.locator(f'#my-watch-decisions [data-candidate-sha="{"b" * 40}"]')
        assert fresh_item.get_attribute("data-fresh-review") == "true"
        assert "FRESH REVIEW" in fresh_item.locator(".watch-badge").inner_text()
        assert page.locator(f'#my-watch-decisions [data-candidate-sha="{"a" * 40}"]').count() == 0
        assert page.locator('[data-update-kind="candidate_replaced"]').count() == 1

        # Exact evidence drill-down, Escape back, Escape dismiss, focus returns to launching control.
        fresh_item.locator("button").click()
        page.wait_for_selector('[data-field="evidence-candidate"]')
        assert page.locator('[data-field="evidence-candidate"]').inner_text() == "b" * 40
        assert (
            page.locator('[data-field="evidence-measured"]').inner_text()
            == "independent tests passed"
        )
        assert page.locator('[data-field="evidence-receipt"]').inner_text() == "missing"
        assert page.locator('[data-field="evidence-source"]').inner_text() == "/api/runs/run-a"
        assert page.locator("#my-watch-back").evaluate("el => el === document.activeElement")
        page.keyboard.press("Escape")
        page.wait_for_selector('#my-watch[data-view="list"]')
        assert page.evaluate("document.activeElement.dataset.watchOpen || ''") != ""
        page.keyboard.press("Escape")
        assert page.locator("#my-watch").is_hidden()
        assert page.evaluate("document.activeElement.id") == "watch-toggle"

        # Profile edit persists locally, changes presentation, and never implies ownership.
        page.click("#watch-toggle")
        page.wait_for_selector("#my-watch-decisions [data-decision-key]")
        page.locator("#my-watch-profile summary").click()
        page.fill("#watch-scope", "flow")
        page.fill("#watch-responsibilities", "release owner")
        page.check("#watch-compact")
        page.check("#watch-protected-focus")
        page.click("#watch-profile-save")
        stored = page.evaluate("JSON.parse(localStorage.getItem('control-room-watch-profile-v1'))")
        assert stored["watched_scope"] == ["flow"]
        assert stored["responsibilities"] == ["release owner"]
        assert stored["protected_focus"] is True
        assert stored["display"]["compact"] is True
        assert page.locator("#my-watch").get_attribute("data-protected-focus") == "true"
        assert page.locator("#my-watch-updates-section").is_hidden()
        assert page.locator("#my-watch-health-section").is_hidden()
        assert (
            "unassigned"
            in page.locator('[data-field="assigned-responsibility"]').first.inner_text()
        )
        assert (
            page.locator('[data-field="profile-scope"]')
            .first.inner_text()
            .startswith("Profile scope: matches")
        )

        page.click("#my-watch-close")
        assert page.evaluate("document.activeElement.id") == "watch-toggle"
        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("Boolean(window.ControlRoomWatch)")
        page.click("#watch-toggle")
        page.wait_for_selector("#my-watch-decisions [data-decision-key]")
        assert page.locator("#watch-scope").input_value() == "flow"
        assert page.locator("#watch-protected-focus").is_checked()
        assert page.locator("#my-watch").get_attribute("data-protected-focus") == "true"

        # Keyboard summon (Alt+W) and dismiss.
        page.click("#my-watch-close")
        page.evaluate("document.body.focus()")
        page.keyboard.press("Alt+w")
        assert page.locator("#my-watch").is_visible()
        page.keyboard.press("Escape")
        assert page.locator("#my-watch").is_hidden()
        assert errors == []
    finally:
        context.close()


def test_my_watch_distinguishes_no_decision_recovery_and_stale(browser, base_url):
    state = {
        "glance": copy.deepcopy(GLANCE),
        "operations": _operations([]),
        "runs": {},
    }
    context, page, errors, state = _new_page(browser, base_url, state)
    try:
        page.click("#watch-toggle")
        page.wait_for_selector('#my-watch-source[data-source-state="fresh"]')
        page.wait_for_selector('#my-watch-verdict[data-verdict="none"]')
        assert page.locator("#my-watch-verdict-label").inner_text() == "NO DECISION OWED"
        _emit(page, "snapshot", {"control_epoch": 42, "glance": state["glance"]})

        # Source stale is explicitly not the same as no decision owed.
        state["glance"] = copy.deepcopy(STALE_GLANCE)
        _emit(
            page, "transition", {"control_epoch": 42, "kind": "health", "glance": state["glance"]}
        )
        page.wait_for_selector('#my-watch-source[data-source-state="stale"]')
        page.wait_for_selector('#my-watch-verdict[data-verdict="stale"]')
        assert page.locator("#my-watch-verdict-label").inner_text() != "NO DECISION OWED"

        # Fresh snapshot returns to an explicit no-decision verdict.
        state["glance"] = copy.deepcopy(GLANCE)
        _emit(page, "snapshot", {"control_epoch": 42, "glance": state["glance"]})
        page.wait_for_selector('#my-watch-verdict[data-verdict="none"]')

        # Pending decision disappears and fresh run detail confirms verified recovery.
        state["operations"] = _operations([_decision("run-a", "a" * 40)])
        _emit(
            page,
            "transition",
            {"control_epoch": 43, "kind": "epoch", "glance": {**GLANCE, "control_epoch": 43}},
        )
        page.wait_for_selector('#my-watch-decisions [data-run-id="run-a"]')
        state["operations"] = _operations([])
        state["runs"]["run-a"] = {
            **copy.deepcopy(RUN_A_DETAIL),
            "run": {**RUN_A_DETAIL["run"], "state": "published"},
        }
        _emit(
            page,
            "transition",
            {"control_epoch": 44, "kind": "epoch", "glance": {**GLANCE, "control_epoch": 44}},
        )
        page.wait_for_selector('[data-update-kind="verified_recovery"]')
        assert page.locator('[data-update-kind="verified_recovery"]').inner_text().startswith("✓")
        assert (
            "VERIFIED RECOVERY"
            in page.locator('[data-update-kind="verified_recovery"]').inner_text()
        )
        page.wait_for_selector('#my-watch-verdict[data-verdict="none"]')

        # A queued retry is never shown as verified recovery.
        state["operations"] = _operations([_decision("run-b", "c" * 40)])
        _emit(
            page,
            "transition",
            {"control_epoch": 45, "kind": "epoch", "glance": {**GLANCE, "control_epoch": 45}},
        )
        page.wait_for_selector('#my-watch-decisions [data-run-id="run-b"]')
        state["operations"] = _operations([])
        state["runs"]["run-b"] = {
            **copy.deepcopy(RUN_A_DETAIL),
            "run": {
                "run_id": "run-b",
                "spec_name": "flow",
                "state": "queued",
                "candidate_sha": "c" * 40,
                "model": "m",
                "ledger_path": "",
            },
        }
        _emit(
            page,
            "transition",
            {"control_epoch": 46, "kind": "epoch", "glance": {**GLANCE, "control_epoch": 46}},
        )
        page.wait_for_selector('[data-update-kind="unverified_removal"]')
        unverified = page.locator('[data-update-kind="unverified_removal"]').first.inner_text()
        assert "run-b" in unverified and "queued" in unverified
        assert (
            page.locator('[data-update-kind="verified_recovery"][data-verified="true"]').count()
            == 1
        )
        assert errors == []
    finally:
        context.close()
