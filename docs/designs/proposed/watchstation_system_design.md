---
status: proposed
---

# Watchstation: attention at the handoff

**Keep work moving without making people chase it.** The scarce resource is not agent capacity; it is human attention at the handoff. Watchstation is a proposed coordination and attention layer for people, agents, and automations. The hub makes work and pending decisions visible. The HUD lets an operator inspect or act without leaving the work in front of them.

## The work is primary

A task has an outcome, an owner or explicit unassigned state, evidence, dependencies, and a next step. Runs and chats are attempts or evidence, not the task itself. Work continues independently of the HUD. Colleagues see the state needed to coordinate, not private transcripts or personal activity scores. Existing source systems remain the records of execution, approvals, and release state.

## Operator contract

For a given change, answer: **What is needed from whom, by when, and what happens if they do nothing?** An inform leaves a quiet trace; a consult asks a specific question; an approval identifies what is being authorized and links to the evidence. Being eligible to act does not make an action owed, urgent, or assigned to the viewer. Missing ownership is a routing exception, not a reason to ask everyone. Missing evidence stays unknown; do not infer that a run succeeded, a retry happened, or an operator approved a candidate.

People can asynchronously describe what they own, what they want in view, and what should interrupt them. A future agent can propose a profile and preview it against example events; the operator can review and evolve it. Role and current responsibility are distinct: an engineer in focused work is not necessarily the engineer on release duty. Preferences affect attention, never approval authority or team escalation policy. Only a time-critical exception the recipient can act on should break protected focus. Important merge and deploy gates remain human-owned in the source system.

**Synthetic example:** A metric change threatens a scheduled report. The analyst gets the definition question; the BI engineer sees which reports to check; the release owner alone gets the hold decision. If multiple signals point to one dependency, show one issue with its sources. A director gets involved only if resolving it requires a capacity tradeoff. A watcher-handled retry stays quiet when supported by evidence. Losing visibility is distinct from having no work owed.

## HUD interaction

Summon, act, return. A compact right-edge view keeps the current workspace visible. Lead with the ask ("Review this candidate before release"), not the alert category. Make three states distinguishable without relying on color alone: no decision owed, automation handled a routine event, and a source is stale or unknown. Drill into one evidence view on demand. Dismissal returns focus and stops nothing. The game HUD influence is legibility and changes visible at a glance, not a theme that adds visual noise.

## Fit with Agentic Dynamics

[Agentic Dynamics architecture](../../../ARCHITECTURE.md) and the [Control Room glance contract](../../research/control_room_ia.md) remain authoritative. On the checked post-stabilization baseline, the [glance routes](../../../apps/control_room/routes/glance.py) provide the compact projection and a bounded update stream with both control-epoch changes and health transitions. The [operations routes](../../../apps/control_room/routes/operations.py) provide decision candidates and per-run evidence. Reuse them; do not add a runner, authoritative decision store, or parallel approval path.

Use initial and reconnect snapshots as baselines. A repeated snapshot is not a new decision; a changed candidate is a new review. Track source availability independently of durable control changes. Keep operator preferences outside the orchestrator-owned control database. The HUD does not execute a merge or deployment, and its read model never makes an approval legal.

## Implementation sequence

1. **First PR: live My Watch, one saved profile.** Add a keyboard-friendly in-app panel to the existing Control Room without replacing its resting screen. Use Glance and events for the compact view and updates; use Operations for eligible decision candidates and run detail for evidence. Persist a single editable operator profile and use deterministic presentation rules. No external notifications or new account system. Do not invent consults or recipient bindings when inputs are unavailable.
2. **Desktop shell.** Reuse that panel in a right-edge overlay with a global summon shortcut and reliable focus restoration. Keep processing independent of the window's lifetime.
3. **Broader coordination.** Add agent-assisted onboarding, a shared work view across people and local/cloud agents, source adapters, cross-source grouping, and explicit routing for outbound messages. Validate each source and escalation path before enabling interruption.

For the first implementation, verify that a healthy feed with no decision, a handled event, and a stale feed look different; that a fresh approval links to the exact candidate; that reconnects do not duplicate items; and that focus preferences do not change authorization. These are implementation checks, not a separate handoff exercise. Success is a usable build that reduces status chasing and app switching without increasing missed decisions or unsafe approvals.
