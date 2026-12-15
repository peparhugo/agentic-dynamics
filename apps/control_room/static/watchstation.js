"use strict";

/**
 * Watchstation v0 — the right-edge My Watch HUD.
 *
 * Read-first: this module consumes the existing Control Room endpoints only
 * (/api/glance, /api/events, /api/operations, /api/runs/<run_id>). It never
 * writes control records, approves anything, or starts/stops execution.
 *
 * The deterministic projection helpers are exported (and CommonJS-exported)
 * so browser-free tests can exercise freshness, dedupe and candidate
 * replacement without a DOM. The same file binds the in-app panel when a
 * document with #my-watch is present.
 */
(function initControlRoomWatch(root) {
  const doc = root && root.document ? root.document : null;
  const PROFILE_KEY = "control-room-watch-profile-v1";
  const STALE_AFTER_SECONDS = 120;
  const MAX_UPDATES = 12;
  const MAX_SCOPE_ITEMS = 40;
  const MAX_SCOPE_CHARS = 120;

  function text(value) {
    return value === null || value === undefined ? "" : String(value).trim();
  }

  function firstText(...values) {
    for (const value of values) {
      const cleaned = text(value);
      if (cleaned) return cleaned;
    }
    return "";
  }

  function cleanList(value) {
    const raw = Array.isArray(value)
      ? value
      : typeof value === "string"
        ? value.split(/\r?\n/)
        : [];
    const seen = new Set();
    const out = [];
    for (const item of raw) {
      const cleaned = text(item).slice(0, MAX_SCOPE_CHARS);
      if (!cleaned) continue;
      const key = cleaned.toLowerCase();
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(cleaned);
      if (out.length >= MAX_SCOPE_ITEMS) break;
    }
    return out;
  }

  function defaultProfile() {
    return {
      version: 1,
      responsibilities: [],
      watched_scope: [],
      display: { compact: false, show_updates: true },
      protected_focus: false,
    };
  }

  function normalizeProfile(raw) {
    const base = defaultProfile();
    if (!raw || typeof raw !== "object" || Array.isArray(raw)) return base;
    const display = raw.display && typeof raw.display === "object" ? raw.display : {};
    return {
      version: 1,
      responsibilities: cleanList(raw.responsibilities !== undefined ? raw.responsibilities : raw.responsibility),
      watched_scope: cleanList(
        raw.watched_scope !== undefined
          ? raw.watched_scope
          : raw.watchedScope !== undefined
            ? raw.watchedScope
            : raw.scope,
      ),
      display: {
        compact: Boolean(display.compact !== undefined ? display.compact : raw.compact),
        show_updates: !(
          display.show_updates === false ||
          display.showUpdates === false ||
          raw.show_updates === false
        ),
      },
      protected_focus: Boolean(
        raw.protected_focus !== undefined ? raw.protected_focus : raw.protectedFocus,
      ),
    };
  }

  function loadProfile(storage) {
    try {
      if (!storage || typeof storage.getItem !== "function") return defaultProfile();
      const raw = storage.getItem(PROFILE_KEY);
      if (!raw) return defaultProfile();
      return normalizeProfile(JSON.parse(raw));
    } catch (_error) {
      return defaultProfile();
    }
  }

  function saveProfile(storage, profile) {
    const normalized = normalizeProfile(profile);
    try {
      if (!storage || typeof storage.setItem !== "function") return false;
      storage.setItem(PROFILE_KEY, JSON.stringify(normalized));
      return true;
    } catch (_error) {
      return false;
    }
  }

  function matchingScope(item, profile) {
    const terms = [...profile.watched_scope, ...profile.responsibilities];
    const haystack = [item.run_id, item.spec_name, item.gate_id, item.action, item.scope_text]
      .map((value) => text(value).toLowerCase())
      .join(" ");
    for (const term of terms) {
      if (haystack.includes(term.toLowerCase())) return term;
    }
    return "";
  }

  function withProfileScope(item, profile) {
    const scope = matchingScope(
      {
        run_id: item.run_id,
        spec_name: item.spec_name,
        gate_id: item.gate_id,
        action: item.action,
        scope_text: item.scope_text,
      },
      profile,
    );
    return {
      ...item,
      profile_scope_match: scope || "",
      profile_scope_label: scope
        ? `Profile scope: matches "${scope}" (local preference, not assignment)`
        : "Profile scope: no local match",
    };
  }

  function decisionKey(row) {
    const source = row && typeof row === "object" ? row : {};
    return [
      text(source.run_id) || "unknown",
      firstText(source.action, source.kind) || "inspect",
      text(source.gate_id),
      text(source.candidate_sha),
    ].join("\u0000");
  }

  function normalizeDecision(row, profile) {
    const source = row && typeof row === "object" ? row : {};
    const runId = text(source.run_id) || "unknown";
    const action = firstText(source.action, source.kind) || "inspect";
    const gateId = text(source.gate_id);
    const candidateSha = text(source.candidate_sha);
    const candidateLabel = candidateSha || firstText(source.candidate, "no candidate") || "no candidate";
    const specName = text(source.spec_name) || "unknown";
    const assigned = firstText(
      source.assigned_to,
      source.owner,
      source.assignee,
      source.responsible,
    );
    const deadline = firstText(source.deadline, source.due_at, source.due);
    const scopeText = firstText(source.scope, source.domain);
    const profileScope = matchingScope(
      { run_id: runId, spec_name: specName, gate_id: gateId, action, scope_text: scopeText },
      profile,
    );
    return {
      key: [runId, action, gateId, candidateSha].join("\u0000"),
      run_id: runId,
      spec_name: specName,
      gate_id: gateId,
      action,
      legal_action: action,
      candidate_sha: candidateSha,
      candidate_label: candidateLabel,
      assigned_to: assigned || null,
      assigned_label: assigned
        ? `Assigned: ${assigned}`
        : "Assigned: unassigned — source does not record an owner",
      urgency: deadline ? "deadline" : "unknown",
      urgency_label: deadline
        ? `Deadline: ${deadline}`
        : "Urgency: not rated — source does not record a deadline",
      deadline: deadline || null,
      profile_scope_match: profileScope || "",
      profile_scope_label: profileScope
        ? `Profile scope: matches "${profileScope}" (local preference, not assignment)`
        : "Profile scope: no local match",
      candidate_changed: false,
      fresh_review: false,
      first_seen: null,
      is_new: false,
      unconfirmed: false,
      source_state: "fresh",
    };
  }

  function describeSource(glance, options) {
    const opts = options || {};
    const streamState = text(opts.streamState) || "open";
    const error = text(opts.error);
    const unknown = (detail) => ({
      state: "unknown",
      shape: "?",
      label: "SOURCE UNKNOWN",
      detail,
    });
    const stale = (detail) => ({
      state: "stale",
      shape: "!",
      label: "SOURCE STALE",
      detail,
    });
    const fresh = (detail) => ({
      state: "fresh",
      shape: "●",
      label: "SOURCE FRESH",
      detail,
    });
    if (!glance || typeof glance !== "object" || Array.isArray(glance)) {
      return unknown(error ? `No current snapshot — ${error}` : "No glance snapshot received.");
    }
    const system = glance.system && typeof glance.system === "object" ? glance.system : {};
    const trust = glance.trust && typeof glance.trust === "object" ? glance.trust : null;
    if (!trust) return unknown("Trust block missing from snapshot.");
    const control = text((system.control || {}).state) || "unknown";
    const projectionSystem = text((system.projections || {}).state) || "unknown";
    const projection = text(trust.projection_state) || "unknown";
    const worstAge = Number(trust.worst_age);
    const unknownCount = Number(trust.unknown_count || 0);
    const staleCount = Number(trust.stale_count || 0);
    const partialCount = Number(trust.partial_count || 0);
    const epoch = trust.epoch !== undefined ? trust.epoch : glance.control_epoch;
    if (error) return stale(`Snapshot refresh failed — showing last known (${error}).`);
    if (control === "down" || control === "unknown") {
      return unknown(`Control plane ${control} — current state not established.`);
    }
    if (
      projection === "unknown" ||
      !glance.observed_at ||
      !Number.isFinite(worstAge) ||
      unknownCount > 0
    ) {
      return unknown(
        `Source has unknown fields (projection ${projection}; ${unknownCount} unknown dimension(s)).`,
      );
    }
    if (streamState === "reconnecting" || streamState === "unavailable" || streamState === "closed") {
      return stale(`Live update stream ${streamState} — showing last snapshot; not current.`);
    }
    if (
      control !== "up" ||
      projection !== "current" ||
      projectionSystem === "degraded" ||
      projectionSystem === "down" ||
      staleCount > 0 ||
      partialCount > 0 ||
      worstAge > STALE_AFTER_SECONDS
    ) {
      return stale(
        `Projection ${projection}; worst age ${worstAge}s; ${staleCount} stale, ${partialCount} partial.`,
      );
    }
    return fresh(
      `Observed ${glance.observed_at}; worst age ${worstAge}s; epoch ${
        epoch === undefined ? "unknown" : epoch
      }.`,
    );
  }

  function describeHealth(glance) {
    if (!glance || typeof glance !== "object" || Array.isArray(glance)) {
      return {
        state: "unknown",
        shape: "?",
        summary: "Fleet health — unknown",
        detail: "No snapshot; fleet health is not established.",
      };
    }
    const system = glance.system && typeof glance.system === "object" ? glance.system : {};
    const workers = text((system.workers || {}).state) || "unknown";
    const projections = text((system.projections || {}).state) || "unknown";
    const control = text((system.control || {}).state) || "unknown";
    const counts = glance.run_counts && typeof glance.run_counts === "object" ? glance.run_counts : {};
    const countText = ["running", "queued", "failed", "live"]
      .map((key) => `${key} ${Number.isInteger(counts[key]) ? counts[key] : "unknown"}`)
      .join(" · ");
    const details = glance.health_detail && typeof glance.health_detail === "object"
      ? glance.health_detail
      : {};
    return {
      state: workers === "up" && projections === "up" && control === "up" ? "up" : "degraded",
      shape: "·",
      summary: `Fleet health — workers ${workers}, projections ${projections}, control ${control}`,
      detail: `workers: ${text(details.workers) || "not recorded"} · projections: ${
        text(details.projections) || "not recorded"
      } · ${countText}`,
    };
  }

  function operationDecisions(operations) {
    if (!operations || typeof operations !== "object" || Array.isArray(operations)) {
      return { available: false, rows: [], reason: "No operations snapshot received." };
    }
    if (operations.error) {
      return {
        available: false,
        rows: [],
        reason: `Operations unavailable: ${text(operations.error)}`,
      };
    }
    const degraded = Array.isArray(operations.degraded) ? operations.degraded : [];
    if (degraded.some((entry) => entry && entry.surface === "control_db")) {
      return { available: false, rows: [], reason: "Control database could not be read." };
    }
    const rows = Array.isArray(operations.decisions)
      ? operations.decisions
      : Array.isArray(operations.attention)
        ? operations.attention
        : null;
    if (!rows) {
      return { available: false, rows: [], reason: "Decision candidates were not recorded." };
    }
    return { available: true, rows, reason: "" };
  }

  function mergeUpdate(updates, update) {
    const list = Array.isArray(updates) ? updates.slice() : [];
    if (!update || !update.key) return list;
    if (list.some((item) => item && item.key === update.key)) return list;
    return [update, ...list].slice(0, MAX_UPDATES);
  }

  function recoveryFromRunDetail(detail, item) {
    const previous = item && typeof item === "object" ? item : {};
    const expected = text(previous.candidate_sha);
    const runId = text(previous.run_id) || text(detail && detail.run && detail.run.run_id) || "unknown";
    const unverified = (shape, label, message) => ({
      verified: false,
      kind: "unverified_removal",
      shape,
      label,
      text: message,
    });
    if (!detail || typeof detail !== "object" || detail.error) {
      const reason = detail && detail.error ? `: ${text(detail.error)}` : "";
      return unverified("?", "SOURCE UNKNOWN — RECOVERY NOT VERIFIED", `Pending item left the list; source could not confirm recovery for run ${runId}${reason}.`);
    }
    const run = detail.run && typeof detail.run === "object" ? detail.run : {};
    const state = text(run.state).toLowerCase();
    const actualCandidate = text(run.candidate_sha);
    if (expected && actualCandidate && expected !== actualCandidate) {
      return unverified(
        "!",
        "CANDIDATE MISMATCH — NOT A VERIFIED RECOVERY",
        `Evidence names candidate ${actualCandidate}, not the replaced candidate ${expected}.`,
      );
    }
    if (!state) {
      return unverified("?", "RECOVERY NOT VERIFIED", `Run ${runId} state is unknown.`);
    }
    if (
      state === "queued" ||
      state.includes("retry") ||
      state === "failed" ||
      state === "cancelled" ||
      state === "quarantined" ||
      state === "unknown"
    ) {
      return unverified(
        "!",
        "NOT A VERIFIED RECOVERY",
        `Pending item left the list; run ${runId} is ${state}. A queued retry is not recovery.`,
      );
    }
    const measured = text(detail.evidence && detail.evidence.measured);
    const positiveState = state === "merged" || state === "published" || state === "done";
    if (positiveState && measured === "independent tests passed") {
      return {
        verified: true,
        kind: "verified_recovery",
        shape: "✓",
        label: "VERIFIED RECOVERY",
        text: `Run ${runId} is ${state}; independent verification passed.`,
      };
    }
    return unverified(
      "?",
      "RECOVERY NOT VERIFIED",
      `Pending item left the list; run ${runId} is ${state} and measured verification is ${
        measured || "unknown"
      }.`,
    );
  }

  function projectWatch(input) {
    const opts = input && typeof input === "object" ? input : {};
    const profile = normalizeProfile(opts.profile);
    const now = typeof opts.now === "number" && Number.isFinite(opts.now) ? opts.now : Date.now();
    const streamState = text(opts.streamState) || "open";
    const previous = opts.previous && typeof opts.previous === "object" ? opts.previous : null;
    const prevDecisions = Array.isArray(previous && previous.decisions) ? previous.decisions : [];
    const prevUpdates = Array.isArray(previous && previous.updates) ? previous.updates : [];
    const initialized = Boolean(previous && previous.initialized);
    if (opts.loading && !opts.glance && !opts.operations) {
      return {
        source: {
          state: "unknown",
          shape: "…",
          label: "CHECKING SOURCE",
          detail: "Loading the glance snapshot and decision candidates.",
        },
        health: describeHealth(null),
        verdict: {
          state: "loading",
          shape: "…",
          label: "CHECKING SOURCE",
          detail: "Waiting for /api/glance and /api/operations.",
        },
        decisionState: "loading",
        decisions: prevDecisions.map((item) => ({ ...item, unconfirmed: true, source_state: "unknown" })),
        updates: prevUpdates.slice(),
        removed: [],
        recoveryCandidates: [],
        operationsAvailable: false,
        initialized,
        profile,
      };
    }
    const source = describeSource(opts.glance || null, {
      streamState,
      error: opts.snapshotError,
    });
    const ops = opts.operationsError
      ? { available: false, rows: [], reason: text(opts.operationsError) }
      : operationDecisions(opts.operations);
    let decisions = [];
    let removed = [];
    let recoveryCandidates = [];
    let updates = prevUpdates.slice();
    let verdict;
    let decisionState;

    if (source.state !== "fresh") {
      decisions = prevDecisions.map((item) =>
        withProfileScope(
          { ...item, unconfirmed: true, source_state: source.state },
          profile,
        ),
      );
      decisionState = source.state === "unknown" ? "unknown" : "stale";
      verdict = source.state === "unknown"
        ? {
            state: "unknown",
            shape: "?",
            label: "DECISION STATE UNKNOWN",
            detail: "No current source; decision state cannot be confirmed.",
          }
        : {
            state: "stale",
            shape: "!",
            label: "DECISION STATE STALE",
            detail: "Showing last known decisions; source is stale or disconnected.",
          };
    } else if (!ops.available) {
      decisions = prevDecisions.map((item) =>
        withProfileScope(
          { ...item, unconfirmed: true, source_state: "unknown" },
          profile,
        ),
      );
      decisionState = "unknown";
      verdict = {
        state: "unknown",
        shape: "?",
        label: "DECISION CANDIDATES UNAVAILABLE",
        detail: ops.reason || "Operations read model unavailable.",
      };
    } else {
      const previousByKey = new Map(prevDecisions.map((item) => [item.key, item]));
      const previousByRunAction = new Map();
      for (const item of prevDecisions) {
        const runAction = [item.run_id, item.action, item.gate_id].join("\u0000");
        if (!previousByRunAction.has(runAction)) previousByRunAction.set(runAction, item);
      }
      const nextByKey = new Map();
      const newUpdates = [];
      for (const row of ops.rows) {
        const item = normalizeDecision(row, profile);
        if (nextByKey.has(item.key)) continue;
        const old = previousByKey.get(item.key);
        if (old) {
          item.first_seen = old.first_seen || now;
          item.is_new = false;
          item.candidate_changed = false;
          item.fresh_review = false;
        } else {
          const runAction = [item.run_id, item.action, item.gate_id].join("\u0000");
          const prior = previousByRunAction.get(runAction);
          item.first_seen = now;
          item.is_new = initialized;
          if (prior && prior.candidate_sha !== item.candidate_sha) {
            item.candidate_changed = true;
            item.fresh_review = true;
            item.previous_candidate_sha = prior.candidate_sha;
            item.prior_candidate_label = prior.candidate_label;
            if (initialized) {
              newUpdates.push({
                key: `candidate:${item.key}`,
                kind: "candidate_replaced",
                shape: "↻",
                label: "CANDIDATE CHANGED — FRESH REVIEW",
                text: `${item.run_id} now names candidate ${item.candidate_label}; the prior candidate's review does not carry over.`,
                at: new Date(now).toISOString(),
              });
            }
          }
        }
        nextByKey.set(item.key, item);
        decisions.push(item);
      }
      for (const old of prevDecisions) {
        if (nextByKey.has(old.key)) continue;
        const replaced = ops.rows.some((row) => {
          const candidate = normalizeDecision(row, profile);
          return (
            candidate.run_id === old.run_id &&
            candidate.action === old.action &&
            candidate.gate_id === old.gate_id &&
            candidate.candidate_sha !== old.candidate_sha
          );
        });
        removed.push({ ...old, replaced });
        if (!replaced) recoveryCandidates.push(old);
      }
      for (const update of newUpdates) updates = mergeUpdate(updates, update);
      if (decisions.length === 0) {
        decisionState = "none";
        verdict = {
          state: "none",
          shape: "○",
          label: "NO DECISION OWED",
          detail: "Fresh source; no decision candidates are waiting. Quiet updates stay below.",
        };
      } else {
        decisionState = "pending";
        verdict = {
          state: "pending",
          shape: "▲",
          label: `${decisions.length} DECISION${decisions.length === 1 ? "" : "S"} WAITING`,
          detail: "Open an item for exact source evidence. Approvals and releases stay in the existing source flow.",
        };
      }
    }
    return {
      source,
      health: describeHealth(opts.glance || null),
      verdict,
      decisionState,
      decisions,
      updates: updates.slice(0, MAX_UPDATES),
      removed,
      recoveryCandidates,
      operationsAvailable: ops.available,
      initialized: initialized || (source.state === "fresh" && ops.available),
      profile,
    };
  }

  /* ── Browser binding ──────────────────────────────────────────────────────────────────── */

  function bindDom() {
    if (!doc || typeof doc.getElementById !== "function") return;
    const panel = doc.getElementById("my-watch");
    const toggle = doc.getElementById("watch-toggle");
    if (!panel || !toggle) return;

    const els = {
      panel,
      toggle,
      close: doc.getElementById("my-watch-close"),
      listView: doc.getElementById("my-watch-list-view"),
      evidenceView: doc.getElementById("my-watch-evidence"),
      evidenceTitle: doc.getElementById("my-watch-evidence-title"),
      evidenceContent: doc.getElementById("my-watch-evidence-content"),
      back: doc.getElementById("my-watch-back"),
      source: doc.getElementById("my-watch-source"),
      sourceShape: doc.getElementById("my-watch-source-shape"),
      sourceLabel: doc.getElementById("my-watch-source-label"),
      sourceDetail: doc.getElementById("my-watch-source-detail"),
      verdict: doc.getElementById("my-watch-verdict"),
      verdictShape: doc.getElementById("my-watch-verdict-shape"),
      verdictLabel: doc.getElementById("my-watch-verdict-label"),
      verdictDetail: doc.getElementById("my-watch-verdict-detail"),
      decisions: doc.getElementById("my-watch-decisions"),
      decisionsEmpty: doc.getElementById("my-watch-decisions-empty"),
      updatesSection: doc.getElementById("my-watch-updates-section"),
      updates: doc.getElementById("my-watch-updates"),
      healthSection: doc.getElementById("my-watch-health-section"),
      healthSummary: doc.getElementById("my-watch-health-summary"),
      healthDetail: doc.getElementById("my-watch-health-detail"),
      focusNote: doc.getElementById("my-watch-focus-note"),
      profileForm: doc.getElementById("my-watch-profile-form"),
      responsibilities: doc.getElementById("watch-responsibilities"),
      scope: doc.getElementById("watch-scope"),
      compact: doc.getElementById("watch-compact"),
      showUpdates: doc.getElementById("watch-show-updates"),
      protectedFocus: doc.getElementById("watch-protected-focus"),
      profileStatus: doc.getElementById("watch-profile-status"),
      profileReset: doc.getElementById("watch-profile-reset"),
      openOperations: doc.getElementById("my-watch-open-operations"),
    };
    if (!els.close || !els.source || !els.verdict || !els.decisions || !els.profileForm) return;

    function storage() {
      try {
        return root.localStorage;
      } catch (_error) {
        return null;
      }
    }

    const state = {
      open: false,
      launching: null,
      view: "list",
      profile: loadProfile(storage()),
      glance: null,
      operations: null,
      operationsError: "",
      snapshotError: "",
      streamState: "closed",
      loading: false,
      stream: null,
      operationsSeq: 0,
      evidenceSeq: 0,
      projection: null,
      previous: null,
      recoveryChecked: new Set(),
      evidenceItem: null,
      evidenceReturnKey: "",
      evidenceReturnFocus: null,
    };

    function element(tag, className, value) {
      const node = doc.createElement(tag);
      if (className) node.className = className;
      if (value !== undefined) node.textContent = String(value);
      return node;
    }

    function syncProfileForm() {
      els.responsibilities.value = state.profile.responsibilities.join("\n");
      els.scope.value = state.profile.watched_scope.join("\n");
      els.compact.checked = Boolean(state.profile.display.compact);
      els.showUpdates.checked = state.profile.display.show_updates !== false;
      els.protectedFocus.checked = Boolean(state.profile.protected_focus);
    }

    function readProfileForm() {
      return normalizeProfile({
        responsibilities: els.responsibilities.value,
        watched_scope: els.scope.value,
        display: {
          compact: Boolean(els.compact.checked),
          show_updates: Boolean(els.showUpdates.checked),
        },
        protected_focus: Boolean(els.protectedFocus.checked),
      });
    }

    function applyProfilePresentation() {
      const profile = state.profile;
      panel.dataset.protectedFocus = String(Boolean(profile.protected_focus));
      panel.dataset.compact = String(Boolean(profile.display.compact));
      panel.classList.toggle("watch-protected-focus", Boolean(profile.protected_focus));
      panel.classList.toggle("watch-compact", Boolean(profile.display.compact));
      if (els.focusNote) els.focusNote.hidden = !profile.protected_focus;
      if (els.updatesSection) {
        els.updatesSection.hidden = Boolean(profile.protected_focus || !profile.display.show_updates);
      }
      if (els.healthSection) els.healthSection.hidden = Boolean(profile.protected_focus);
    }

    function renderSource(source) {
      els.source.dataset.sourceState = source.state;
      if (els.sourceShape) els.sourceShape.textContent = source.shape;
      if (els.sourceLabel) els.sourceLabel.textContent = source.label;
      if (els.sourceDetail) els.sourceDetail.textContent = source.detail;
    }

    function renderVerdict(verdict) {
      els.verdict.dataset.verdict = verdict.state;
      if (els.verdictShape) els.verdictShape.textContent = verdict.shape;
      if (els.verdictLabel) els.verdictLabel.textContent = verdict.label;
      if (els.verdictDetail) els.verdictDetail.textContent = verdict.detail;
    }

    function makeDecisionItem(item) {
      const li = element("li", "watch-item");
      const button = element("button", "watch-row");
      button.type = "button";
      button.dataset.watchOpen = item.key;
      const top = element("span", "watch-row-top");
      const shape = element("span", "watch-shape", "▲");
      shape.setAttribute("aria-hidden", "true");
      const title = element("span", "watch-row-title");
      const badge = element("span", "watch-badge");
      top.append(shape, title, badge);
      const legal = element("span", "watch-meta");
      legal.dataset.field = "legal-action";
      const candidate = element("span", "watch-meta");
      candidate.dataset.field = "candidate";
      const assigned = element("span", "watch-meta");
      assigned.dataset.field = "assigned-responsibility";
      const urgency = element("span", "watch-meta");
      urgency.dataset.field = "urgency";
      const scope = element("span", "watch-meta watch-meta-profile");
      scope.dataset.field = "profile-scope";
      button.append(top, legal, candidate, assigned, urgency, scope);
      li.append(button);
      return li;
    }

    function paintDecisionItem(li, item) {
      li.dataset.decisionKey = item.key;
      li.dataset.runId = item.run_id;
      li.dataset.action = item.action;
      li.dataset.candidateSha = item.candidate_sha;
      li.dataset.freshReview = item.fresh_review ? "true" : "false";
      li.dataset.unconfirmed = item.unconfirmed ? "true" : "false";
      li.dataset.isNew = item.is_new ? "true" : "false";
      li.dataset.firstSeen = item.first_seen === null || item.first_seen === undefined ? "" : String(item.first_seen);
      li.dataset.assignment = item.assigned_to ? "recorded" : "unknown";
      const button = li.querySelector(".watch-row");
      if (button) button.title = `Open source evidence for run ${item.run_id}`;
      const shape = li.querySelector(".watch-shape");
      if (shape) shape.textContent = item.unconfirmed ? "!" : "▲";
      const title = li.querySelector(".watch-row-title");
      if (title) title.textContent = `${item.action} · ${item.run_id} · ${item.spec_name}`;
      const fields = {
        "legal-action": `Legal action: ${item.action}`,
        candidate: `Candidate: ${item.candidate_label}`,
        "assigned-responsibility": item.assigned_label,
        urgency: item.urgency_label,
        "profile-scope": item.profile_scope_label,
      };
      for (const [field, value] of Object.entries(fields)) {
        const node = li.querySelector(`[data-field="${field}"]`);
        if (node) node.textContent = value;
      }
      const assignedNode = li.querySelector('[data-field="assigned-responsibility"]');
      if (assignedNode) {
        assignedNode.dataset.assignedState = item.assigned_to ? "recorded" : "unknown";
        assignedNode.dataset.assignedTo = item.assigned_to || "";
      }
      const urgencyNode = li.querySelector('[data-field="urgency"]');
      if (urgencyNode) urgencyNode.dataset.urgency = item.urgency;
      const scopeNode = li.querySelector('[data-field="profile-scope"]');
      if (scopeNode) scopeNode.dataset.profileMatch = item.profile_scope_match ? "true" : "false";
      const badge = li.querySelector(".watch-badge");
      if (badge) {
        if (item.unconfirmed) {
          badge.hidden = false;
          badge.textContent = `UNCONFIRMED — SOURCE ${String(item.source_state || "stale").toUpperCase()}`;
          badge.dataset.kind = "unconfirmed";
        } else if (item.fresh_review) {
          badge.hidden = false;
          badge.textContent = "FRESH REVIEW — CANDIDATE CHANGED";
          badge.dataset.kind = "fresh-review";
        } else if (item.is_new) {
          badge.hidden = false;
          badge.textContent = "NEW DECISION";
          badge.dataset.kind = "new";
        } else {
          badge.hidden = true;
          badge.textContent = "";
          badge.dataset.kind = "";
        }
      }
    }

    function renderDecisions(decisions, projection) {
      const existing = new Map();
      for (const child of Array.from(els.decisions.children)) {
        if (child.dataset && child.dataset.decisionKey) existing.set(child.dataset.decisionKey, child);
      }
      const wanted = new Set(decisions.map((item) => item.key));
      for (const [key, node] of existing) {
        if (!wanted.has(key)) node.remove();
      }
      const ordered = [];
      for (const item of decisions) {
        let li = existing.get(item.key);
        if (!li) li = makeDecisionItem(item);
        paintDecisionItem(li, item);
        ordered.push(li);
      }
      for (let index = 0; index < ordered.length; index += 1) {
        const node = ordered[index];
        const current = els.decisions.children[index];
        if (current !== node) els.decisions.insertBefore(node, current || null);
      }
      if (els.decisionsEmpty) {
        const empty = decisions.length === 0;
        els.decisionsEmpty.hidden = !empty;
        if (empty) {
          if (projection.verdict.state === "none") {
            els.decisionsEmpty.textContent = "No decision candidates are waiting in the fresh source.";
          } else if (projection.verdict.state === "stale" || projection.verdict.state === "unknown") {
            els.decisionsEmpty.textContent = "No confirmed decision list from the current source.";
          } else {
            els.decisionsEmpty.textContent = projection.verdict.detail || "No decision candidates.";
          }
        }
      }
    }

    function renderUpdates(updates) {
      const list = Array.isArray(updates) ? updates : [];
      els.updates.replaceChildren();
      if (!list.length) {
        const empty = element("li", "watch-muted", "No watcher updates recorded.");
        empty.dataset.updateKind = "empty";
        els.updates.append(empty);
        return;
      }
      for (const update of list) {
        const li = element("li", "watch-update");
        li.dataset.updateKind = update.kind || "update";
        li.dataset.updateKey = update.key || "";
        li.dataset.verified = update.verified ? "true" : "false";
        const shape = element("span", "watch-shape", update.shape || "·");
        shape.setAttribute("aria-hidden", "true");
        const body = element("div", "watch-update-body");
        const label = element("strong", "watch-update-label", update.label || "WATCHER UPDATE");
        const message = element("p", "watch-detail", update.text || "");
        body.append(label, message);
        li.append(shape, body);
        els.updates.append(li);
      }
    }

    function renderHealth(health) {
      if (!els.healthSection) return;
      els.healthSection.dataset.healthState = health.state;
      if (els.healthSummary) els.healthSummary.textContent = health.summary;
      if (els.healthDetail) els.healthDetail.textContent = health.detail;
    }

    function addUpdate(update) {
      state.previous = state.previous || { decisions: [], updates: [], initialized: false };
      state.previous.updates = mergeUpdate(state.previous.updates || [], update);
      render();
    }

    async function checkRecovery(item) {
      if (!state.open) return;
      let payload = null;
      try {
        const response = await root.fetch(`/api/runs/${encodeURIComponent(item.run_id)}`, {
          cache: "no-store",
        });
        const data = await response.json();
        if (!response.ok || (data && data.error)) {
          payload = { error: (data && (data.error || data.reason)) || `HTTP ${response.status}` };
        } else {
          payload = data;
        }
      } catch (error) {
        payload = { error: error && error.message ? error.message : "run detail read failed" };
      }
      if (!state.open) return;
      const recovery = recoveryFromRunDetail(payload, item);
      addUpdate({
        key: `recovery:${item.key}`,
        kind: recovery.kind,
        shape: recovery.shape,
        label: recovery.label,
        text: recovery.text,
        at: new Date().toISOString(),
        verified: recovery.verified,
      });
    }

    function triggerRecoveryChecks(items) {
      for (const item of items || []) {
        if (!item || state.recoveryChecked.has(item.key)) continue;
        state.recoveryChecked.add(item.key);
        void checkRecovery(item);
      }
    }

    function render() {
      const projection = projectWatch({
        glance: state.glance,
        operations: state.operationsError ? null : state.operations,
        operationsError: state.operationsError,
        snapshotError: state.snapshotError,
        previous: state.previous,
        profile: state.profile,
        streamState: state.streamState,
        loading: state.loading,
        now: Date.now(),
      });
      state.projection = projection;
      state.previous = {
        decisions: projection.decisions,
        updates: projection.updates,
        initialized: projection.initialized,
      };
      renderSource(projection.source);
      renderVerdict(projection.verdict);
      renderDecisions(projection.decisions, projection);
      renderUpdates(projection.updates);
      renderHealth(projection.health);
      applyProfilePresentation();
      for (const item of projection.decisions) state.recoveryChecked.delete(item.key);
      triggerRecoveryChecks(projection.recoveryCandidates);
    }

    function isTypingTarget(target) {
      if (!target || typeof target !== "object") return false;
      const tag = String(target.tagName || "").toLowerCase();
      return tag === "input" || tag === "textarea" || tag === "select" || target.isContentEditable === true;
    }

    function showListView() {
      state.view = "list";
      if (els.listView) els.listView.hidden = false;
      if (els.evidenceView) els.evidenceView.hidden = true;
      els.panel.dataset.view = "list";
    }

    function showEvidenceView() {
      state.view = "evidence";
      if (els.listView) els.listView.hidden = true;
      if (els.evidenceView) els.evidenceView.hidden = false;
      els.panel.dataset.view = "evidence";
    }

    async function loadGlance() {
      try {
        const response = await root.fetch("/api/glance", { cache: "no-store" });
        const payload = await response.json();
        if (!response.ok || !payload || payload.error) {
          throw new Error(
            (payload && (payload.error || payload.reason)) || `HTTP ${response.status}`,
          );
        }
        if (!state.open) return;
        state.glance = payload;
        state.snapshotError = "";
      } catch (error) {
        if (!state.open) return;
        state.snapshotError = error && error.message ? error.message : "glance unavailable";
      }
      render();
    }

    async function loadOperations() {
      const seq = ++state.operationsSeq;
      try {
        const response = await root.fetch("/api/operations", { cache: "no-store" });
        const payload = await response.json();
        if (seq !== state.operationsSeq) return;
        if (!response.ok || !payload || payload.error) {
          throw new Error(
            (payload && (payload.error || payload.reason)) || `HTTP ${response.status}`,
          );
        }
        if (!state.open) return;
        state.operations = payload;
        state.operationsError = "";
      } catch (error) {
        if (seq !== state.operationsSeq) return;
        if (!state.open) return;
        state.operationsError = error && error.message ? error.message : "operations unavailable";
      }
      render();
    }

    function refreshAll() {
      state.loading = true;
      render();
      Promise.allSettled([loadGlance(), loadOperations()]).then(() => {
        if (!state.open) return;
        state.loading = false;
        render();
      });
    }

    function stopStream() {
      if (state.stream) {
        try {
          state.stream.close();
        } catch (_error) {
          /* closing a read-only stream is best effort */
        }
      }
      state.stream = null;
    }

    function parseSse(event) {
      try {
        return JSON.parse(event.data);
      } catch (_error) {
        return null;
      }
    }

    function startStream() {
      stopStream();
      if (typeof root.EventSource !== "function") {
        state.streamState = "unavailable";
        render();
        return;
      }
      state.streamState = "connecting";
      let source;
      try {
        source = new root.EventSource("/api/events");
      } catch (_error) {
        state.streamState = "unavailable";
        render();
        return;
      }
      state.stream = source;
      source.onopen = () => {
        // Wait for the snapshot/replay boundary before calling the source fresh.
      };
      source.onerror = () => {
        state.streamState = "reconnecting";
        render();
      };
      source.addEventListener("snapshot", (event) => {
        const data = parseSse(event);
        if (!data || !data.glance || !state.open) return;
        state.glance = data.glance;
        state.snapshotError = "";
        state.streamState = "open";
        state.loading = false;
        render();
        void loadOperations();
      });
      source.addEventListener("replay_complete", () => {
        if (!state.open) return;
        state.streamState = "open";
        render();
      });
      source.addEventListener("transition", (event) => {
        const data = parseSse(event);
        if (!data || !data.glance || !state.open) return;
        state.glance = data.glance;
        state.snapshotError = "";
        state.streamState = "open";
        render();
        if (data.kind === "epoch") void loadOperations();
      });
    }

    function openPanel() {
      if (state.open) return;
      state.launching = doc.activeElement && typeof doc.activeElement.focus === "function"
        ? doc.activeElement
        : els.toggle;
      state.open = true;
      state.view = "list";
      state.glance = null;
      state.operations = null;
      state.operationsError = "";
      state.snapshotError = "";
      state.streamState = "connecting";
      state.loading = true;
      state.evidenceItem = null;
      state.evidenceReturnKey = "";
      panel.hidden = false;
      panel.dataset.open = "true";
      els.toggle.setAttribute("aria-expanded", "true");
      els.panel.dataset.view = "list";
      if (els.listView) els.listView.hidden = false;
      if (els.evidenceView) els.evidenceView.hidden = true;
      syncProfileForm();
      render();
      els.close.focus({ preventScroll: true });
      startStream();
      refreshAll();
    }

    function closePanel() {
      if (!state.open) return;
      state.evidenceSeq += 1;
      stopStream();
      state.streamState = "closed";
      state.open = false;
      state.view = "list";
      state.evidenceItem = null;
      state.loading = false;
      panel.hidden = true;
      panel.dataset.open = "false";
      panel.dataset.view = "list";
      els.toggle.setAttribute("aria-expanded", "false");
      if (els.listView) els.listView.hidden = false;
      if (els.evidenceView) els.evidenceView.hidden = true;
      const launching = state.launching;
      state.launching = null;
      if (launching && launching.isConnected && typeof launching.focus === "function") {
        launching.focus({ preventScroll: true });
      } else {
        els.toggle.focus({ preventScroll: true });
      }
    }

    function evidenceField(label, value, fieldName) {
      const wrap = element("div", "watch-evidence-fact");
      wrap.append(element("dt", "", label));
      const dd = element("dd", "", value === undefined || value === null || value === "" ? "unknown" : String(value));
      if (fieldName) dd.dataset.field = fieldName;
      wrap.append(dd);
      return wrap;
    }

    function clearNode(node) {
      if (node) node.replaceChildren();
    }

    function renderEvidence(item, detail) {
      clearNode(els.evidenceContent);
      if (!els.evidenceContent) return;
      if (!detail || detail.error || !detail.run) {
        const reason = detail && detail.error ? ` — ${detail.error}` : "";
        els.evidenceContent.append(
          element("p", "watch-error", `Run detail unavailable: ${reason || "no run record"}`),
        );
        return;
      }
      const run = detail.run;
      const evidence = detail.evidence || {};
      const cost = detail.cost || {};
      const candidate = text(run.candidate_sha) || item.candidate_label || "no candidate";
      const mismatch = Boolean(
        item.candidate_sha && text(run.candidate_sha) && item.candidate_sha !== text(run.candidate_sha),
      );
      const facts = element("dl", "watch-evidence-facts");
      facts.append(
        evidenceField("Run", run.run_id || item.run_id, "evidence-run"),
        evidenceField("Spec", run.spec_name || item.spec_name, "evidence-spec"),
        evidenceField("State", run.state || "unknown", "evidence-state"),
        evidenceField("Candidate", candidate, "evidence-candidate"),
        evidenceField("Measured (independent)", evidence.measured, "evidence-measured"),
        evidenceField("SAID (agent narration)", evidence.narration, "evidence-narration"),
        evidenceField("Decision receipt", evidence.receipt, "evidence-receipt"),
        evidenceField("Cost provenance", cost.provenance, "evidence-cost"),
        evidenceField("Gates", Array.isArray(detail.gates) ? detail.gates.length : "unknown", "evidence-gates"),
        evidenceField(
          "Approvals",
          Array.isArray(detail.approvals) ? detail.approvals.length : "unknown",
          "evidence-approvals",
        ),
        evidenceField(
          "Attempts",
          Array.isArray(detail.attempts) ? detail.attempts.length : "unknown",
          "evidence-attempts",
        ),
        evidenceField("Source", `/api/runs/${encodeURIComponent(item.run_id)}`, "evidence-source"),
      );
      if (mismatch) {
        const warning = element(
          "p",
          "watch-warning",
          `Candidate changed in source: this evidence names ${text(run.candidate_sha)}, not the pending candidate ${item.candidate_sha}. Return and refresh before reviewing.`,
        );
        warning.dataset.candidateMatch = "false";
        els.evidenceContent.append(warning);
      }
      const sourceNote = element(
        "p",
        "watch-detail",
        "Read-first evidence. Approvals and releases remain in the existing Operations source flow; nothing here changes execution.",
      );
      els.evidenceContent.append(facts, sourceNote);
    }

    async function openEvidence(item, trigger) {
      if (!item) return;
      state.evidenceItem = item;
      state.evidenceReturnKey = item.key;
      state.evidenceReturnFocus = trigger || doc.activeElement;
      state.evidenceSeq += 1;
      const seq = state.evidenceSeq;
      showEvidenceView();
      if (els.evidenceTitle) {
        els.evidenceTitle.textContent = `SOURCE EVIDENCE — RUN ${item.run_id}`;
      }
      if (els.evidenceContent) {
        clearNode(els.evidenceContent);
        els.evidenceContent.append(element("p", "watch-detail", `Loading evidence for run ${item.run_id}…`));
      }
      if (els.back) els.back.focus({ preventScroll: true });
      let payload = null;
      try {
        const response = await root.fetch(`/api/runs/${encodeURIComponent(item.run_id)}`, {
          cache: "no-store",
        });
        const data = await response.json();
        if (!response.ok || (data && data.error)) {
          payload = { error: (data && (data.error || data.reason)) || `HTTP ${response.status}` };
        } else {
          payload = data;
        }
      } catch (error) {
        payload = { error: error && error.message ? error.message : "run detail read failed" };
      }
      if (seq !== state.evidenceSeq || !state.open || state.view !== "evidence") return;
      renderEvidence(item, payload);
    }

    function backToList() {
      if (state.view !== "evidence") return;
      state.evidenceSeq += 1;
      state.evidenceItem = null;
      showListView();
      render();
      let target = null;
      const key = state.evidenceReturnKey;
      if (key) {
        for (const node of els.decisions.querySelectorAll("[data-watch-open]")) {
          if (node.dataset.watchOpen === key) {
            target = node;
            break;
          }
        }
      }
      if (target && typeof target.focus === "function") target.focus({ preventScroll: true });
      else if (els.close) els.close.focus({ preventScroll: true });
      state.evidenceReturnFocus = null;
    }

    function handleEscape(event) {
      if (!state.open) return;
      if (els.panel.contains(doc.activeElement) || event.currentTarget === els.panel) {
        event.preventDefault();
        event.stopPropagation();
        if (state.view === "evidence") backToList();
        else closePanel();
      }
    }

    els.toggle.addEventListener("click", () => {
      if (state.open) closePanel();
      else openPanel();
    });
    els.close.addEventListener("click", closePanel);
    els.panel.addEventListener("keydown", (event) => {
      if (event.key === "Escape") handleEscape(event);
    });
    doc.addEventListener("keydown", (event) => {
      if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && event.key.toLowerCase() === "w") {
        if (isTypingTarget(event.target)) return;
        event.preventDefault();
        if (state.open) closePanel();
        else openPanel();
        return;
      }
      if (event.key === "Escape" && state.open && !event.defaultPrevented) {
        const systemOpen = doc.getElementById("system-sheet")?.dataset.open === "true";
        if (!systemOpen) handleEscape(event);
      }
    });
    els.decisions.addEventListener("click", (event) => {
      const button = event.target instanceof root.Element ? event.target.closest("button[data-watch-open]") : null;
      if (!button) return;
      const item = (state.projection?.decisions || []).find((entry) => entry.key === button.dataset.watchOpen);
      if (item) void openEvidence(item, button);
    });
    els.back?.addEventListener("click", backToList);
    els.openOperations?.addEventListener("click", () => {
      closePanel();
      root.ControlRoomShell?.showBoard?.("operations");
    });
    els.profileForm.addEventListener("submit", (event) => {
      event.preventDefault();
      state.profile = readProfileForm();
      const saved = saveProfile(storage(), state.profile);
      if (els.profileStatus) {
        els.profileStatus.textContent = saved
          ? "Profile saved locally — a display preference, not an assignment or authority."
          : "Profile not saved — local storage is unavailable.";
      }
      render();
    });
    els.profileReset?.addEventListener("click", () => {
      state.profile = defaultProfile();
      const saved = saveProfile(storage(), state.profile);
      syncProfileForm();
      if (els.profileStatus) {
        els.profileStatus.textContent = saved
          ? "Profile reset and saved locally."
          : "Profile reset for this view only — local storage is unavailable.";
      }
      render();
    });

    syncProfileForm();
    panel.dataset.open = "false";
    panel.hidden = true;
    applyProfilePresentation();
  }

  const api = {
    PROFILE_KEY,
    STALE_AFTER_SECONDS,
    defaultProfile,
    normalizeProfile,
    loadProfile,
    saveProfile,
    decisionKey,
    normalizeDecision,
    describeSource,
    describeHealth,
    operationDecisions,
    projectWatch,
    recoveryFromRunDetail,
  };
  root.ControlRoomWatch = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  if (doc) bindDom();
})(typeof globalThis !== "undefined" ? globalThis : window);
