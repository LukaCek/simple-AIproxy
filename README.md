# Simple AIproxy

A lightweight FastAPI-based LLM API gateway with an OpenAI-compatible facade:

- `POST /v1/chat/completions`
- `GET /v1/models`
- SQLite API-key auth
- YAML-backed providers/groups
- round-robin or fallback routing per group
- OpenAI-compatible provider forwarding, including Ollama
- Responses/Codex compatibility adapter with true SSE streaming and tool-call support
- request logging, live in-flight request visibility, provider-attempt tracing, and a simple Jinja2/Tailwind admin GUI
- dynamic `free-models` fallback routing from the public registry, including limit-aware preflight checks
- temporary provider/model cooldowns after rate limits, timeouts, and transient upstream failures
- OpenAI-compatible speech-to-text proxying at `POST /v1/audio/transcriptions`
- durable background jobs for slow-brain inference
- optional ntfy alerts when a provider disconnects or recovers

## Why this version exists

The original version mixed provider auth, provider protocol, and client-facing model names. That made the Codex OAuth use-case unreliable. This version separates the important ideas:

- **providers** are real upstream accounts/endpoints (`codex-a`, `codex-b`, `ollama-local`, ...)
- **groups** are model names exposed to clients (`gpt-5.6-sol`, `local-llama`, ...)
- a group can route to multiple providers with `strategy: round_robin` for even usage or `strategy: fallback` for fixed priority fallback
- Codex OAuth profiles use `api_mode: codex_responses`; normal OpenAI-compatible APIs use `api_mode: openai_chat_completions`

## Quick Start (Local)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn full_entrypoint:app --host 0.0.0.0 --port 8000
```

Open the admin UI with HTTP Basic auth:

- username: `admin` unless `ADMIN_USERNAME` is set
- password: `admin` unless `ADMIN_PASSWORD` is set

Important: use `full_entrypoint:app` for normal local/production behavior. Running
`main:app` directly only loads the base compatibility layer and omits production
extensions such as the dynamic free-model registry, true Responses streaming,
live logs, Codex usage routes, and audio transcription.

Admin routes:

- `/admin/keys` — manage proxy API keys
- `/admin/providers` — inspect/add/test providers and Codex OAuth profiles
- `/admin/logs` — live + completed request logs
- `/admin/config` — edit YAML config and manage free-provider credentials
- `/admin/codex-usage` — inspect live limits for every Codex OAuth profile
- `/admin/playground` — test configured models/providers from the browser

## Public API surface

Bearer-authenticated client endpoints:

- `POST /v1/chat/completions` — OpenAI-compatible chat facade, including
  streaming and background-job handoff.
- `GET /v1/models` — OpenAI-style model/group listing.
- `POST /v1/audio/transcriptions` — OpenAI-compatible speech-to-text proxy.
- `GET /v1/codex/usage` — live Codex subscription/rate-limit information for
  configured Codex OAuth profiles.
- `POST /jobs` — enqueue a durable background inference job.
- `GET /jobs/{id}`, `/jobs/{id}/logs`, `/jobs/{id}/result` — job state,
  partial logs, and final result.
- `POST /jobs/{id}/cancel` — cancel a queued/running background job.
- `GET /jobs/stats`, `GET /workers`, `GET /models`, and `GET /metrics`
  — background-worker/profile/metrics endpoints.

The Admin UI uses HTTP Basic auth, while the client API uses proxy bearer keys
created under `/admin/keys`.

## ntfy provider alerts

The proxy can periodically test every configured provider and publish one ntfy
alert after repeated failures. It sends no duplicate alerts while the provider
remains down, and can send a recovery notification when it works again.

Enable it in `config.yml`:

```yaml
notifications:
  ntfy:
    enabled: true
    url: https://ntfy.cekluka.com/aiproxy
    username: ""
    password: ""
    check_interval_seconds: 300
    failure_threshold: 2
    notify_recovery: true
```

For protected topics, fill `username` and `password`, or set
`AIPROXY_NTFY_TOKEN`. You can instead set the complete topic URL with
`AIPROXY_NTFY_URL`; this overrides the configured URL. Provider
checks use the first configured model and the normal provider adapter, so choose
an interval appropriate for providers that charge per request.

## Client usage

Create an API key in `/admin/keys`, then call the proxy as an OpenAI-compatible API:

```bash
curl -sS http://localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer API_KEY' \
  -d '{"model":"codex","messages":[{"role":"user","content":"Say hello"}]}'
```

`model` is a **client-facing group name** after configuration normalization,
not necessarily the upstream model ID. Groups may come directly from
`config.yml` or be generated at runtime (for example `codex`,
`gpt-5.6-sol`, and `free-models`). The proxy rewrites the request to each
selected provider member's upstream model.

For slow local/Ollama models behind Cloudflare or another reverse proxy, use streaming so the edge connection receives chunks instead of waiting silently for the full completion:

```bash
curl -N -sS http://localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer API_KEY' \
  -d '{"model":"codex","stream":true,"messages":[{"role":"user","content":"Say hello"}]}'
```

## Optional MCP access to request text

`request_logs` always returns metadata only. In **Admin → MCP → Authorized
OAuth connections**, select one chat API key next to a trusted private OAuth
connection and choose **Allow request text**. The grant expires after
24 hours and can be removed immediately. Revoking the connection also removes
its text grant. Normal OAuth and legacy bearer tokens have no text access.

That connection can call `read_request_prompt` with an exact `request_id`
from `request_logs`. It returns only the latest logged user text for that
key, up to 4,000 characters, with common secret patterns redacted. This is not
a secret scanner: arbitrary confidential text can still be present. System
and tool messages, attachments, and replies are not returned. If older logs
truncated a message list before it could be parsed safely, text is unavailable.
Allowing access does not change logging or send any inference requests. Refresh
the client's tools after changing the grant if the tool list was cached.

## Balanced Codex OAuth profiles

Codex providers use `api_mode: codex_responses`. A minimal two-profile setup is:

```yaml
providers:
  - name: codex-a
    url: https://chatgpt.com/backend-api/codex
    models: [gpt-5.6-sol]
    api_mode: codex_responses
    oauth: true
    client_id: app_EMoamEEZ73f0CkXaXp7hrann
    token_url: https://auth.openai.com/oauth/token
    access_token: ""
    refresh_token: ""
    expires_at: ""

  - name: codex-b
    url: https://chatgpt.com/backend-api/codex
    models: [gpt-5.6-sol]
    api_mode: codex_responses
    oauth: true
    client_id: app_EMoamEEZ73f0CkXaXp7hrann
    token_url: https://auth.openai.com/oauth/token
    access_token: ""
    refresh_token: ""
    expires_at: ""
```

In production, the proxy refreshes the available models for each Codex account.
Clients can request a discovered model ID directly; only eligible accounts
that list that model can serve it.

The built-in `codex` group starts in automatic mode, using each account's
discovered default. To pin specific models, open **Groups → codex**, choose
the account/model pairs and save. Requests to `codex` then use only those saved
members, still respecting each account's access and quota. To configure this
in YAML, set `groups.codex.codex_use_configured_members: true`; remove the
flag or set it to `false` to restore automatic routing.

**OpenCode reasoning effort:** the OpenAI-compatible chat endpoint translates
`"reasoning_effort": "high"` (or `"xhigh"`) to Codex's
`"reasoning": {"effort": "..."}`. Omitting effort keeps the upstream default.
The model/account must support the requested level; the proxy does not silently
lower it. OpenCode's menu comes from its own model catalog. If the custom
provider or the `codex` alias does not show **Extra High**, define a model variant
with `"id": "xhigh", "body": {"reasoning_effort": "xhigh"}` in the
[OpenCode model config](https://opencode.ai/docs/models/#variants).

**Group reasoning policy:** in **Groups**, keep **Use client setting** for
existing behavior, choose a **Default** to fill in a missing effort, or choose
**Always use group effort** to override the caller. A policy applies to the
group name used in the request, including routes through its nested members.
When the proxy supplies an effort, only endpoints with a known compatible level
are tried; it does not silently substitute a different effort. A group with
no supporting endpoint returns HTTP 422. Codex levels are read from the
per-account catalog. For compatible third-party endpoints, declare supported
wire levels explicitly, for example:

```yaml
providers:
  - name: compatible
    api_mode: openai_chat_completions
    url: https://example.invalid/v1
    models: [my-model]
    model_metadata:
      my-model:
        reasoning_efforts: [low, medium, high]
```

This applies to inference, not audio endpoints; backends without numeric-level
support are not treated as though they support High. **Logs → request details**
shows requested/sent reasoning and provider-reported reasoning tokens, when
present. **Provider attempts** shows the values per attempt, including skipped
endpoints. The new fields contain only labels, effort values and numbers; no
extra prompt, response or reasoning text is saved. The proxy does not manage
OpenCode's menu or config.

**Try it in Playground:** the reasoning selector is available when testing a
provider, group, or local worker. An explicit group test uses normal production
routing and honors a forced group effort. Local workers expose thinking
on/off rather than numeric effort levels. The provider test buttons and
MCP Playground also accept an optional effort; omitted settings retain the
existing behavior, and audio providers are not part of chat tests.

Important: Codex is not a normal `/v1/chat/completions` backend. The proxy exposes
`/v1/chat/completions` to clients and translates requests to the Responses
backend. The production adapter supports normal text, multimodal chat content
conversion, Chat Completions tool definitions/tool choice, assistant tool calls,
tool outputs, and streaming function-call deltas. Provider-specific reasoning
fields are not assumed to be portable: if an OpenAI-compatible provider rejects
historical assistant `reasoning_content`, the proxy retries once with that
unsupported field removed while preserving tool-call structure.

### Live Codex usage API

`GET /v1/codex/usage` returns the same live OpenAI subscription limits as the
admin Codex Usage page, but for all configured Codex profiles in one response.
It uses the normal proxy bearer-key authentication. The results are fetched
from OpenAI for each request and are not written to the proxy database or used
to derive historical usage.

```bash
curl -sS http://localhost:8000/v1/codex/usage \
  -H 'Authorization: Bearer API_KEY'
```

One unavailable profile is returned as an error item while healthy profiles
remain available. Responses include `Cache-Control: no-store` and never include
OAuth tokens or ChatGPT account IDs.

Remote MCP clients can call the read-only `codex_usage` tool with an empty
argument object to retrieve the same live results, including used and remaining
percentages, reset times, additional limits, credits, and per-profile errors.
An authorized MCP read or operate connection is required; no proxy API key or
inference request is needed. Refresh the client's tool list after an upgrade. Clients
that already expose `codex_status` can also read its `usage` field, which contains
cached per-account percentages, reset timestamps, freshness, and the last
successful check. This view never refreshes upstream on demand.

The included `omarchy_agent_usage.py` collector converts this response into the
record consumed by Omarchy's Agents panel. Its configuration supports either a
direct `apiKey`, the `AIPROXY_API_KEY` environment variable, or a reference to
an existing dotenv credential:

```json
{
  "baseUrl": "https://proxy.example.com",
  "apiKeyEnvFile": "~/.config/example/client.env",
  "apiKeyEnvName": "AI_API_KEY",
  "labels": {
    "codex-a": "First account",
    "codex-b": "Second account"
  }
}
```

### Codex model catalog

Each Codex OAuth account refreshes its own model catalog on startup and every
five minutes by default. The proxy checks the official stable Codex CLI release
every six hours so newer models are not hidden by a stale catalog client version.
The last good release is cached if GitHub is unavailable; set
`CODEX_CLIENT_VERSION` only if you intentionally want to pin that version.
The Codex Usage dashboard shows the version used for each saved catalog. New
model IDs are exposed by `/v1/models` and MCP without editing YAML. Routing
still honors per-account access, cooldowns and explicit groups.

## OpenAI-compatible and Ollama providers

Normal providers use:

```yaml
api_mode: openai_chat_completions
url: https://api.example.com/v1
```

Ollama can be configured as:

```yaml
providers:
  - name: ollama-local
    url: http://localhost:11434
    models: [llama3.2]
    api_mode: openai_chat_completions
```

A bare host is normalized to `/v1/chat/completions`.


## Fallback reliability and observability

Fallback groups are priority-ordered unless the group uses `round_robin`. Before
dispatch, registry-managed free models carry their published `context_tokens`
and `free_limits` metadata into the resolved endpoint. The proxy estimates
request size and skips a provider when the request is clearly above its published
TPM or context limit. The estimate intentionally uses a safety margin, so this is
a routing guard rather than an exact tokenizer.

Retry/fallback behavior includes:

- `413` falls through to the next provider/model because it can be specific to
  one model's token/rate limit.
- a compatibility `400` for unsupported historical `reasoning_content` is
  sanitized and retried once; unrelated/malformed `400` responses are returned
  to the client instead of blindly falling through.
- `429` falls back and places that provider+model on a temporary cooldown.
  On HTTP 429, numeric and HTTP-date `Retry-After` values set the cooldown.
  If no eligible route succeeds, the proxy can return HTTP 429 with the remaining
  advertised delay. It never schedules a replay or publishes a guessed delay.
  When all applicable Codex routes have a known quota reset, the proxy returns
  a numeric `Retry-After` and an absolute UTC retry time in the error. Logs and
  MCP `request_logs` show both values, whether the rejection happened before
  dispatch, and the quota window when known. Quota rejections omit prompts and
  outputs; a cached rejection does not create an upstream attempt.
- timeouts/network failures and common transient `5xx` responses also use short
  cooldowns so subsequent requests do not immediately hit the same unhealthy
  endpoint.
- successful requests clear stale cooldown state. `413` deliberately does not
  create a cooldown.

Cooldown state is in memory and therefore resets when the process restarts.

Every client request also gets a shared `request_id`. Individual provider
decisions are persisted in SQLite `ProviderAttempts` with an attempt number,
provider/model, status, timing, and action such as `preflight_skip`,
`cooldown_skip`, `retry_sanitized`, `fallback`, or `success`. The final
row in `Logs` stores the same `request_id`, which makes a fallback chain
correlatable with the client-visible request.

Human-readable `Logs.output` is intentionally separate from wire-protocol
capture: reasoning-only, role-only, and finish-only SSE chunks are ignored, while
tool-call-only responses are summarized instead of dumping raw protocol JSON.

Relevant tuning variables:

```bash
AIPROXY_UPSTREAM_TIMEOUT_SECONDS=3600
AIPROXY_MIN_COMPLETION_TOKENS=1024
AIPROXY_PROVIDER_RATE_LIMIT_COOLDOWN_SECONDS=60
AIPROXY_PROVIDER_TIMEOUT_COOLDOWN_SECONDS=30
AIPROXY_PROVIDER_TRANSIENT_COOLDOWN_SECONDS=20
AIPROXY_OLLAMA_DISABLE_THINKING=false
```

See [FREE_MODELS.md](FREE_MODELS.md) for registry-specific behavior.

## Audio transcription

In the admin UI, open **Providers → Add provider → Speech-to-text**. Enter the upstream
transcription URL, model IDs, and the upstream API key if required. For Groq, use
`https://api.groq.com/openai/v1/audio/transcriptions` and
`whisper-large-v3-turbo`. This does not make any changes to chat groups.

Providers with `api_mode: openai_audio_transcriptions` are exposed through the
standard OpenAI-compatible endpoint:

```bash
curl -sS http://localhost:8000/v1/audio/transcriptions \
  -H 'Authorization: Bearer API_KEY' \
  -F 'file=@sample.webm' \
  -F 'model=whisper-large-v3-turbo'
```

The proxy accepts the common `language`, `prompt`, `response_format`, and
`temperature` form fields and falls back across transcription-capable
providers on retryable upstream failures.

To keep the client configuration stable when changing models, open **Groups → Add
speech-to-text group**. For example, create `PinME-stt` with Groq's
`whisper-large-v3-turbo` first and an optional second transcription model. Set
`model=PinME-stt` at `/v1/audio/transcriptions`. **Fallback** tries members in
the saved order; **Round robin** rotates the first member. Only configured
speech-to-text provider/model pairs are eligible. These aliases do not apply to
chat or text-to-speech. Existing direct transcription model names still work.

MCP `list_groups` returns these groups under `transcription_groups`. With
operate scope, use `save_group` with `kind: transcription`, `confirm: true`,
and provider/model members. Older clients that omit `kind` can still create an
audio group by specifying only speech-to-text provider models; existing groups
retain their type.

Server-side limits can be tuned with
`AIPROXY_MAX_AUDIO_BYTES` (default 25 MiB) and
`AIPROXY_AUDIO_TIMEOUT_SECONDS` (default 120 seconds).

## Slow-brain background inference

The proxy can enqueue long-running inference jobs without holding the client HTTP
connection open. Jobs are durable in SQLite (`BackgroundJobs`) and the schema is
kept simple so it can be mapped to Postgres later. Existing synchronous
`/v1/chat/completions` behavior is unchanged unless the request includes
`"background": true`.

### Model profile config

Background models live under `model_profiles`, separate from provider `groups`:

```yaml
model_profiles:
  slowbrain-70b:
    type: llamacpp_rpc
    worker_type: llamacpp_rpc_worker
    endpoint: http://llama-main:8080/v1
    health_url: http://llama-main:8080/health
    model: llama-3.3-70b-q2
    timeout_seconds: 21600
    max_parallel_jobs: 1
    max_attempts: 2
    retry_delay_seconds: 60
```

Supported worker types are:

- `llamacpp_rpc_worker` — practical OpenAI-compatible HTTP worker hook for
  llama.cpp server endpoints.
- `airllm_offload_worker` — sidecar/command profile stub; the external worker
  leases jobs and writes partial/final output.
- `accelerate_offload_worker` — sidecar/command profile stub for HF Accelerate
  disk/CPU offload workers.
- `small_prep_worker` — lightweight preparation worker stub.

### API

All endpoints use the same bearer API-key auth as the OpenAI-compatible API.

```bash
curl -sS http://localhost:8000/jobs \
  -H 'Authorization: Bearer ***' \
  -H 'Content-Type: application/json' \
  -d '{"model":"slowbrain-70b","messages":[{"role":"user","content":"Think deeply"}]}'

curl -sS http://localhost:8000/v1/chat/completions \
  -H 'Authorization: Bearer ***' \
  -H 'Content-Type: application/json' \
  -d '{"model":"slowbrain-70b","background":true,"messages":[{"role":"user","content":"Think deeply"}]}'
```

The async chat extension returns immediately:

```json
{"id":"job_...","object":"background.chat.completion","status":"queued"}
```

Status/result endpoints:

- `GET /jobs/{id}`
- `GET /jobs/{id}/logs` — partial output and last error
- `GET /jobs/{id}/result` — final output once succeeded
- `POST /jobs/{id}/cancel`
- `GET /jobs/stats`
- `GET /workers`
- `GET /models`
- `GET /metrics`

### Deployment pattern

Run the existing proxy container as usual. Run slow-brain inference separately:

1. `llama.cpp` RPC/main server on the GPU box:
   ```bash
   llama-server -m /models/llama-3.3-70b-q2.gguf --host 0.0.0.0 --port 8080
   ```
2. Connect the proxy and worker hosts over Tailscale or WireGuard; configure
   `endpoint`/`health_url` to the private name/IP.
3. For x86 disk-offload sidecars, define profiles such as:
   ```yaml
   slowbrain-airllm:
     type: airllm_offload
     worker_type: airllm_offload_worker
     command: python -m workers.airllm_sidecar --model /models/llama-70b --job-id {job_id}
   slowbrain-accelerate:
     type: accelerate_offload
     worker_type: accelerate_offload_worker
     command: accelerate launch workers/accelerate_sidecar.py --model /models/llama-70b --job-id {job_id}
   ```
4. Burn-in checklist: verify `/workers`, check `health_url`, enqueue a tiny job,
   watch `/jobs/{id}/logs`, confirm `/jobs/{id}/result`, then run a full-length
   prompt while monitoring `/jobs/stats` and `/metrics`.

The repository currently provides proxy-side storage, leasing, heartbeat, retry,
and HTTP worker hooks. Start the built-in hook worker with:

```bash
python slowbrain_worker.py --worker-id llama-slot-1
# or process one job for supervised cron/systemd timers:
python slowbrain_worker.py --worker-id llama-slot-1 --once
```

It intentionally does not implement llama.cpp, AirLLM, or Accelerate themselves.

## CPU Compute scheduling and setup wizard

The optional distributed CPU worker supports measured per-model throughput,
exclusive single-inference reservations, a bounded global compute queue,
negotiated one-item worker prefetch, latency-aware scheduling, and the opt-in
`local/auto` model selection alias. Administrators can configure automatic
model placement and generate worker Compose + enrollment files at
`/admin/compute-setup`.

Routing preferences remain opt-in. Workers default to Auto residency (up to
four models, subject to RAM admission) and one active inference. Smart Preload
can warm eligible idle workers without displacing existing runtimes. Multi-model
residency does not enable concurrent inference; concurrency is a separate
experimental feature with its own acceptance gates.

See the [compute development roadmap](docs/compute-roadmap.md),
[compute scheduling and security](docs/COMPUTE_SCHEDULING.md),
[global queue and prefetch](docs/compute-queue.md),
[routing preferences](docs/routing-preferences.md), and
[multi-model runtime guide](docs/multi-model-runtime.md).

## Docker (Local Testing)

```bash
docker compose up -d --build
```

Access the app at `http://localhost:8000`.

## Tests

```bash
source .venv/bin/activate
pytest -q
```

The test suite covers the base proxy and production extensions, including:

- Ollama/OpenAI-compatible URL normalization and routing
- round-robin and fallback behavior
- Codex/Responses text, multimodal, tool-call, and true SSE compatibility
- dynamic free-model registry refresh/credential behavior
- `reasoning_content` compatibility retry and `413` fallback
- TPM/context preflight routing
- provider-attempt tracing and SQLite migrations
- clean streaming output logging
- provider cooldown / `Retry-After` behavior
- audio transcription proxying, live logs, Codex usage, provider monitoring, and background jobs

## Production notes

- Do not commit real `access_token`, `refresh_token`, OpenAI-compatible API keys, or admin credentials.
- Prefer deployment-only `config.yml`, mounted secrets, or environment-managed config.
- Set `ADMIN_USERNAME` and `ADMIN_PASSWORD` in production.
- The in-memory round-robin counter and provider cooldown state reset on process restart. If you run multiple worker processes and need exact global balancing/circuit state, move that shared state to SQLite/Redis.

### Optional text-to-speech (speech synthesis)

There is no enabled default speech synthesis provider, no automatic probe, and no
automatic fallback to a paid service. A proxy administrator may add an existing
OpenAI-compatible TTS backend in **Providers → Add a provider → Text-to-speech**,
with the provider's documented model ID, voice IDs and languages (`sl`, `it`, `en`,
for example). The language list is an operator declaration, not a quality check.
Specify only formats and speed control your chosen provider actually implements.
The server can read an upstream credential from an environment variable or an
administrator-supplied key; never put the upstream key into a client. Only choose
unauthenticated mode for an intentionally unauthenticated backend you control.

The equivalent optional configuration section is separate from all chat and
transcription routing, for example (placeholder IDs, not supported models):

```yaml
speech_providers:
  - name: my-speech-backend
    url: https://speech.example.invalid/v1/audio/speech
    api_key_env: SPEECH_API_KEY
    models:
      - id: documented-model-id
        voices:
          - id: documented-voice-id
            languages: [it, sl, en]
        formats: [mp3, wav]
        supports_speed: false
```

Using the existing proxy API Bearer token, `GET /v1/audio/speech/models` returns
`{"object":"list","data":[{"id":"…","object":"model","voices":[{"id":"…","languages":["it"]}],"formats":["mp3"],"supports_speed":false}]}`.
The list is empty when there is no configured ready provider; it contains no
provider keys or URLs. A voice is considered configured, not verified by a live
paid request. `POST /v1/audio/speech` accepts JSON `model`, `voice`, `input`,
`response_format` (`mp3` by default, or `wav` if enabled), and optional `speed`
(only if the model supports it). The response is binary audio. JSON and audio
sizes are bounded; the proxy does not retry synthesis automatically. The request
is forwarded to the chosen upstream, so lesson text sent for cloud synthesis
will leave the client and may be processed by that provider. Proxy audio logs
keep timing, status, model and provider only, not text, audio, upstream error
bodies or credentials. Existing chat and transcription routing are unchanged.


### Azure Speech native REST adapter (optional)

In **Providers → Add a provider → Text-to-speech → Microsoft Azure Speech**:
create a Speech resource in the [Azure portal](https://portal.azure.com/), select
the **Free F0** pricing tier (not S0), and open **Keys and Endpoint** on that
resource. Copy its region code (for example `westeurope`) and either supply a
resource key in the authenticated admin form or set a server-side environment
variable (recommended). Leave the resource subdomain empty for the standard
regional endpoint. Only official Microsoft endpoint forms are allowed. The
adapter exposes one model, `azure-standard-neural`, with documented standard
neural voices for Slovenian, Italian and English, MP3 at 24 kHz/96 kbps, and
speed from 0.5x to 2x. It sends escaped SSML over HTTPS with the Azure resource
key header; no API keys are exposed to PinME. Use the same proxy API contract.

[Microsoft pricing](https://azure.microsoft.com/en-us/pricing/details/speech/)
lists 500,000 standard neural characters per month for Free F0; confirm the
resource's actual tier and quota in Azure. This proxy does not manage Azure
billing or verify the tier, and saving the configuration sends no synthesis
request. There are no HD/custom voices or automatic paid-service fallbacks.
[REST reference](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/rest-text-to-speech)
and [voice catalog](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/language-support).


### Google Cloud Chirp 3 HD (optional)

In Google Cloud use a dedicated project, enable Cloud Text-to-Speech, and use
a service account with the necessary synthesis and Service Usage permissions.
In **Providers → Add a provider → Text-to-speech → Google Cloud Chirp 3 HD**,
enter the exact project ID and either the service-account JSON in the protected
admin form or a server-side secret environment variable containing that JSON.
The adapter accepts only service-account credentials belonging to the configured
project and sends OAuth assertions to the official Google token endpoint,
then plain text to the official Google TTS endpoint using short-lived tokens.
Discovery exposes `google-chirp3-hd`, curated Slovenian, Italian and English
voices, MP3 and pace control. Responses are buffered, matching PinME's existing
download contract.

Google currently lists a 1 million character monthly free Chirp 3 HD allowance
with billing enabled ([pricing](https://cloud.google.com/text-to-speech/pricing)).
A durable SQLite ledger reserves up to 900,000 UTF-8 bytes across all Google TTS
providers during a rolling 32-day window, independent of provider names and
covering any monthly boundary. This deliberately overcounts multi-byte text,
reserves before sending, never refunds ambiguous failures, and fails closed if
the database is unavailable. The limit cannot account for direct Google requests,
other projects, or other charges, so dedicate this credential/project to the
proxy, monitor billing and never rely on alerts as a hard cap. Do not delete or
reset the persistent database. At the limit the API returns HTTP 429 so PinME
can fall back to local speech. Saving the provider is not a paid request.


### Playground

The authenticated admin Playground offers Chat, Text to speech and Speech to
text. Chat uses the existing direct-provider/group/compute routing and supports
up to ten prior text message pairs per conversation. Previous images are not
resent. Audio models are loaded only from the configured provider catalog;
synthesis uses the same quota and validation rules as the public API, and
transcription uses the existing configured models/groups. Audio is not
automatically generated or uploaded. Microphone recording is optional, local
until submitted, and limited to two minutes. TTS responses include measured
server elapsed time, playback/download; STT returns a transcript with measured
elapsed time. Audio playground diagnostic logs do not include transcript text
or uploaded filename.
