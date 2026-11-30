"""Fix 5: the rate limiter counts an image at its fixed cost, not its base64 length."""

from __future__ import annotations

import base64

from checkout_navigator.engine.azure_llm import DEFAULT_REPLY_TOKENS, chat_messages, estimate_tokens

IMAGE = base64.b64encode(b"\xff" * 300_000).decode("ascii")  # 400 KB of base64


def _messages(detail: str) -> list[dict[str, object]]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "x" * 1_000},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{IMAGE}", "detail": detail}},
            ],
        }
    ]


def test_a_low_detail_image_costs_a_fixed_85_tokens() -> None:
    assert len(IMAGE) == 400_000
    estimate = estimate_tokens(_messages("low"), {})
    assert estimate < 1_000 + DEFAULT_REPLY_TOKENS
    text_alone = [{"role": "user", "content": [{"type": "text", "text": "x" * 1_000}]}]
    assert estimate - estimate_tokens(text_alone, {}) == 85


def test_other_detail_is_bounded_conservatively() -> None:
    assert estimate_tokens(_messages("high"), {}) - estimate_tokens(_messages("low"), {}) == 1_100 - 85


def test_stagehand_screenshot_request_is_estimated_small() -> None:
    request = {
        "system_prompt": "system",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Classify this page"},
                    {"type": "image", "mime_type": "image/jpeg", "data": IMAGE},
                ],
            }
        ],
    }
    assert estimate_tokens(chat_messages(request), {}) < 200 + DEFAULT_REPLY_TOKENS


def test_text_is_still_estimated_from_its_length() -> None:
    messages = [{"role": "user", "content": "y" * 40_000}]
    assert estimate_tokens(messages, {}) >= 10_000 + DEFAULT_REPLY_TOKENS
