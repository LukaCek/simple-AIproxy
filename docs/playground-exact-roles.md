# Exact role Playground (private replay)

This is separate from the existing interactive chat, image, speech and transcription playground.
Use it to replay a real `/v1/chat/completions` message history (e.g. PinME)
without copying API credentials.

- In Admin → Playground select an **existing chat routing group** (such as
  PinME). Expand **Exact role messages · API replay** and paste the complete
  JSON messages array. A system prompt may be first; an assistant opening
  and consecutive user/assistant turns are preserved. Press **Run exact messages**.
- MCP operators can call the existing `run_playground` tool with
  `model`, `messages`, and `confirm:true`, instead of `prompt`.
  Example (synthetic input):
  ```json
  {"model":"PinME","confirm":true,"messages":[
    {"role":"system","content":"Si Lino, učitelj italijanščine."},
    {"role":"assistant","content":"Ciao! Come stai?"},
    {"role":"user","content":"Bene, grazie. E tu?"}
  ]}
  ```
- The same existing private, non-streaming API route is used. It sends the
  ordered text messages without flattening, changing their text, appending
  fake user turns or switching the group. Existing provider adapters,
  routing, reasoning policies, and fallback behavior still apply. The test
  requests a bounded output size (default and max 256 tokens); the existing
  configured upstream minimum can increase that value. This differs from clients
  that omit max_tokens entirely: compare variants with identical settings.
  Result metadata includes the request ID, actual logged provider and provider
  model where available, message count and requested output budget;
  a response-text safety limit is reported explicitly if truncation occurs.
- Only a single optional initial system role plus text user/assistant are accepted.
  The final message must be user. At most 122 messages, 12,000 characters per
  message, 32,000 characters / 48,000 UTF-8 bytes in total, and 65,536 bytes
  in the admin JSON request/RPC. No tool/developer/function messages,
  attachments, or arbitrary request fields. Invalid input is rejected before
  issuing a private temporary API credential or contacting a provider.
- The admin replay endpoint requires the same admin authentication, same-origin
  browser request and explicit admin action header. MCP requires the existing
  operate permission and confirm=true. Existing prompt-only use is unchanged.
  Never paste keys or secrets. As with ordinary Playground, request contents
  and responses may be present in existing proxy logging; use synthetic
  data for replay tests and confirm provider quota before sending.
- Tests use a mock provider and disposable DB, with no paid/provider requests.
