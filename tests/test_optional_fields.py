"""Optional second-line fields are left empty on a retail order (navigator.refuse_optional_field).

A checkout form was filled one field per step, 'Alternative phone' and 'Address line 2' (given %street_address% a
second time) among them, until the step limit.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_optional_field

RETAIL = SiteArchetype.CATALOG_RETAIL
FORM = Observation(dom={"controls": [
    {"tag": "input", "label": "Alternative phone"}, {"tag": "input", "label": "Address line 2"},
    {"tag": "input", "label": "Company (optional)"}, {"tag": "input", "label": "Apartment, suite, etc."},
    {"tag": "input", "label": "Company name", "required": True}, {"tag": "input", "label": "Unit / street number"},
    {"tag": "input", "label": "Email address", "type": "email", "required": True},
]})  # fmt: skip


@pytest.mark.parametrize(
    "instruction",
    ["Type %phone% into the 'Alternative phone' field", "Type %street_address% into the 'Address line 2' field",
     "Type 'Testbooking' into the 'Company (optional)' field", "Type 'Unit 1' into the 'Apartment, suite, etc.' field"],
)  # fmt: skip
def test_an_optional_second_line_is_left_empty(instruction: str) -> None:
    with pytest.raises(SelfExplainedRefusal, match="leave it empty"):
        refuse_optional_field(instruction, None, FORM, RETAIL)


def test_a_targeted_optional_field_is_refused_too() -> None:
    target = SimpleNamespace(description="'Address line 2' text field (empty)", method="fill")
    with pytest.raises(SelfExplainedRefusal, match="Address line 2"):
        refuse_optional_field("Type %street_address% into the field", target, FORM, RETAIL)


@pytest.mark.parametrize(
    ("instruction", "target"),
    [("Type 'Alex' into the 'Company name' field", None),  # required by the scan
     ("Type %phone% into the field", SimpleNamespace(description="'Other phone' text field (empty, required)")),
     ("Type '1' into the 'Unit / street number' field", None),  # the street number itself
     ("Type %email% into the 'Email address' field", None), ("Type %phone% into the 'Phone' field", None),
     ("Click the 'Address line 2' toggle", None)],
)  # fmt: skip
def test_required_and_primary_fields_are_not(instruction: str, target: object) -> None:
    refuse_optional_field(instruction, target, FORM, RETAIL)


def test_off_retail_nothing_is_refused() -> None:
    refuse_optional_field("Type %phone% into the 'Alternative phone' field", None, FORM, SiteArchetype.DATE_BOOKING)
