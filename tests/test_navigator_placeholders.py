"""The loop refuses unknown placeholders before acting, and hands Stagehand the persona key's exact spelling."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification
from checkout_navigator.engine.cdp_guard import ActOutcome, Observation, UnknownPlaceholder
from checkout_navigator.engine.classifier import NextAction


@pytest.fixture
def context() -> dict[str, Any]:
    context: dict[str, Any] = NavigatorConfig().context()
    return context


def test_do_step_refuses_an_unknown_placeholder(context: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_args: Any, **_kwargs: Any) -> ActOutcome:
        raise AssertionError("cdp_act must not run")

    monkeypatch.setattr(navigator, "cdp_act", never)
    decision = NextAction(instruction="Type '%postcode%' into the 'Postcode' textbox")
    with pytest.raises(UnknownPlaceholder, match="%postcode% is not a shopper detail"):
        asyncio.run(navigator.do_step(None, None, decision, context))


def test_do_step_respells_a_known_placeholder(context: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_act(_stagehand: Any, _page: Any, instruction: str, **kwargs: Any) -> ActOutcome:
        seen.update(instruction=instruction, variables=kwargs.get("variables"))
        return ActOutcome(success=True, description="typed")

    monkeypatch.setattr(navigator, "cdp_act", fake_act)
    decision = NextAction(instruction="Type %EMAIL% into the 'Email' field")
    assert asyncio.run(navigator.do_step(None, None, decision, context))
    assert seen == {
        "instruction": "Type %email% into the 'Email' field",
        "variables": {"email": context["persona"]["email"]},
    }


def test_refusal_history_has_no_choose_another_element(context: dict[str, Any]) -> None:
    history: list[str] = []
    decision = NextAction(instruction="Type '%suburb%' into the 'Suburb' textbox")
    observed = Observation(url="https://shop.example/checkouts/1")
    act = navigator._act(None, None, 9, decision, observed, context, EntryClassification(None), history)
    result = asyncio.run(act)
    assert result is None
    assert len(history) == 1
    assert history[0].startswith("step 9: Type '%suburb%' into the 'Suburb' textbox refused: %suburb% is not")
    assert "type %address% into the address lookup field" in history[0]
    assert "choose a different element" not in history[0]
