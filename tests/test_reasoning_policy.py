import pytest

import reasoning_policy as policy
from quota_manager import UsageReader


@pytest.mark.parametrize("stream", [False, True])
def test_provider_reported_reasoning_tokens_are_optional_and_bounded(stream):
    read = UsageReader()
    raw = b'{"usage":{"prompt_tokens":4,"completion_tokens":9,"completion_tokens_details":{"reasoning_tokens":7}}}'
    if stream:
        read.feed(b'data: ' + raw + b'\n\n')
    else:
        read.body(raw, "application/json")
    assert read.finish()["reasoning_tokens"] == 7


def test_unknown_capabilities_do_not_guarantee_high():
    assert not policy.supports({"api_mode": "openai_chat_completions"}, "high")
    configured = {"api_mode": "openai_chat_completions", "model_metadata": {"reasoning_efforts": ["low", "high"]}}
    assert policy.supports(configured, "high")
    assert not policy.supports(configured, "xhigh")
    incoming = {"reasoning": {"effort": "low"}, "think": False,
                "chat_template_kwargs": {"enable_thinking": False, "preserve": True}}
    assert policy.get_override({"mode": "default", "effort": "high"}, incoming) is None
    forced = policy.get_override({"mode": "force", "effort": "high"}, incoming)
    assert policy.apply(incoming, forced) == {"reasoning_effort": "high",
                                            "chat_template_kwargs": {"preserve": True}}
    assert incoming["reasoning"]["effort"] == "low"

def test_playground_local_compute_uses_real_on_off_not_fake_effort_levels():
    from main_impl import playground_reasoning_fields
    from fastapi import HTTPException

    assert playground_reasoning_fields("", compute=True) == {"think": False}
    assert playground_reasoning_fields("none", compute=True) == {"think": False}
    assert playground_reasoning_fields("on", compute=True) == {"think": True}
    assert playground_reasoning_fields("xhigh") == {"reasoning_effort": "xhigh"}
    with pytest.raises(HTTPException) as exc:
        playground_reasoning_fields("high", compute=True)
    assert exc.value.status_code == 422
