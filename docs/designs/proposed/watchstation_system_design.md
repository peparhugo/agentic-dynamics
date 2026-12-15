---
status: proposed
---

# Watchstation: attention at the handoff

**Keep work moving without making people chase it.** The scarce resource is not agent capacity; it is human attention at the handoff.

Watchstation is a proposed coordination and attention layer for people, agents, and automations. The **hub** makes live work and decisions visible. The **HUD** is the operator surface: summon it, act, and return to the same place in your work. The first build is a live *My Watch* panel in the existing Control Room with one saved operator profile, not a replacement for the Control Room or a second agent runtime.

## 1. The problem at the keyboard

An engineer working on a report learns an upstream change may invalidate the numbers. Responding matters; leaving the editor, finding an owner and the right thread, rebuilding the context, and checking later that somebody picked it up is avoidable coordination work. The colleague who needs a decision has the inverse problem: discovering who can act without pinging several people.

Watchstation should make that handoff observable without requiring either person to maintain another status board. It must also be safe to ignore when healthy. Quiet might mean nothing is owed, automation handled it, or the input stopped reporting. Those states must not look alike.

The game-HUD reference is the use of position, shape, and change to communicate state before someone reads a paragraph. It is not a map metaphor, artificial urgency, or decoration covering the work.

## 2. Roles and responsibilities

Design around decisions, not static job titles. The same person can be a contributor now and the release owner later. Effective responsibility comes from the work and its authoritative assignments, not from an inferred title or a chat transcript.

| Role in the work | What should be visible at a glance | What can require action |
| --- | --- | --- |
| Product lead | Outcome, schedule at risk, and viable options | Ship without the affected metric or move the date |
| Analyst | Definition that changed and the evidence for it | Confirm meaning or propose a correction |
| BI engineer | Impacted reports, validation state, and refresh window | Validate affected reports or request a hold |
| Release owner | Exact candidate, evidence, and release deadline | Approve, decline, or hold through the source system |
| Director or team lead | Capacity conflicts and uncovered responsibilities | Decide which commitment to displace or who can cover |
| Operator overseeing agents | Active work, verified outcomes, blocked runs, and source freshness | Intervene when a decision is owed and routed to them |

These are lenses on the same work, not six separate dashboards. A team summary is useful when it separates commitments, actual headroom, and who is qualified to take a handoff. Missing capacity is unknown, not free. Do not infer worker output or personal productivity from green dots, session duration, message volume, or whether someone is in focus mode.

## 3. Shared vocabulary

| Object | Meaning and ownership |
| --- | --- |
| Work item | A desired outcome, with stable source identity, current responsibility, progress, and next step. A run can be evidence for a work item; it is not the definition of the work. |
| Run or attempt | A source-owned execution record, possibly retried or assigned to a different worker. Closing the HUD does not affect it. |
| Observation | A source-backed fact, with where and when it was observed and freshness where available. An unreadable source is not a negative observation. |
| Attention item | A derived ask or update with a source reference, type, intended recipient or explicit unassigned state, evidence, and deadline or consequence if known. |
| Operator profile | Reviewable preferences for scope, presentation, and interruption. It is not a permission grant, authorization source, or employee activity report. |
| Receipt | Source evidence of what was done. Dismissing a notice is not a receipt, and showing a command is not evidence it ran. |

V0 may project these concepts from existing records and keep native IDs. Do not create a second work ledger or synthesize metadata simply to fill these fields. Model persisted preferences separately from authoritative execution and approve/merge state.

## 4. Attention policy

Every scan asks two separate questions:

1. **What does this person need to do?** Inform, consult, or approve; include the evidence and what happens if the work waits.
2. **Does it need to interrupt them now?** Weigh the actual consequence, time to act, current responsibility, and protected work. Importance is not urgency. The app must be able to explain why the item reached this person.

| Observed condition | Default treatment |
| --- | --- |
| Normal completion or verified recovery | Quiet inform. Record it once; don't break focus. Don't claim a recovery from a queued retry. |
| A decision or response is owed but has slack | Queue it with the next action and any source-backed deadline. |
| A person must make a judgment | Consult the responsible role unless no owner is known. Show the unresolved question, not a generic error. |
| An exact candidate awaits authorized review | Show the approval request and evidence link. Approval stays with the source system. |
| A real, time-critical failure the recipient can address | A future interrupt may break protected focus only under an explicit team rule. In V0, represent urgency in the panel; don't send external notifications. |
| Owner, impact, deadline, or source visibility is missing | Show the specific gap. If the owner is unknown, surface a routing exception, not an approval prompt to everyone. |

Eligibility, assignment, priority, and interruption are different decisions. Keep them separate in code and in the UI. The existing control plane decides whether the action is legal. Important merge/deploy gates stay human. Watchers can identify, correlate, and report evidence; they cannot approve a gate or take actions outside existing authorized controls.

Use stable source references to avoid duplicate items or notifications on refresh and reconnect. Preserve episode identity across repeated observations of the same issue; a new candidate requires fresh review. Later, group alerts across sources only when there is evidence of a shared incident or dependency, retain the contributors, and keep unrelated issues separate. V0 needs stable identity and reconnect handling for one source, not general-purpose cross-source correlation.

## 5. Onboard asynchronously and evolve safely

The eventual setup should ask for examples in ordinary language: “I own metric definitions. Ask me when the meaning changes. Don't interrupt for a retry unless publication is at risk.” A setup agent proposes the profile, shows examples of what would remain quiet, show up in the queue, or interrupt, and lets the person correct it without a meeting.

Seed from known assignments only where available; make unknowns and rule precedence visible. Operators can later correct cases like “Show the old and new definitions side by side” or “That alert could have waited.” Don't silently apply changes that affect other people's routing or organization-wide policy. Keep the profile independent of Teams identity, approval entitlements, and any future delivery permission.

V0 is intentionally simpler: one editable, local profile with explicit responsibilities or watched scope, view preferences, and protected focus. Use deterministic rules and sensible defaults. If the authoritative source does not support an assignment, let the user watch the item but do not imply it was assigned to them. No LLM onboarding is necessary to prove the interaction.

## 6. HUD and interaction sequence

- **Resting view:** Lead with what needs the operator, then what changed, while keeping routine running work and health peripheral. Make unknown, stale, and healthy-with-no-decisions distinguishable with text and shape, not color alone. Do not shift an item away while the person is reading it.
- **Drill down:** A row opens the source evidence for that exact run or candidate. Show what is confirmed, who can act, the next move, and any missing context. One step back restores the prior selection.
- **Act:** V0 opens the existing source action. Later, a person can express a handoff from the HUD and review the destination and message before sending to a tool such as Teams. The recipient sees the work state and the ask; the sender can tell whether it was picked up without chasing a thread.
- **Return:** The in-app panel supports keyboard open, drill-down, back and dismiss, and restores the launching control. The later desktop shell must restore the prior application and, where the OS permits, the same place in it. Neither path starts, stops, or modifies execution by being opened or closed.
- **Broader view:** Team work and upcoming capacity, and local/cloud fleet health, are deeper views. Don't force the operator to read them before answering a pending decision. A stale source cannot substantiate a current running count.

## 7. Fit with Agentic Dynamics

[Agentic Dynamics architecture](../../../ARCHITECTURE.md) and the [Control Room glance contract](../../research/control_room_ia.md) remain authoritative. PR #187 stabilizes the existing control semantics; this proposal consumes them, not a parallel runner or control store.

| Existing surface | Watchstation use |
| --- | --- |
| [Glance and events](../../../apps/control_room/routes/glance.py): `GET /api/glance`, `GET /api/events` | Compact snapshot and bounded change stream. Handle both durable epoch transitions and same-epoch health transitions. Treat reconnect snapshots as a baseline. |
| [Operations and run detail](../../../apps/control_room/routes/operations.py): `GET /api/operations`, `GET /api/runs/<run_id>` | Existing decision candidates and evidence. Distinguish a currently available action from an item the operator actually owes. |
| [Operations projection](../../../apps/control_room/services/operations.py) and [control status](../../../src/agentic_dynamics/control/control_status.py) | Preserve source-derived action eligibility, candidate binding, and unknown visibility. A legal cancel on an ordinary active run is not a pending decision. |

The stream is not a durable notification queue. Reconnects resynchronize from a fresh snapshot; ages and transport health are not proofs of work completion. If future delivery needs durable acknowledgments or cross-source correlation, design that independently of the execution log, with source references and a clear owner. Do not expose the full Control Room or Redis to make the desktop client work remotely; design authenticated, scoped access before remote use.

## 8. Build sequence and scope

### First PR: live My Watch, one saved profile

1. Add the narrow in-app HUD without replacing the Control Room's current home. Seed it from Glance and Operations; reuse the existing event wiring wherever compatible. Fetch run detail when the operator opens evidence.
2. Add the local profile and deterministic attention projection. Use supported source facts for decision candidates, and a distinct treatment for unassigned or unknown. Lead with genuine pending decisions; a routine run or failed row is not an approval.
3. Implement keyboard summon, inspect, back, and dismiss. Keep execution and approval outside the HUD. Show stale visibility promptly and recover through fresh snapshots.
4. Include focused automated checks and report what was verified against the actual UI and what was not run live.

**Out of this PR:** desktop integration, agent-assisted onboarding, Teams/DAG integrations, outbound notifications, new orchestration, and automatic approval, merge, or deployment. The first build is real against one existing Control Room source, even though broader sources and roles are deferred.

### Next slices

- **Desktop:** package the same view in a right-edge panel; establish per-OS global shortcut, placement, focus restoration, and a fallback where the desktop restricts these.
- **People and teams:** add async profile proposals, authoritative assignments, team coverage and capacity, and a common work reference across connected workflows.
- **Attention and channels:** add evidence-backed correlation and verified routing, then explicitly authorized delivery into existing tools. A background scan should run independently of the HUD, with auditable evidence for each interruption.

## 9. Acceptance and open decisions

| Scenario | Observable result |
| --- | --- |
| A fresh feed has no decision; a watcher confirms recovery; a runner goes stale | The three cases are visually distinguishable. Silence or stale is never rendered as “all clear.” |
| A current candidate needs approval, then is replaced | Evidence opens for the exact candidate. A receipt for the old candidate cannot satisfy the new one. |
| The stream reconnects with the same snapshot; worker health changes while epoch is unchanged | The same decision is not presented as new. Health still updates. |
| The operator toggles focus or selects a watched item with no known owner | Presentation changes, but no one gains authority. The missing assignment remains explicit. |
| The operator closes the HUD mid-run | Focus returns to the prior in-app control. No execution or approval state is changed. |

Two later decisions need evidence rather than assumptions: what the authoritative cross-tool assignment source will be, and what access model supports a desktop HUD without exposing sensitive operational data. The first implementation should not pretend either is solved.

Success is less status chasing, fewer avoidable app switches, and faster time to the right decision, **without more missed escalations or wrong approvals**. The deliverable is a usable build, not a workshop or a handoff exercise.
