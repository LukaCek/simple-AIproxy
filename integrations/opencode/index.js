const DEFAULT_MAX_WAIT_MS = 7 * 24 * 60 * 60 * 1_000 + 5_000
const RESET_BUFFER_MS = 5_000

function validDelay(value) {
  return Number.isSafeInteger(value) && value >= 0
}

export default {
  id: "simpleai-proxy.quota-wait",
  async setup({ options, session }) {
    const ids = options?.providerIDs
    if (!Array.isArray(ids) || !ids.length || ids.some(id => typeof id !== "string" || !id.trim())) return
    const providers = new Set(ids)
    const maxWait = options?.maxWaitMs ?? DEFAULT_MAX_WAIT_MS
    if (!validDelay(maxWait) || maxWait > DEFAULT_MAX_WAIT_MS) return

    await session.hook("retry", event => {
      if (!providers.has(event.model.providerID) || event.error.status !== 429) return
      // Extend an existing retry only. Never revive an exhausted retry budget or replay the request ourselves.
      if (!event.decision.retry) return
      const hint = event.error.retryAfterMs
      if (!validDelay(hint) || hint === 0 || !validDelay(event.decision.delay)) return
      const afterReset = hint + RESET_BUFFER_MS
      if (afterReset > maxWait || afterReset <= event.decision.delay) return
      event.decision = { retry: true, delay: afterReset }
    })
  },
}
