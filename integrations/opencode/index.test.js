import test from "node:test"
import assert from "node:assert/strict"
import plugin from "./index.js"

async function setup(options = { providerIDs: ["my-proxy"] }) {
  let handler
  await plugin.setup({
    options,
    session: { hook: async (name, fn) => { assert.equal(name, "retry"); handler = fn } },
  })
  return handler
}

const event = (overrides = {}) => ({
  model: { providerID: "my-proxy", id: "codex" },
  error: { status: 429, retryAfterMs: 40 * 60_000 },
  decision: { retry: true, delay: 900_000 },
  ...overrides,
})

test("one retry after the full reset, independent of model or group", async () => {
  const handler = await setup()
  for (const id of ["codex", "luna", "small"]) {
    const e = event({ model: { providerID: "my-proxy", id } })
    handler(e)
    assert.deepEqual(e.decision, { retry: true, delay: 2_405_000 })
  }
})

test("supports both hours and a full weekly reset without sleeping in the plugin", async () => {
  const handler = await setup()
  for (const retryAfterMs of [5 * 3600_000, 2 * 86400_000, 7 * 86400_000]) {
    const e = event({ error: { status: 429, retryAfterMs } })
    handler(e)
    assert.equal(e.decision.delay, retryAfterMs + 5_000)
  }
})

test("unrelated errors and providers, zero/missing/bad/huge hints, and exhausted retries stay unchanged", async () => {
  const handler = await setup()
  for (const e of [
    event({ model: { providerID: "not-the-proxy", id: "codex" } }),
    event({ error: { status: 503, retryAfterMs: 3_000_000 } }),
    event({ decision: { retry: false } }),
    ...[undefined, 0, "1800000", NaN, -1, 0.1, Infinity, 8 * 86400_000].map(
      retryAfterMs => event({ error: { status: 429, retryAfterMs } }),
    ),
  ]) {
    const original = e.decision
    handler(e)
    assert.equal(e.decision, original)
  }
})

test("never shortens existing delay and honors a smaller operator limit", async () => {
  const e = event({ error: { status: 429, retryAfterMs: 1_000 } })
  ;(await setup())(e)
  assert.equal(e.decision.delay, 900_000)
  const long = event()
  ;(await setup({ providerIDs: ["my-proxy"], maxWaitMs: 360_000 }))(long)
  assert.equal(long.decision.delay, 900_000)
})

test("no explicit provider IDs means no hook", async () => {
  for (const options of [{}, { providerIDs: [""] }, { providerIDs: "my-proxy" }]) {
    assert.equal(await setup(options), undefined)
  }
})
