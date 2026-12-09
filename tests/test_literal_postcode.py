"""A literal postcode is refused, and a field with only a search icon is not sent to the lookup (Phase 6 #9). With no
Postcode field listed, the model typed the site's default postcode '2037' from the screenshot; the details step then
flagged the State against it, and the model changed the State to New South Wales. A street field with a search icon
beside it was taken for a lookup: '%street_address%' was refused with 'type %address% … choose its suggestion', and
no suggestion ever appeared."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.config import DEFAULT_PERSONA, address_parts
from checkout_navigator.engine.cdp_guard import SelfExplainedRefusal
from checkout_navigator.engine.classifier import address_part_refusal
from checkout_navigator.engine.navigator import refuse_made_up_detail

PERSONA = {**DEFAULT_PERSONA, **address_parts("1 Example Place, Latham ACT 2615")}


@pytest.mark.parametrize(
    ("instruction", "placeholder"),
    [
        ("Type '2037' into the 'Postcode' field", "%postcode%"),
        ("Type 'Glebe' into the 'Suburb' field", "%suburb%"),
        ("Type 'NSW' into the 'State' field", "%state%"),
        ("Select 'New South Wales' from the 'State' dropdown", "%postcode%"),
    ],
)
def test_a_literal_address_part_that_is_not_the_shoppers_is_refused(instruction: str, placeholder: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match=placeholder):
        refuse_made_up_detail(instruction, None, PERSONA)


@pytest.mark.parametrize(
    "instruction",
    [
        "Type %postcode% into the 'Postcode' field",
        "Type '2615' into the 'Postcode' field",
        "Type 'Latham' into the 'Suburb' field",
        "Select 'Australian Capital Territory' from the 'State' dropdown",
        "Select 'ACT' from the 'State' dropdown",
        "Type '2' into the 'Quantity' field",
    ],
)
def test_the_shoppers_own_parts_are_not(instruction: str) -> None:
    refuse_made_up_detail(instruction, None, PERSONA)


def test_a_street_field_with_only_a_search_icon_takes_the_street() -> None:
    icon = {"tag": "input", "label": "Address", "lookup": "icon", "value": ""}
    dom = {"controls": [icon, {"tag": "input", "label": "Postcode"}]}
    assert address_part_refusal("Type %street_address% into the 'Address' field", None, dom) is None
    strong = {**icon, "lookup": True}
    assert address_part_refusal("Type %street_address% into the 'Address' field", None, {"controls": [strong]})
    target = SimpleNamespace(description="'Address' text field (empty)")
    assert address_part_refusal("Type %postcode% into it", target, {"controls": [{**icon, "role": "combobox"}]})
