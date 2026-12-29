"""Strict text-only contract for exact-role private Playground tests."""
from __future__ import annotations

MAX_MESSAGES = 122  # PinME: system + up to 120 history entries + final user
MAX_MESSAGE_CHARS = 12000
MAX_TOTAL_CHARS = 32000
MAX_TOTAL_UTF8 = 48000
MAX_RAW_BYTES = 65536
MAX_OUTPUT_TOKENS = 256


class MessagesTooLarge(ValueError):
    """Distinguish shape errors from size limits without echoing input."""


def validate_messages(value: object) -> list[dict[str, str]]:
    """Preserve exact roles/order/content; accept a single optional initial system.

    Assistant-first history and consecutive user/assistant turns are intentional:
    the app can start with a local greeting and can record interrupted turns.
    No tool/developer/function roles, multimodal parts or additional fields.
    """
    if not isinstance(value, list) or not value:
        raise ValueError("Provide a non-empty messages array ending in a user turn")
    if len(value) > MAX_MESSAGES:
        raise MessagesTooLarge("Too many messages")
    result = []
    total_chars = 0
    total_bytes = 0
    for i, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            raise ValueError("Messages must contain only role and text content")
        role, content = item["role"], item["content"]
        if not isinstance(role, str) or role not in ("system", "user", "assistant") or (role == "system" and i != 0):
            raise ValueError("Only one initial system plus user/assistant text roles are allowed")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("Each message must contain non-empty text")
        if len(content) > MAX_MESSAGE_CHARS:
            raise MessagesTooLarge("One message exceeds text limit")
        try:
            nbytes = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            raise ValueError("Invalid Unicode message") from None
        total_chars += len(content)
        total_bytes += nbytes
        if total_chars > MAX_TOTAL_CHARS or total_bytes > MAX_TOTAL_UTF8:
            raise MessagesTooLarge("Total conversation exceeds text limit")
        result.append({"role": role, "content": content})
    if result[-1]["role"] != "user":
        raise ValueError("Last message must have the user role")
    return result
