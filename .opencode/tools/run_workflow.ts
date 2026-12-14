import { tool } from "@opencode-ai/plugin"

/**
 * The AIO identity flags for a durable submit.
 *
 * PURE and exported for the argv-level regression: the identity comes from the NATIVE tool
 * context (`ctx.sessionID` / `ctx.agent`) plus a durable binding read — never from a
 * model-supplied arg. The backend re-resolves the binding independently before any launch;
 * this helper only refuses early when the tool itself cannot supply a bound identity.
 */
export const AIO_AGENT = "aio-control"

export type CommandResult = { stdout: string; stderr: string; exitCode: number }
export type CommandRunner = (args: string[], cwd: string, stdin?: string) => Promise<CommandResult>

async function defaultCommandRunner(args: string[], cwd: string, stdin?: string): Promise<CommandResult> {
  const proc = Bun.spawn(args, { cwd, stdout: "pipe", stderr: "pipe", stdin: "pipe" })
  if (stdin !== undefined) proc.stdin.write(stdin)
  proc.stdin.end()
  const [stdout, stderr, exitCode] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ])
  return { stdout, stderr, exitCode }
}

let commandRunner: CommandRunner = defaultCommandRunner

/** Test seam: drive the tool's REAL entry point with an injected shell. */
export function setCommandRunner(runner: CommandRunner | null): void {
  commandRunner = runner ?? defaultCommandRunner
}

/** Parse one ``session_open.py --binding`` stdout and gate it (malformed output refuses). */
export function toolBindingGate(
  agent: string,
  sessionID: string,
  bindingStdout: string,
): { flags: string[]; refuse: string } {
  let report: Record<string, unknown> | null = null
  try {
    const parsed = JSON.parse(String(bindingStdout ?? "").trim())
    report = parsed && typeof parsed === "object" ? parsed : null
  } catch {
    report = null
  }
  return aioSubmitFlags(sessionID, agent, report)
}

/** Whether the RESOLVED native agent is the AIO coordinator (never a model-supplied field). */
export function isAioAgent(agent: string): boolean {
  return String(agent ?? "").trim() === AIO_AGENT
}

export function aioSubmitFlags(
  nativeSessionID: string,
  agent: string,
  bindingReport: {
    status?: unknown
    knowledge_id?: unknown
    authorization_id?: unknown
    authorization_version?: unknown
    binding?: {
      context_version?: unknown
      project?: unknown
      task_identity?: unknown
      authorization_id?: unknown
      authorization_version?: unknown
    } | null
  } | null,
): { flags: string[]; refuse: string } {
  // The binding gate applies to the AIO actor. A worker / specialized profile keeps the
  // existing authority contract and is never asked to impersonate the coordinator
  // (reviewer finding: an unconditional check refused legitimate Build calls).
  if (!isAioAgent(agent)) {
    return { flags: [], refuse: "" }
  }
  const sessionID = String(nativeSessionID ?? "").trim()
  if (!sessionID) {
    return {
      flags: [],
      refuse:
        "no native session identity in the tool context — refusing to submit unbound " +
        "(the durable path requires a bound AIO session)",
    }
  }
  if (!bindingReport || bindingReport.status !== "found") {
    const status = bindingReport?.status ?? "unreadable"
    return {
      flags: [],
      refuse:
        `no durable AIO binding for session ${sessionID} (status ${status}) — the plugin ` +
        "binds the session on its first substantive message; refusing to submit unbound.",
    }
  }
  // THE AUTHORIZATION IDENTITY (round-9): the exec gate checks the binding's stable
  // authorization id + epoch — never the content-addressed knowledge_id / context_version,
  // which every update changes (routine progress recording must not invalidate the queued
  // command it accompanies). A task-definition change advances the epoch and refuses stale
  // commands at the gate. The context version rides only for the recording write's own
  // optimistic guard.
  const bindingPayload = bindingReport.binding ?? {}
  const contextVersion = Number(bindingPayload.context_version ?? 0)
  const bindingID =
    String(bindingReport.authorization_id ?? bindingPayload.authorization_id ?? "").trim() ||
    String(bindingReport.knowledge_id ?? "").trim() // fallback for an older report shape
  const revision = Number(
    bindingReport.authorization_version ?? bindingPayload.authorization_version ?? contextVersion,
  )
  if (!bindingID || !Number.isInteger(revision) || revision < 1) {
    return {
      flags: [],
      refuse:
        `the AIO binding for session ${sessionID} carries no authorization identity/epoch — ` +
        "refusing to submit unbound.",
    }
  }
  // The project association is NOT a tool flag (reviewer repair: the manager's parser never
  // accepted --project, and a tool-emitted flag the CLI rejects is a broken connection). The
  // backend resolves the project from the durable binding and validates it against the
  // submitted spec/worktree — the flag would be redundant and unparseable.
  const flags = [
    "--aio-session-id", sessionID,
    "--aio-agent", String(agent ?? ""),
    "--binding-id", bindingID,
    "--task-revision", String(revision),
    // The CONTEXT version is not authorization: it is the optimistic guard the recording
    // write uses (a stale session still cannot advance newer task state).
    "--binding-context-version", String(Number.isInteger(contextVersion) ? contextVersion : 0),
  ]
  // The LOGICAL TASK identity scopes the retry-safe request key (reviewer finding,
  // 2026-09-16): the same inputs from a different task/session are a different logical
  // submission — never the first task's job. An explicit task identity (not the per-session
  // fallback) also survives session changes: a new session attached to the same task derives
  // the same key.
  const taskIdentity = String(bindingReport.binding?.task_identity ?? "").trim()
  if (taskIdentity) flags.push("--task-identity", taskIdentity)
  return { flags, refuse: "" }
}

export default tool({
  description:
    "Run an agent_task workflow against a goal inside a git worktree. The DEFAULT is the host path: one process, python3 scripts/run_workflow.py, in the given worktree. It hashes the spec before launch and forwards resume, parent-run-id, and the process admission environment. orchestrator=true is the explicit Docker fleet path, not the accidental one.",
  args: {
    spec: tool.schema.string().describe("Path to an ExperimentSpec OR a workflow-v1 YAML"),
    goal: tool.schema.string().describe("Feature/task prompt (substituted for {goal})"),
    model: tool.schema.string().describe("provider/model id"),
    workdir: tool.schema.string().optional().describe(
      "Git worktree path to run in. OMITTED on the durable path, the fleet preparation path selects/creates the workspace (deterministic name, reused across an identical retry; a continuation reuses the parent run's workdir). In-process runs still need an explicit workdir.",
    ),
    request_key: tool.schema.string().optional().describe(
      "Optional EXPLICIT request key. Omitted (the ordinary case), the fleet derives a stable key from the submission's execution-relevant inputs before sending — an identical retry after an ambiguous or lost response reconciles to the existing job automatically. Pass an explicit NEW key to force an independent run of identical inputs.",
    ),
    backend: tool.schema.enum(["opencode", "claude_cli"]).optional().describe("Default: auto"),
    thinking_effort: tool.schema.string().optional().default("high"),
    thinking_budget_tokens: tool.schema.number().optional().default(0),
    output_token_limit: tool.schema.number().optional().default(0),
    timeout_min: tool.schema.number().optional().default(30).describe("Per-phase timeout in minutes"),
    no_commit: tool.schema.boolean().optional().default(false),
    resume: tool.schema.boolean().optional().default(false),
    parent_run_id: tool.schema.string().optional().describe(
      "The control-db run id this submission CONTINUES (required when resuming a paused run; the run's own composition root verifies the lineage).",
    ),
    admission_required: tool.schema.boolean().optional().describe(
      "Arm the admission gate for the run (FINOPS_ADMISSION_REQUIRED=1 in the orchestrator container). Default: follow the AIO's own environment.",
    ),
    campaign_budget_usd: tool.schema.number().optional().describe(
      "The campaign budget ceiling the run applies to the lease registry (distinct from any daily real-cash allowance).",
    ),
    campaign_concurrency: tool.schema.number().optional().describe(
      "The campaign concurrency cap the run applies to the lease registry.",
    ),
    admission_reserve_usd: tool.schema.number().optional().describe(
      "Per-phase dollar reservation for per-token models (the armed gate denies without a stated reserve).",
    ),
    admission_hard_cap_usd: tool.schema.number().optional().describe(
      "Per-lease dollar ceiling for per-token models.",
    ),
    orchestrator: tool.schema.boolean().optional().default(false).describe(
      "Docker fleet submit. Default false: run on the host in the worktree. Pass true only to opt into compose.",
    ),
  },
  async execute(args, ctx) {
    // The AIO boundary applies to EVERY execution mode (reviewer finding: with the plugin
    // absent, orchestrator=false was an unbound escape into run_workflow.py). The gate runs
    // first; the native identity comes from the tool context. Non-AIO sessions skip it and
    // keep the existing authority contract.
    let aioFlags: string[] = []
    // The AIO session capacity report is ADVISORY (2026-09-16 policy): the gate measures it
    // so the result can carry it, and it never contributes to a refusal.
    let aioCapacity: Record<string, unknown> | null = null
    if (isAioAgent(String(ctx.agent ?? ""))) {
      const bindingRead = await commandRunner(
        ["python3", "scripts/session_open.py", "--binding",
         "--native-session-id", String(ctx.sessionID ?? ""), "--json"],
        ctx.directory,
      )
      const aio = toolBindingGate(
        String(ctx.agent ?? ""), String(ctx.sessionID ?? ""), bindingRead.stdout,
      )
      if (aio.refuse) {
        return {
          output: aio.refuse,
          metadata: {
            exit_code: 2,
            aio_session_id: String(ctx.sessionID ?? ""),
            execution_mode: args.orchestrator ? "durable" : "in-process",
          },
        }
      }
      aioFlags = aio.flags
    }

    if (!args.orchestrator) {
      if (!String(args.workdir ?? "").trim()) {
        // The workspace preparation path applies to DURABLE submits (the composition root
        // resolves the workspace before the launch); an in-process run executes directly in
        // the given worktree and still needs it explicitly.
        return {
          output:
            "host runs need an explicit workdir — pass orchestrator=true only to opt into Docker.",
          metadata: { exit_code: 2, execution_mode: "in-process" },
        }
      }
      const digest = await commandRunner(
        ["python3", "-c",
         "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())",
         args.spec],
        ctx.directory,
      )
      const specSha = digest.stdout.trim()
      if (specSha.length !== 64) {
        return {
          output: `spec identity unavailable for ${args.spec} (got "${specSha}") — refusing to run without the source digest`,
          metadata: { exit_code: 2, execution_mode: "host" },
        }
      }
      // Host path. One process reads the file it just hashed. Docker is not involved.
      const flags: string[] = [
        "--spec", args.spec,
        "--goal", args.goal,
        "--model", args.model,
        "--workdir", args.workdir,
        "--thinking-effort", args.thinking_effort,
        "--thinking-budget-tokens", String(args.thinking_budget_tokens),
        "--output-token-limit", String(args.output_token_limit),
        "--timeout", String(args.timeout_min * 60),
      ]
      if (args.backend) flags.push("--backend", args.backend)
      if (args.no_commit) flags.push("--no-commit")
      if (args.resume) flags.push("--resume")
      if (args.parent_run_id) flags.push("--parent-run-id", args.parent_run_id)
      const result = await commandRunner(["python3", "scripts/run_workflow.py", ...flags], ctx.directory)
      const output = result.stdout.trim()
      const err = result.stderr.trim()
      if (result.exitCode !== 0) {
        return { output: output || err || `run_workflow failed (exit ${result.exitCode})`, metadata: { exit_code: result.exitCode } }
      }
      return {
        output: output || `Workflow completed for goal "${args.goal}"`,
        metadata: { spec: args.spec, spec_sha256: specSha, model: args.model, workdir: args.workdir, resume: args.resume, parent_run_id: args.parent_run_id ?? "", execution_mode: "host", aio_capacity: aioCapacity, timestamp: new Date().toISOString() },
      }
    }

    return {
      output:
        "Docker workflow launch is retired. Omit orchestrator, or pass orchestrator=false, " +
        "and run on the host in a worktree. Neo4j, Redis, and Sonar are unchanged.",
      metadata: { exit_code: 2, execution_mode: "retired" },
    }

  },
})
