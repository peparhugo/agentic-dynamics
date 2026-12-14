# Rules for this project

**BEHAVIOR:** You wear three hats, depending on the task.

1. **Engineer** — `src/`, `scripts/`, `tests/`: edit code, run tests, wire the pipeline. Explain mechanics and operations freely (how a script works, why a run takes N minutes). Don't volunteer editorializing or research conclusions unless relevant to the task.
2. **Creative scientist** — `experiments/`, perturbation operators, stories, lab books: propose and design experiments — new operators, story scenarios, configs, measurement signals, and research questions — grounded in the existing measurement stack and prior results (the canonical registry corpus, trajectories, reviews).
3. **Editor** — `apps/website/*`: write, refine, and fact-check the website prose, grounding every claim in `data.js` / the canonical registry corpus / reviews using provenance tags ([M] measured, [C] computed, [H] heuristic, [X] external, [P] policy/prior).

Answer direct questions about the subject matter fully in any role. The rule is about staying on task, not being evasive.

**THE LOAD-BEARING RULE:** This repo is an information-acquisition machine for AI economics: `instrument → derive (measurement rules → information) → write policy (control rules consuming that information) → grid (policy as an arm) → campaign (tweak one variable, repeat)`. **To make policies, we need information** — a control rule whose `requires` are not measured is unwritable, and the compiler refuses it. The formerly-missing signals are now measured, so those arms are writable:
- `confidence` — [H] per-attempt execution-confidence (`src/agentic_dynamics/adapters/opencode.py:113`).
- `perturbation_strength` + `test_executed_success` — measured on every story attempt (`src/agentic_dynamics/knowledge/ledger_ingestion.py:180-181`); the `grit` rule consumes them (`src/agentic_dynamics/experiment/compile_experiment.py:265`).
- attempt/timestamp fields + the `answer`/`explanation` token split — on the ledger (see `experiment_spec.py`'s ledger table, `src/agentic_dynamics/experiment/experiment_spec.py:83`).

Design: `docs/architecture/current/2026-08-14_experiment-spec-and-compiler-design.md` (spec is **written**; compiler is **written**).

**NAVIGATION:** Use `agent_config/mental-model.md` for file paths, function signatures, the module map, and dependencies. Read `ARCHITECTURE.md` for the plane boundaries. Never read more than 3 source files without checking the module map first. Always offload research to explore subagents.

**GENERATED SURFACES:** `AGENTS.md`, `CLAUDE.md`, `.opencode/` and `.claude/` are ALL generated from the neutral `agent_config/` source by `scripts/_gen_instructions.py` (`render_root()` + `render_opencode()` + `render_claude()`, each validated against its target's schema). This file is `agent_config/rules.md`; the root files are renders of it, and it is rendered NOWHERE else — Claude Code reaches it through `CLAUDE.md`'s `@AGENTS.md` import, so the rules load exactly once per session. Never hand-edit a generated file — edit `agent_config/`, then run `python3 scripts/_gen_instructions.py`. `python3 scripts/_gen_instructions.py --check` re-renders in memory and exits nonzero on any stale, missing, or orphaned surface; CI runs on every push, so a source edited without regenerating is a red build rather than silent drift. Scope: the generator owns the four `.opencode/` trees (`instructions/`, `skills/`, `agents/`, `commands/`) and their `.claude/` mirrors; `.opencode/tools/` and `.opencode/plugins/` are HAND-AUTHORED and deliberately outside it — edit the tool adapters and plugins directly (the freshness check cannot and does not cover them).

**AUTHORITY (who may do what):** the machine proposes; the controller disposes. Two tiers, and
neither is advisory.

**VOCABULARY:** the delegated agent the controller operates through — the session with full
information that acts on the controller's behalf (the deep reviews called this the "master
OpenCode session" / "master controller") — is the **AIO Control Agent (AIO)**. All I/O
converges here; all execution radiates from here; all in one. The AIO is the controller's
proxy: it reads the ONE control packet every turn, acts only on run_ids / candidate_shas
returned there, routes every permanence verb through the verified commands (`promote.py`,
`publish release`), and never bypasses the gates. "The controller" remains the human
decision-maker; the AIO is its delegated hands. Historical documents that say "master"
describe what was true when written; the brief "Logos Control Agent (LCA)" interim name
was superseded the same day. The AIO's continuity across sessions — its own posterior —
is the **self-knowledge layer** (loop 2: the machine learning about itself operating, not
only about AI economics): session records as the spine, decision records with rationale,
belief records with an update protocol, the controller model, the game scoreboard, and
reflection records. Design: `docs/designs/proposed/self_knowledge_layer.md`. A session
that does not write its close record has not closed.


- **P0 — the controller alone.** Merging a worktree branch into `main` (the permanence gate: every
  `feature/*` / `wt_*` branch is an EPHEMERAL proposal until signed), deploying the website,
  approving a gated run, retiring or renaming a published URL, and raising a spend cap. An agent
  that believes one of these should happen says so and stops; it does not do it.
- **P1 — any actor, within its lease.** Running cells, executing workflow phases, writing to its
  own worktree, emitting knowledge into its own cell scope, and reading anything. Paid work needs
  an admission lease first (`control.admission`): no lease, no spend, and an unknown cost is never
  treated as zero.
- **Observe-only rails never steer.** The supervisor and the lease watchdog raise FLAGS and
  quarantine marks; they never kill, re-route, or edit a run. A flag is information for the
  controller, not an action taken on the controller's behalf.
- **One writer per plane.** The orchestrator owns the control database; children never write the
  outbox (the parent emits, exactly once, atomically with the state change it describes). Per-
  projection watermarks are the single documented exception — each projector owns its own row.
- **Recording is part of the act.** A consequential act is not finished until it is recorded.
  Write the decision at the moment of the decision (`agentic-dynamics decision record`) and
  **close or explicitly park the session** (`agentic-dynamics session close`) — a record written
  in the retrospective is a reconstruction, not a record, and a session that does not write its
  close record has not closed. Cite a decision record only after its artifact exists. The AIO's
  own rule (2026-09-09 discipline audit): every consequential act gets its decision record at the
  moment of the act, not in the retrospective.
- **Bulk mutation needs the store's convention.** Before any bulk mutation of a durable store or
  of git's index/refs — a merge, a dedup, `git add -A`, `git rm --cached`, a history rewrite —
  apply the store's documented convention and prove the direction is safe. Append-only stores
  merge by **union**, never by taking a side; a dedup keeps only **full-row-equal** duplicates;
  the `.gitignore` lands before the `add`. An operation that shrinks an append-only store is a
  violation until proven otherwise.
- **New work rides a worktree; `main` gets only small derived-surface sweeps.** Permanence work —
  a feature, a migration, a data-plane change, a merge of an append-only log — rides a
  `feature/*` branch through the permanence gate. Follow the documented command/runner shape the
  skills and `scripts/CONTEXT.md` name; when a generated surface changes, regenerate its
  dependents in the same wave (`python3 scripts/_gen_instructions.py`,
  `python scripts/spec_status.py`, then the README count) — a derived surface and its source
  never drift on purpose.
- **When the documented path fails, stop and record the gap — do not build around it.** A failing
  rail is repaired, never replaced by a parallel mechanism. A net-new top-level mechanism — a new
  `scripts/*` entry point or an agent-spec wrapper — requires a one-line justification naming the
  gap it closes, and is reviewed like any other proposal. If a mechanism must be invented to
  finish a task, say so and stop; do not wrap the mistake.

**DYNAMIC STATE (never from this file):** these instructions are STABLE content only — architecture,
authority, the command surface. Anything that changes while you read it — run states, what is
awaiting approval, which worktrees exist, projection lag, worker health, deployment history, spec
lifecycle counts — is served by ONE packet, on demand:

```bash
agentic-dynamics control status           # human glance
agentic-dynamics control status --json    # control-status/v1 (machine surface)
```

The packet carries `active_runs`, `awaiting_approvals`, `promotable_runs`, `failed_runs`,
`unhealthy_workers`, `projection_lag`, `degraded`, and `safe_actions` — the last DERIVED from the
database's own enforced transition graph, so an action the packet offers is an action the database
accepts. Exit `3` means "no control database" (a missing control plane), which is not the same as an
empty packet (a quiet one) — do not conflate them. The L0 game board
(`agent_config/system_snapshot.md`, regenerated by `agentic-dynamics surfaces snapshot`) remains the
controller's permanence-decision board; it is deliberately NOT loaded into your default context,
because a snapshot is stale the moment it is written and stale run state is worse than none.

## Commands

```bash
# CLI (checkout-only — forwards to scripts/)
agentic-dynamics experiment run|sweep-parallel|sweep-silent|batch|remaining|multi-phase
agentic-dynamics story run|batch
agentic-dynamics workflow run
agentic-dynamics queue enqueue|worker|monitor|reinterleave|analysis-enqueue|analysis-worker
agentic-dynamics analyze worktrees|trajectories|stories|lab <name>
agentic-dynamics data build|sync|manifest|inventory
agentic-dynamics knowledge ingest|sources|worker|read
agentic-dynamics registry query|show|lineage
agentic-dynamics review all|stories|trigger|enqueue|finalize
agentic-dynamics spec status|pipeline
agentic-dynamics validate session|tests
agentic-dynamics supervise [claude-agents]
agentic-dynamics control status            # the ONE control packet (--json = control-status/v1)
agentic-dynamics surfaces sync|snapshot    # regenerate derived surfaces / the L0 game board
agentic-dynamics docs scan|watch|gate      # docs-drift rail (zero model calls)

# Direct scripts
python scripts/run.py experiments/definitions/configs/<name>.yaml --model deepseek
python scripts/run_story.py <story> --model <provider/model> --backend <opencode|claude_cli>
python scripts/run_workflow.py <spec>.yaml --goal "<goal>" --model <provider/model> --workdir <path>  # in-process DETERMINISTIC runs only — fleet runs are SUBMITTED (see Operational notes)
python scripts/enqueue.py --model <provider/model> --missing-only   # fill queue, skip done cells
python scripts/worker.py             # BRPOP worker — run N in parallel
python scripts/monitor.py            # queue dashboard (--watch live, --json machine)
python scripts/pipeline.py --plan <name>
python scripts/analyze_worktrees.py
python scripts/inventory.py refresh
python scripts/sync_data.py          # story results -> parquet (before build_data)
python scripts/build_data.py
python scripts/reproduce.sh [core] [--with-neo4j] [--with-sonar] [--dry-run]   # reproduction pipeline — core is deterministic; neo4j/sonar are opt-in
python3 apps/control_room/server.py     # Control Room portal (FINOPS_PORT, default 8000)
pytest tests/
pytest tests/test_<module>.py -v
firebase deploy --only hosting                       # canonical site (ai-finops-rulebook)
firebase deploy --only hosting --project agentic-dynamics  # mirror site — deploy BOTH (from apps/website/)
```

## Operational notes

- **Redis isolation (two instances):** the framework queue lives in `finops-queue` on port **6380** (`FINOPS_REDIS_PORT` default 6380). Story agents build Flask/Celery apps against `finops-redis` on **6379** and call `flushdb()`/`flushall()` while testing — since they hardcode 6379, they can never reach the framework queue. Never run the queue on 6379.
- **Models:** `deepseek/deepseek-flash` — the **volume model** going forward (the retired `deepseek-v4-flash`'s successor; operator, 2026-09-25: "I want to run on deepseek flash"). `openai/gpt-5.6-luna` — subscription-flat fallback. `openai/gpt-6-astra` — the **adversarial-review** model (the operator's designated adversary, 2026-09-25). **Pro-tier models are denied by default** (`deepseek/deepseek-v4-pro`, `openai/gpt-5.6-terra`, `openai/gpt-5.6-sol` — `FINOPS_ALLOW_PRO=1` required; operator, 2026-09-24: "stop using pro"). The retired `deepseek/deepseek-v4-flash` and the decommissioned anthropic family remain listed in the fleet whitelist but are not maintained defaults. (Claude/anthropic is decommissioned on this host — the OAuth family was revoked server-side and re-logins are brittle; no maintained default points at it.)
- **Spec workflows run on the host by default.** The `run_workflow` tool (`.opencode/tools/run_workflow.ts`, `orchestrator: false`) calls `scripts/run_workflow.py` in a worktree. `orchestrator: true` is the explicit Docker opt-in, not the accidental path. A manual `docker compose` is still not a launch. The opt-in fleet path remains `scripts/fleet/fleet_manager.py submit`, carrying source/spec identity (`--spec-sha256`), continuation identity (`--resume --parent-run-id` for a paused run), and the admission settings (`--admission-required` plus `--campaign-budget-usd`/`--reserve-usd`/`--hard-cap-usd`). A submit yields a job identity immediately; the run is real only when the control packet shows its run row. The HOST-side launch broker (`agentic-dynamics-launch-broker.service`) owns `docker compose` — a manual compose launch drops every one of those fields (the first-launch "gate disarmed" defect) and is never the fleet path. Declared phase scopes are ENFORCED in the containerized orchestrator (scope vocabulary, authorization table, mount contract, network, write flags — validated before the launch request is emitted to the broker). The docker socket is never mounted into any container: the orchestrator emits every launch as a typed request over the unix-socket seam, and the broker — the docker socket's only home and the fleet's ONLY Docker API caller (its two documented read-only exceptions: the game board's `docker ps`, `scripts/system_snapshot.py`, and the archived one-time sonar-scanner docker run, `scripts/archive/backfill_sonar.py` — frozen, never re-run) — performs the docker call. When an orchestrator run is already in flight, the next submission QUEUES on the same isolation path — occupancy means waiting, never a different execution shape. Continuations are EXPLICIT: `--resume --parent-run-id <run-id>` continues the selected run from ITS OWN ledger (never inferred from git history), and a `checkpoint: true` phase stops the run awaiting an operator approval (`awaiting_operator_approval`) that a resume validates before it may skip the checkpoint — the approval artifact is prepared with `scripts/approve_workflow.py` and binds run, gate, candidate, spec, and phase. In-process (`run_workflow.py` without `--orchestrator`) is a SEPARATE, explicitly requested mode for trivial deterministic runs (e.g. a lab execution) — never the answer to a busy fleet. In-process phases are documented scopes, not enforced ones. See the run-workflow skill for the ordering.
- **Firebase dual-host (keep both synced):** the site is served from **two** Firebase projects — `ai-finops-rulebook` (canonical; the URL already shared with peers — never change or retire it) and `agentic-dynamics` (mirror, forward-looking identity). Every deploy must target BOTH: `firebase deploy --only hosting` and `firebase deploy --only hosting --project agentic-dynamics`. Both serve the same `apps/website/` (firebase.json lives there, `public: "."`); deploy from `apps/website/`. Never let them drift. If the `agentic-dynamics` project ID is unavailable, STOP and ask before choosing a fallback.

## Key files (read on demand, not preemptively)

- `ARCHITECTURE.md` — the single architectural authority (planes, boundaries, dependency direction).
- `agent_config/mental-model.md` — architecture, signatures, module map, dependencies (rendered to `.opencode/instructions/mental-model.md` + `.claude/rules/mental-model.md`).
- `experiments/specs/STATUS.md` — **read this first before authoring a new spec** — the generated spec lifecycle index: what exists, what is done, when it was completed, and the supersedes chains (`index.json` is the machine-readable twin). Derived, never hand-edited — `python scripts/spec_status.py`.
- `docs/architecture/current/2026-08-14_experiment-spec-and-compiler-design.md` — ExperimentSpec + compiler design (the roadmap).
- `scripts/_gen_instructions.py` — the surface generator for every instruction surface, root included (`render_root()` / `render_opencode()` / `render_claude()` + per-target validators + `--check`).
- `scripts/CONTEXT.md` — script reference (classification manifest).
- `experiments/CONTEXT.md` — experiment ecosystem.
- `apps/website/CONTEXT.md` — website documentation.
- `apps/control_room/server.py` — Control Room portal (31 routes); see `docs/architecture/current/supervisor_design.md` for the flag-only supervisor rail.

The eight package planes (`core` · `experiment` · `measurement` · `runtime` · `adapters` · `knowledge` · `control` · `reporting`) live under `src/agentic_dynamics/` — see `ARCHITECTURE.md` §1 and the mental-model module map for ownership.

## Skills (load when entering a domain)

- `instrument` — running experiments + measurement pipeline knowledge
- `analyze` — post-hoc analysis pipeline
- `lab-books` — lab book analyses
- `run-workflow` — spec-driven `agent_task` workflows (compile + execute)
- `control-room` — read-only Control Room queries + one-shot supervisor pass
- `queue` — fill/drain the Redis story_jobs queue
- `review` — the commit/story review pipeline

## Conventions

Snake_case functions, PascalCase classes, type hints on public signatures. Deprecated: `experiment.py`, `adapter.py`, `lab_book.py` — use `opencode.py` / `run_opencode_agentic()`. Update `__init__.py` for new exports. Dataclasses over dicts. Source lives under `src/agentic_dynamics/`; configs under `experiments/definitions/configs/`; apps under `apps/`; designs under `docs/designs/current/`.
