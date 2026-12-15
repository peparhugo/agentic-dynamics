/** The native binding is a host precondition, not a set of fleet CLI flags. */
import { expect, mock, test } from "bun:test"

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

const { toolBindingGate, isAioAgent } = await import("../../.opencode/tools/run_workflow")
const legacy = { status: "found", knowledge_id: "a".repeat(64), binding: { context_version: 3 } }
const gate = (report: unknown) => toolBindingGate("aio-control", "ses_aio", JSON.stringify(report))

test("the original record id and context revision still support legacy reports", () => {
  const result = gate(legacy)
  expect(result.refuse).toBe("")
  expect(result.identity).toMatchObject({ binding_id: legacy.knowledge_id, task_revision: 3 })
})

test("progress does not replace the authorization id and epoch", () => {
  const result = gate({
    ...legacy, authorization_id: "b".repeat(64), authorization_version: 2,
    binding: { context_version: 7, task_identity: "task:a", project: "not a tool argument" },
  })
  expect(result.identity).toEqual({
    native_session_id: "ses_aio", agent: "aio-control", binding_id: "b".repeat(64),
    task_revision: 2, context_version: 7, task_identity: "task:a",
  })
})

test("an absent, malformed, mismatched or invalid binding refuses", () => {
  expect(toolBindingGate("aio-control", "", JSON.stringify(legacy)).refuse).toContain("native session")
  expect(toolBindingGate("aio-control", "ses_aio", "not json").refuse).toContain("binding")
  for (const report of [
    null, { status: "missing" }, { status: "store_missing" },
    { ...legacy, native_session_id: "someone-else" },
    { ...legacy, binding: { context_version: 1, native_session_id: "someone-else" } },
    { ...legacy, binding: { context_version: 1, resolved_agent: "build" } },
    { ...legacy, knowledge_id: "" }, { ...legacy, binding: { context_version: 0 } },
    { ...legacy, authorization_id: "", authorization_version: 1 },
    { ...legacy, authorization_version: true }, { ...legacy, authorization_version: 1.5 },
  ]) {
    const result = gate(report)
    expect(result.refuse).toBeTruthy()
    expect(result.identity).toBeNull()
  }
})

test("a non-coordinator is never given AIO identity", () => {
  expect(isAioAgent("aio-control")).toBe(true)
  for (const agent of ["build", ""]) {
    expect(isAioAgent(agent)).toBe(false)
    expect(toolBindingGate(agent, "ses_worker", JSON.stringify(legacy))).toEqual({
      identity: null, refuse: "",
    })
  }
})
