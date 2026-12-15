/** Exercise the real tool with an allowlisted fake shell; no agent or queue access. */
import { afterEach, expect, mock, test } from "bun:test"
import path from "node:path"

function chainable(): Record<string, unknown> {
  const node: Record<string, unknown> = {}
  for (const method of ["optional", "default", "describe"]) node[method] = () => node
  return node
}
mock.module("@opencode-ai/plugin", () => ({
  tool: Object.assign((definition: unknown) => definition, {
    schema: { string: chainable, number: chainable, boolean: chainable, enum: chainable },
  }),
}))

const { default: toolDef, setCommandRunner } = await import("../../.opencode/tools/run_workflow")
const REPO = path.resolve(import.meta.dir, "..", "..")
const BINDING = JSON.stringify({
  status: "found", native_session_id: "ses_tool", authorization_id: "a".repeat(64),
  authorization_version: 1, binding: { context_version: 4, task_identity: "task:demo" },
})
const SHA = "c".repeat(64)
const args = {
  spec: "workflows/repository/fleet_job_submission.yaml", goal: "a goal with spaces",
  model: "deepseek/deepseek-flash", workdir: "/tmp/work tree", thinking_effort: "high",
  thinking_budget_tokens: 0, output_token_limit: 0, timeout_min: 30, no_commit: false,
  resume: false, orchestrator: false,
}

function shell(overrides: Record<string, { stdout: string; exitCode?: number; stderr?: string }> = {}) {
  const calls: string[][] = []
  const responses = {
    "scripts/session_open.py": { stdout: BINDING },
    "-c": { stdout: SHA },
    "scripts/run_workflow.py": { stdout: "runner output" },
    ...overrides,
  }
  setCommandRunner(async (argv, cwd) => {
    expect(cwd).toBe(REPO)
    expect(argv[0]).toBe("python3")
    calls.push(argv)
    expect(Object.keys(responses)).toContain(argv[1])
    return { exitCode: 0, stderr: "", ...responses[argv[1] as keyof typeof responses] }
  })
  return calls
}

function run(options: Record<string, unknown> = {}, agent = "aio-control") {
  return (toolDef as any).execute({ ...args, ...options }, {
    sessionID: "ses_tool", agent, directory: REPO, worktree: REPO,
  })
}

afterEach(() => setCommandRunner(null))

test("the host invocation binds to native context and preserves explicit continuation", async () => {
  const calls = shell()
  const result = await run({ resume: true, parent_run_id: "parent", backend: "opencode", no_commit: true })
  expect(calls.map(c => c[1])).toEqual(["scripts/session_open.py", "-c", "scripts/run_workflow.py"])
  expect(calls[0]).toContain("ses_tool")
  expect(calls[1].at(-1)).toBe(args.spec)
  expect(calls[2]).toEqual([
    "python3", "scripts/run_workflow.py", "--spec", args.spec, "--goal", args.goal, "--model", args.model,
    "--workdir", args.workdir, "--thinking-effort", "high", "--thinking-budget-tokens", "0",
    "--output-token-limit", "0", "--timeout", "1800", "--backend", "opencode", "--no-commit",
    "--resume", "--parent-run-id", "parent",
  ])
  expect(result.output).toBe("runner output")
  expect(result.metadata).toMatchObject({
    execution_mode: "host", spec_sha256: SHA, parent_run_id: "parent",
    aio: { task_identity: "task:demo", task_revision: 1, context_version: 4 },
  })
})

test("a worker uses the host by default without reading or claiming AIO identity", async () => {
  const calls = shell()
  const result = await run({ orchestrator: undefined }, "build")
  expect(calls.map(c => c[1])).toEqual(["-c", "scripts/run_workflow.py"])
  expect(calls[1]).not.toContain("--orchestrator")
  expect(result.metadata.aio).toBeNull()
})

test("no shell calls for retired Docker submission", async () => {
  const calls = shell()
  const result = await run({ orchestrator: true, workdir: undefined })
  expect(result.output).toContain("Docker workflow launch is retired")
  expect(result.metadata.exit_code).toBe(2)
  expect(calls).toHaveLength(0)
})

test("absent worktree, ambiguous continuation and legacy options refuse instead of silently running", async () => {
  for (const inputs of [
    { workdir: undefined }, { workdir: "  " }, { resume: true }, { parent_run_id: "parent" },
    { resume: true, parent_run_id: "  " }, { request_key: "retry" },
    { admission_required: false }, { admission_required: true }, { campaign_budget_usd: 0 },
    { campaign_concurrency: 1 }, { admission_reserve_usd: 1 }, { admission_hard_cap_usd: 2 },
  ]) {
    const calls = shell()
    const result = await run(inputs)
    expect(result.metadata.exit_code).toBe(2)
    expect(result.output).toContain(Object.keys(inputs)[0])
    expect(calls.some(c => c[1] === "scripts/run_workflow.py")).toBe(false)
  }
})

test("failed or malformed binding reads cannot reach the runner", async () => {
  for (const response of [{ stdout: BINDING, exitCode: 1 }, { stdout: "broken" }]) {
    const calls = shell({ "scripts/session_open.py": response })
    expect((await run()).metadata.exit_code).toBe(2)
    expect(calls).toHaveLength(1)
  }
})

test("a digest needs both successful execution and a SHA-256 value", async () => {
  for (const response of [{ stdout: SHA, exitCode: 1 }, { stdout: "z".repeat(64) }, { stdout: "bad" }]) {
    const calls = shell({ "-c": response })
    const result = await run()
    expect(result.metadata.exit_code).toBe(2)
    expect(result.output).toContain("spec identity unavailable")
    expect(calls).toHaveLength(2)
  }
})

test("no invented success on empty output; preserve failure reason and process status", async () => {
  shell({ "scripts/run_workflow.py": { stdout: "" } })
  expect((await run()).output).toContain("unknown")
  shell({ "scripts/run_workflow.py": { stdout: "", stderr: "refused", exitCode: 4 } })
  const failure = await run()
  expect(failure.output).toBe("refused")
  expect(failure.metadata.exit_code).toBe(4)
})
