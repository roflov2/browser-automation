"""A deselect click on what is not selected, and a made-up business detail, are refused (navigator)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_business_detail, refuse_needless_deselect

RETAIL = SiteArchetype.CATALOG_RETAIL
CONTROLS = [
    {"tag": "input", "type": "checkbox", "label": "Gift wrap this order", "checked": False,
     "xpath": "/html[1]/body[1]/input[1]"},
    {"tag": "input", "type": "checkbox", "label": "Signature on delivery", "checked": True,
     "xpath": "/html[1]/body[1]/input[2]"},
]  # fmt: skip
OBSERVED = Observation(dom={"controls": CONTROLS})


def _target(xpath: str, name: str) -> Any:
    return SimpleNamespace(selector=f"xpath={xpath}", description=f"'{name}' checkbox", method="click")


def test_unchecking_a_box_that_is_not_checked_is_refused() -> None:
    target = _target("/html[1]/body[1]/input[1]", "Gift wrap this order")
    with pytest.raises(SelfExplainedRefusal, match="'Gift wrap this order' is not selected; leave it"):
        refuse_needless_deselect("Click to uncheck the 'Gift wrap this order' checkbox", target, OBSERVED, RETAIL)
    with pytest.raises(SelfExplainedRefusal, match="not selected"):
        refuse_needless_deselect("Click 'Gift wrap this order' to deselect it", None, OBSERVED, RETAIL)


@pytest.mark.parametrize(
    ("instruction", "archetype"),
    [("Click to untick the 'Signature on delivery' checkbox", RETAIL),  # it is selected
     ("Click the 'Gift wrap this order' checkbox", RETAIL),  # not a deselect
     ("Click to uncheck the 'Gift wrap this order' checkbox", SiteArchetype.DATE_BOOKING)],
)  # fmt: skip
def test_a_selected_box_another_click_or_off_retail_is_not(instruction: str, archetype: Any) -> None:
    refuse_needless_deselect(instruction, None, OBSERVED, archetype)


@pytest.mark.parametrize(
    ("instruction", "field"),
    [("Type '12 345 678 901' into the 'ABN' field", "'ABN' textbox"),
     ("Type 'Testbooking Pty Ltd' into the 'Business name' field", "'Business name' textbox"),
     ("Type 'ACME' into the 'Company name' field", "'Company name' textbox"),
     ("Type '123456789' into the 'Tax file number (TFN)' field", "'Tax file number (TFN)' textbox")],
)  # fmt: skip
def test_a_literal_business_detail_is_refused(instruction: str, field: str) -> None:
    target = SimpleNamespace(description=field, method="fill", selector="xpath=/html[1]/body[1]/input[3]")
    with pytest.raises(SelfExplainedRefusal, match="choose the personal / not-a-business option"):
        refuse_business_detail(instruction, target, RETAIL)


@pytest.mark.parametrize(
    "instruction",
    ["Type %first_name% into the 'Business name' field", "Type 'Latham' into the 'Suburb' field"],
)
def test_a_placeholder_or_another_field_is_not(instruction: str) -> None:
    refuse_business_detail(instruction, None, RETAIL)
