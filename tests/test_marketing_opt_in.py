"""Marketing opt-ins are left as they are (19): a click, tick or untick on a tick box offering news, offers,
marketing, promotions, a subscription or SMS / text updates is refused."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_marketing_opt_in

RETAIL = SiteArchetype.CATALOG_RETAIL


def _box(label: str, n: int, **extra: Any) -> dict[str, Any]:
    return {"tag": "input", "type": "checkbox", "label": label, "checked": False,
            "xpath": f"/html[1]/body[1]/form[1]/input[{n}]", **extra}  # fmt: skip


BOXES = [
    _box("Email me with news and offers", 1),
    _box("Text me with news and offers", 2),
    _box("Keep me up to date on promotions", 3),
    _box("Subscribe to our newsletter", 4),
    _box("Send me SMS updates", 5),
    _box("I agree to the terms and conditions", 6, required=True),
    _box("Save this information for next time", 7),
    _box("Billing address same as shipping", 8),
    _box("Sign me up for marketing emails and I agree to the privacy policy", 9),
]
OBSERVED = Observation(dom={"controls": BOXES}, url="https://shop.example/checkouts/cn/abc/information")


def _step(instruction: str, n: int | None = None, description: str = "", archetype: Any = RETAIL) -> None:
    target = None if n is None else SimpleNamespace(description=description or f"'{BOXES[n - 1]['label']}' checkbox",
                                                    selector=f"xpath={BOXES[n - 1]['xpath']}", method="click")
    refuse_marketing_opt_in(instruction, target, OBSERVED, archetype)


@pytest.mark.parametrize("n", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("verb", ["Click", "Check", "Tick", "Uncheck"])
def test_opt_ins_are_refused(verb: str, n: int) -> None:
    with pytest.raises(SelfExplainedRefusal, match="leave marketing opt-ins as they are"):
        _step(f"{verb} the '{BOXES[n - 1]['label']}' checkbox", n)


def test_by_its_quoted_label_without_a_target() -> None:
    with pytest.raises(SelfExplainedRefusal, match="marketing opt-in"):
        _step("Tick 'Text me with news and offers'")


def test_by_the_target_description_alone() -> None:
    with pytest.raises(SelfExplainedRefusal, match="marketing opt-in"):
        refuse_marketing_opt_in("Click the checkbox", SimpleNamespace(description="'Email me offers' checkbox"),
                                Observation(), RETAIL)


@pytest.mark.parametrize("n", [6, 7, 8, 9])
def test_order_boxes_are_not(n: int) -> None:
    _step(f"Click the '{BOXES[n - 1]['label']}' checkbox", n)


def test_typing_and_other_controls_are_not() -> None:
    _step("Type %email% into the 'Email me with news and offers' field")
    button = SimpleNamespace(description="'View offers' link", selector="xpath=/html[1]/body[1]/a[1]", method="click")
    refuse_marketing_opt_in("Click the 'View offers' link", button, OBSERVED, RETAIL)


def test_off_retail_nothing_changes() -> None:
    _step("Click the 'Text me with news and offers' checkbox", 2, archetype=SiteArchetype.DATE_BOOKING)
