"""Placeholders the persona does not define never reach a page as literal text."""

from __future__ import annotations

import re
from typing import Any

import pytest

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine.cdp_guard import final_purchase_match, load_site_hints, never_click_match
from checkout_navigator.engine.classifier import (
    DECISION_PROMPT,
    canonical_placeholders,
    form_state,
    persona_variables,
    typed_placeholders,
    unknown_placeholder_message,
    unknown_placeholders,
)


@pytest.fixture
def persona() -> dict[str, str]:
    persona: dict[str, str] = NavigatorConfig().context()["persona"]
    return persona


def _field(label: str, value: str) -> dict[str, Any]:
    return {"tag": "input", "type": "text", "label": label, "value": value}


def test_unknown_placeholder_is_reported(persona: dict[str, str]) -> None:
    assert unknown_placeholders("Type '%zip%' into 'Zip'", persona) == ["zip"]


def test_unknown_placeholders_are_case_insensitive_and_listed_once(persona: dict[str, str]) -> None:
    assert unknown_placeholders("Type %ZIP% then %zip% and %Town%", persona) == ["zip", "town"]


@pytest.mark.parametrize("instruction", ["Type %email% into 'Email'", "Type %EMAIL% into 'Email'"])
def test_known_placeholder_is_not_unknown(persona: dict[str, str], instruction: str) -> None:
    assert unknown_placeholders(instruction, persona) == []


@pytest.mark.parametrize("instruction", ["Click the 'Continue to shipping' button", "", None, "Type 50% off"])
def test_no_placeholder(persona: dict[str, str], instruction: str | None) -> None:
    assert unknown_placeholders(instruction, persona) == []


def test_persona_variables_ignore_case(persona: dict[str, str]) -> None:
    assert persona_variables("Type %EMAIL% into 'Email'", persona) == {"email": persona["email"]}


def test_canonical_placeholders_respell_known_keys_only(persona: dict[str, str]) -> None:
    assert canonical_placeholders("Type %EMAIL% and %Address%", persona) == "Type %email% and %address%"
    assert canonical_placeholders("Type %zip%", persona) == "Type %zip%"


def test_message_lists_typed_placeholders_and_the_lookup(persona: dict[str, str]) -> None:
    message = unknown_placeholder_message(["zip"], persona)
    assert message.startswith("%zip% is not a shopper detail.")
    assert "%street_address% (or %street_number% and %street_name% in two fields), %suburb% and %postcode%" in message
    assert ", ".join(typed_placeholders(persona)) in message
    assert "%address%" in message
    assert "%country%" not in message  # chosen from a list, not typed
    assert "address lookup" in message


def test_message_without_address_part_skips_the_lookup_advice(persona: dict[str, str]) -> None:
    assert "lookup" not in unknown_placeholder_message(["nickname"], persona)


def test_typed_placeholders_follow_the_persona() -> None:
    assert typed_placeholders({"email": "a@b.c", "country": "Australia", "loyalty_id": "1"}) == [
        "%email%",
        "%loyalty_id%",
    ]


def test_form_state_flags_literal_placeholder_text(persona: dict[str, str]) -> None:
    dom = {"controls": [_field("Email", persona["email"]), _field("Postcode", "%POSTCODE%")]}
    lines = form_state(dom, persona).splitlines()
    garbage = next(line for line in lines if "placeholder text" in line)
    keep = next(line for line in lines if "keep them" in line)
    assert "'Postcode' = '%POSTCODE%'" in garbage
    assert "Postcode" not in keep
    assert "'Email' = '%email%'" in keep


def test_form_state_flags_a_literal_known_placeholder(persona: dict[str, str]) -> None:
    """%email% typed as raw text is garbage too: masking only ever produces it from the real value."""
    lines = form_state({"controls": [_field("Email", "%email%")]}, persona).splitlines()
    assert any("placeholder text" in line and "'Email' = '%email%'" in line for line in lines)
    assert not any("keep them" in line for line in lines)


@pytest.mark.parametrize("label", ["Yes, use this address", "Use this address", "No, use my entered address"])
def test_address_confirmation_is_not_refused(label: str) -> None:
    never_click = load_site_hints("https://www.jbhifi.com.au/checkouts/1")["never_click_re"]
    assert final_purchase_match(f"Click the '{label}' button") is None
    assert never_click_match(label, never_click) is None


def test_decision_prompt_still_formats() -> None:
    assert "ADDRESS:" in DECISION_PROMPT
    keys = set(re.findall(r"(?<!\{)\{(\w+)\}(?!\})", DECISION_PROMPT))
    DECISION_PROMPT.format(**dict.fromkeys(keys, "x"))
