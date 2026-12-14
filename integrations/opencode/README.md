# SimpleAI Proxy quota wait for OpenCode

On a rate-limited session request to a configured SimpleAI Proxy provider, this local OpenCode v2 server plugin extends an already scheduled retry to five seconds after the proxy's `Retry-After` delay. OpenCode parses the header and supplies `error.retryAfterMs`; the plugin does not call the proxy itself. It works across model and group names without changing the model or provider.

## Install from a reviewed checkout

1. Check `opencode --version`. This was tested with **OpenCode 2.5.1** using its v2 server plugin API. Do not copy this config into older v1 installations.
2. Keep a checkout of this repository at the reviewed commit. Add the entry below to the existing `plugins` array in your project or global `opencode.json(c)`. Use an absolute path for global configuration.
3. Replace `my-simpleai` with the exact key in your OpenCode `providers` configuration that points to SimpleAI Proxy (the part before the slash in `provider/model`). It is not the proxy group name or API key. Multiple proxy provider IDs can be listed.
4. Start a fresh OpenCode server after the existing session finishes, so the new run uses the plugin. Verify with a fixture first. To roll back, remove this entry from the array.

```jsonc
{
  "plugins": [
    {
      "package": "/absolute/path/to/simple-AIproxy/integrations/opencode",
      "options": {
        "providerIDs": ["my-simpleai"]
      }
    }
  ]
}
```

A delay must be positive, valid and at most seven days plus the five-second buffer. Optionally set `options.maxWaitMs` to a smaller cap (including the buffer); larger hints leave the native retry unchanged. Invalid hints, missing configuration, other providers, other status codes, and denied/exhausted native retries are untouched. The plugin never shortens a delay or starts its own replay loop.

OpenCode must remain running. This does not resume a process that has already stopped or override a Paperclip timeout or cancellation. Neither Paperclip nor standalone generation endpoints are covered by the smoke test. Not published to npm.

## Tests

```sh
cd integrations/opencode
node --test
node smoke.mjs /path/to/opencode
```

The smoke test creates a fresh temp profile, configures a loopback-only fake provider, returns HTTP 429 on the actual session request (not title generation), and asserts that OpenCode waits at least 7.9 seconds against a three-second hint before sending a single successful retry. Multi-hour and weekly delays are unit-tested without sleeping. No real API key or quota is used.

References: [OpenCode plugin configuration](https://opencode.ai/docs/plugins/) and [OpenCode v2.5.1 retry hook](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/plugin/src/promise/session.ts).
