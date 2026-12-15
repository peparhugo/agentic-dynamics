import { tool } from "@opencode-ai/plugin"

export const AIO_AGENT = "aio-control"
export type CommandResult = { stdout: string; stderr: string; exitCode: number }
export type CommandRunner = (args: string[], cwd: string) => Promise<CommandResult>

async function defaultCommandRunner(args: string[], cwd: string): Promise<CommandResult> {
  const proc = Bun.spawn(args, { cwd, stdout: "pipe", stderr: "pipe", stdin: "ignore" })
  const [stdout, stderr, exitCode] = await Promise.all([
    new Response(proc.stdout).text(),
    new Response(proc.stderr).text(),
    proc.exited,
  ])
  return { stdout, stderr, exitCode }
}

let commandRunner: CommandRunner = defaultCommandRunner

/** Test seam: drive the tool's real entry point without launching anything. */
export function setCommandRunner(runner: CommandRunner | null): void {
  commandRunner = runner ?? defaultCommandRunner
}

export function isAioAgent(agent: string): boolean {
  return agent?.trim() === AIO_AGENT
}

type Identity = {
  native_session_id: string
  agent: string
  binding_id: string
  task_revision: number
  context_version: number
  task_identity: string | null
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

/** Read only native context and session_open output. Never take identity from tool args. */
export function toolBindingGate(
  agent: string, sessionID: string, stdout: string,
): { identity: Identity | null; refuse: string } {
  if (!isAioAgent(agent)) return { identity: null, refuse: "" }
  const id = sessionID?.trim()
  if (!id) return { identity: null, refuse: "Missing native session identity." }

  let report: unknown
  try {
    report = JSON.parse(stdout)
  } catch {
    return { identity: null, refuse: "Unreadable AIO binding report." }
  }
  if (!record(report) || report.status !== "found" || !record(report.binding)) {
    return { identity: null, refuse: `No durable AIO binding for ${id}.` }
  }
  const binding = report.binding
  if ((report.native_session_id !== undefined && report.native_session_id !== id) ||
      (binding.native_session_id !== undefined && binding.native_session_id !== id) ||
      (binding.resolved_agent !== undefined && binding.resolved_agent !== AIO_AGENT)) {
    return { identity: null, refuse: "AIO binding does not match the native session and agent." }
  }

  // Only a legacy report lacks BOTH authorization fields. Never repair half an
  // authorization identity with progress metadata from a different epoch.
  const legacy = !("authorization_id" in report || "authorization_version" in report ||
    "authorization_id" in binding || "authorization_version" in binding)
  const context = binding.context_version
  const auth = legacy ? report.knowledge_id : report.authorization_id ?? binding.authorization_id
  const revision = legacy ? context : report.authorization_version ?? binding.authorization_version
  if (typeof auth !== "string" || !auth.trim() ||
      typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 1 ||
      typeof context !== "number" || !Number.isSafeInteger(context) || context < 1) {
    return { identity: null, refuse: "Invalid AIO binding identity or revision." }
  }
  return {
    identity: {
      native_session_id: id, agent: AIO_AGENT, binding_id: auth.trim(),
      task_revision: revision, context_version: context,
      task_identity: typeof binding.task_identity === "string" ? binding.task_identity.trim() || null : null,
    },
    refuse: "",
  }
}

// Keep these in the input schema so a client cannot silently strip an old
// idempotency or financial constraint and then launch an unconstrained job.
const unsupported = "Unsupported on the host. Supplying this option refuses the run."
const fleetOnly = {
  request_key: tool.schema.string().optional().describe(unsupported),
  admission_required: tool.schema.boolean().optional().describe(unsupported),
  campaign_budget_usd: tool.schema.number().optional().describe(unsupported),
  campaign_concurrency: tool.schema.number().optional().describe(unsupported),
  admission_reserve_usd: tool.schema.number().optional().describe(unsupported),
  admission_hard_cap_usd: tool.schema.number().optional().describe(unsupported),
}

function refuse(output: string, execution_mode = "host") {
  return { output, metadata: { exit_code: 2, execution_mode } }
}

export default tool({
  description: "Run an authorized workflow on the host in an explicit git worktree. No fleet queue, automatic retries or container isolation. Paid work requires admission through the runner's environment.",
  args: {
    spec: tool.schema.string().describe("Path to an ExperimentSpec or workflow-v1 YAML"),
    goal: tool.schema.string().describe("Feature/task prompt (substituted for {goal})"),
    model: tool.schema.string().describe("provider/model id"),
    workdir: tool.schema.string().optional().describe("Required host git worktree path; never created automatically."),
    backend: tool.schema.enum(["opencode", "claude_cli"]).optional().describe("Default: auto"),
    thinking_effort: tool.schema.string().optional().default("high"),
    thinking_budget_tokens: tool.schema.number().optional().default(0),
    output_token_limit: tool.schema.number().optional().default(0),
    timeout_min: tool.schema.number().optional().default(30).describe("Per-phase timeout in minutes"),
    no_commit: tool.schema.boolean().optional().default(false),
    resume: tool.schema.boolean().optional().default(false),
    parent_run_id: tool.schema.string().optional().describe("Together with resume=true, continue this specific run."),
    orchestrator: tool.schema.boolean().optional().default(false).describe("True refuses: Docker workflow launch is retired."),
    ...fleetOnly,
  },
  async execute(args, ctx) {
    if (args.orchestrator) return refuse("Docker workflow launch is retired. No job was queued.", "retired")
    const invalid = (Object.keys(fleetOnly) as (keyof typeof fleetOnly)[])
      .filter(key => args[key] !== undefined)
    if (invalid.length) {
      return refuse(`Host execution cannot honor ${invalid.join(", ")}. Verify required guarantees before proceeding.`)
    }
    if (!args.workdir?.trim()) return refuse("Host runs need an explicit workdir.")
    const parent = args.parent_run_id?.trim()
    if (args.resume ? !parent : args.parent_run_id !== undefined) {
      return refuse("A continuation requires resume=true and a non-empty parent_run_id together.")
    }

    let aio: Identity | null = null
    if (isAioAgent(ctx.agent)) {
      if (!ctx.sessionID?.trim()) return refuse("Missing native session identity.")
      const read = await commandRunner([
        "python3", "scripts/session_open.py", "--binding", "--native-session-id", ctx.sessionID, "--json",
      ], ctx.directory)
      if (read.exitCode !== 0) return refuse(`AIO binding read failed (exit ${read.exitCode}).`)
      const gate = toolBindingGate(ctx.agent, ctx.sessionID, read.stdout)
      if (gate.refuse) return refuse(gate.refuse)
      aio = gate.identity
    }

    // This is a preflight observation, not an assertion of broker-verified identity.
    const digest = await commandRunner([
      "python3", "-c", "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())", args.spec,
    ], ctx.directory)
    const specSha = digest.stdout.trim()
    if (digest.exitCode !== 0 || !/^[a-f0-9]{64}$/.test(specSha)) {
      return refuse(`spec identity unavailable for ${args.spec}; refusing to run without the source digest.`)
    }
    const flags = [
      "--spec", args.spec, "--goal", args.goal, "--model", args.model, "--workdir", args.workdir,
      "--thinking-effort", args.thinking_effort,
      "--thinking-budget-tokens", String(args.thinking_budget_tokens),
      "--output-token-limit", String(args.output_token_limit),
      "--timeout", String(args.timeout_min * 60),
    ]
    if (args.backend) flags.push("--backend", args.backend)
    if (args.no_commit) flags.push("--no-commit")
    if (parent) flags.push("--resume", "--parent-run-id", parent)
    const result = await commandRunner(["python3", "scripts/run_workflow.py", ...flags], ctx.directory)
    const output = result.stdout.trim()
    const error = result.stderr.trim()
    return {
      output: result.exitCode === 0
        ? output || "Workflow outcome unknown: no runner output. Check the control packet before any retry."
        : [output, error].filter(Boolean).join("\n") || `run_workflow failed (exit ${result.exitCode})`,
      metadata: {
        exit_code: result.exitCode, execution_mode: "host", spec: args.spec, spec_sha256: specSha,
        model: args.model, workdir: args.workdir, resume: args.resume, parent_run_id: parent ?? "",
        aio, timestamp: new Date().toISOString(),
      },
    }
  },
})
