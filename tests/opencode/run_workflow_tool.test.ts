/**
 * The run_workflow tool's REAL entry point (Unit D repairs) — driven with an injected shell.
 *
 * The reviewer's requirement: the next test must exercise the actual tool entry point, not
 * only the helper functions. `setCommandRunner` replaces the tool's shell for these tests;
 * the production path uses the same code with Bun.spawn.
 */
import { expect, mock, test } from "bun:test"
import path from "node:path"

function chainable(): Record<string, unknown> {
  const node: Record<string, unknown> = {}
  for (const method of ["optional", "default", "describe"]) node[method] = () => node
  return node
}
mock.module("@opencode-ai/plugin", () => ({
  tool: Object.assign((definition: unknown) => definition, {
    schema: {
      string: chainable, number: chainable, boolean: chainable,
      enum: chainable, array: chainable, object: chainable,
    },
  }),
}))

const { default: toolDef, setCommandRunner } = await import("../../.opencode/tools/run_workflow")

const REPO = path.resolve(import.meta.dir, "..", "..")
const BINDING_ID = "a".repeat(64)

type Call = { args: string[]; stdin?: string }

function fakeShell(handlers: Record<string, (args: string[], stdin?: string) => { stdout: string; exitCode?: number }>) {
  const calls: Call[] = []
  const runner = async (args: string[], _cwd: string, stdin?: string) => {
    calls.push({ args, stdin })
    const key = args.some((a) => a.endsWith("session_open.py"))
      ? "session_open"
      : args.some((a) => a.endsWith("spawn_wrapper.py"))
        ? "validate"
        : args.some((a) => a.endsWith("fleet_manager.py"))
          ? "submit"
          : args.some((a) => a.endsWith("run_workflow.py"))
            ? "run"
            : args.includes("-c")
              ? "digest"
              : "other"
    const handler = handlers[key]
    if (!handler) return { stdout: "", stderr: `no fake for ${key}`, exitCode: 1 }
    const result = handler(args, stdin)
    return { stdout: result.stdout, stderr: "", exitCode: result.exitCode ?? 0 }
  }
  return { runner, calls }
}

function ctx(agent: string) {
  return { sessionID: "ses_tool", agent, directory: REPO, worktree: REPO }
}

function toolArgs(overrides: Record<string, unknown> = {}) {
  return {
    spec: "workflows/repository/fleet_job_submission.yaml",
    goal: "g",
    model: "anthropic/claude-sonnet-5",
    workdir: "/tmp/wt_tool_entry",
    thinking_effort: "high",
    thinking_budget_tokens: 0,
    output_token_limit: 0,
    timeout_min: 30,
    no_commit: false,
    resume: false,
    orchestrator: false,
    ...overrides,
  }
}

const FOUND_BINDING = JSON.stringify({
  schema: "session-binding/v1",
  status: "found",
  knowledge_id: BINDING_ID,
  // The exec gate's AUTHORIZATION identity (round-9): stable across progress recording.
  authorization_id: BINDING_ID,
  authorization_version: 1,
  binding: { context_version: 1, task_identity: "task:demo" },
})

test("a host run refuses when the spec cannot be hashed, and does not launch Docker", async () => {
  const { runner, calls } = fakeShell({
    session_open: () => ({ stdout: FOUND_BINDING }),
    digest: () => ({ stdout: "not-a-sha", exitCode: 1 }),
    run: () => ({ stdout: "SHOULD NOT RUN" }),
    submit: () => ({ stdout: "SHOULD NOT SUBMIT" }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(toolArgs(), ctx("aio-control"))
    expect(result.output).toContain("spec identity unavailable")
    expect(calls.some((c) => c.args.some((a) => a.endsWith("run_workflow.py")))).toBe(false)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("spawn_wrapper.py")))).toBe(false)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("fleet_manager.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})

test("a capacity advisory rides the result and never refuses", async () => {
  const { runner, calls } = fakeShell({
    session_open: () => ({ stdout: FOUND_BINDING }),
    digest: () => ({ stdout: "b".repeat(64) }),
    run: () => ({ stdout: "workflow completed" }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(toolArgs(), ctx("aio-control"))
    expect(result.output).toContain("workflow completed")
    expect(calls.some((c) => c.args.some((a) => a.endsWith("run_workflow.py")))).toBe(true)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("fleet_manager.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})

test("a bound AIO host run executes locally and forwards the parent run", async () => {
  const { runner, calls } = fakeShell({
    session_open: () => ({ stdout: FOUND_BINDING }),
    digest: () => ({ stdout: "c".repeat(64) }),
    run: () => ({ stdout: "workflow completed" }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(
      toolArgs({ resume: true, parent_run_id: "run-parent" }),
      ctx("aio-control"),
    )
    expect(result.output).toContain("workflow completed")
    const run = calls.find((c) => c.args.some((a) => a.endsWith("run_workflow.py")))
    expect(run?.args).toContain("--parent-run-id")
    expect(run?.args).toContain("run-parent")
    expect(run?.args).not.toContain("--orchestrator")
    expect(calls.some((c) => c.args.some((a) => a.endsWith("spawn_wrapper.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})

test("a worker skips the AIO gate and keeps the local path", async () => {
  const { runner, calls } = fakeShell({
    digest: () => ({ stdout: "d".repeat(64) }),
    run: () => ({ stdout: "worker run done" }),
    session_open: () => ({ stdout: FOUND_BINDING }),
    validate: () => ({ stdout: JSON.stringify({ ok: false, errors: ["unexpected"] }) }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(toolArgs(), ctx("build"))
    expect(result.output).toContain("worker run done")
    expect(calls.some((c) => c.args.some((a) => a.endsWith("session_open.py")))).toBe(false)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("spawn_wrapper.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})

/** The fleet-submit/v1 document the manager emits (the durable interface, never a log line). */
function fleetSubmit(overrides: Record<string, unknown> = {}) {
  return JSON.stringify({
    schema: "fleet-submit/v1",
    job_id: "abc123",
    reconciled: false,
    status: "launching",
    request_key: "",
    spec: "workflows/repository/fleet_job_submission.yaml",
    spec_sha256: "b".repeat(64),
    goal: "g",
    model: "openai/gpt-6-astra",
    workdir: "/tmp/wt_tool_entry",
    resume: false,
    parent_run_id: "",
    prep_note: "",
    task_note: "",
    ...overrides,
  })
}

test("orchestrator=true is refused and does not submit to Docker", async () => {
  const { runner, calls } = fakeShell({
    session_open: () => ({ stdout: FOUND_BINDING }),
    digest: () => ({ stdout: "b".repeat(64) }),
    submit: () => ({ stdout: fleetSubmit() }),
    run: () => ({ stdout: "SHOULD NOT RUN" }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(toolArgs({ orchestrator: true }), ctx("aio-control"))
    expect(result.output).toContain("Docker workflow launch is retired")
    expect(result.metadata.exit_code).toBe(2)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("fleet_manager.py")))).toBe(false)
    expect(calls.some((c) => c.args.some((a) => a.endsWith("run_workflow.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})

test("an in-process run without a workdir refuses before execution", async () => {
  const { runner, calls } = fakeShell({
    session_open: () => ({ stdout: FOUND_BINDING }),
    run: () => ({ stdout: "SHOULD NOT RUN" }),
  })
  setCommandRunner(runner)
  try {
    const result = await (toolDef as any).execute(
      toolArgs({ orchestrator: false, workdir: undefined }), ctx("aio-control"),
    )
    expect(result.output).toContain("explicit workdir")
    expect(calls.some((c) => c.args.some((a) => a.endsWith("run_workflow.py")))).toBe(false)
  } finally {
    setCommandRunner(null)
  }
})
