"""Production entrypoint composing all runtime extensions."""

# Apply Codex model and normal-text SSE compatibility first.
import runtime_entrypoint as _runtime  # noqa: F401

# Replace the buffered Responses/Codex chat route with true SSE streaming.
import responses_streaming_entrypoint as _responses_streaming  # noqa: F401

# Then register live request-log routes and middleware behavior.
import live_logs_entrypoint as _live

# Register the Codex usage dashboard/API on the same shared FastAPI app.
import codex_usage_entrypoint as _codex_usage  # noqa: F401

# Keep Codex model availability and quota state per OAuth account.
import codex_registry as _codex_registry  # noqa: F401
import codex_pricing as _codex_pricing  # noqa: F401

# Register OpenAI-compatible speech-to-text proxying on the shared app.
import audio_transcriptions as _audio_transcriptions  # noqa: F401

# Speech synthesis is opt-in and separate from chat and transcription pools.
import audio_speech as _audio_speech  # noqa: F401
import playground_audio as _playground_audio  # noqa: F401

# Finally attach the dynamic free-model registry to the shared base application.
import free_model_registry as _free_registry
import main_impl as _impl

_codex_registry.install(_impl)
_codex_pricing.install(_impl)
_free_registry.install(_impl)

# Register outbound CPU compute worker control plane on the production app.
import compute_plane as _compute_plane
_compute_plane.install(_impl.app)

# Passive health snapshots, never consulted by the inference router.
import provider_health as _provider_health
_provider_health.install(_impl, _compute_plane)

# Shadow decisions cannot alter routing in this release.
import circuit_breaker as _circuit_breaker
_circuit_breaker.install(_impl)

# Passive accounting only: no admission decisions or additional provider requests.
import quota_manager as _quota_manager
_quota_manager.install(_impl)

# Shadow recommendations are never applied to the real candidate list.
import adaptive_router as _adaptive_router
_adaptive_router.install(_impl)

# Passive routing-group health; does not execute inference or alter groups.
import routing_health as _routing_health
_routing_health.install(_impl, _compute_plane)

# Optional remote MCP lives on the existing HTTPS proxy host, no extra port.
# Access is deny-by-default until a separate MCP token is generated.
import simpleai_mcp as _simpleai_mcp
_simpleai_mcp.install(_impl)

import usage_analytics as _usage_analytics
_usage_analytics.install(_impl)

# Outermost admission fence for host-controlled graceful releases.
import release_drain as _release_drain
_release_drain.install(_impl)

app = _live.app
