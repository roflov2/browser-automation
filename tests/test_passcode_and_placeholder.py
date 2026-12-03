"""An emailed passcode goes to the operator, and a field's own example text is never typed as its value.

A made-to-order store's checkout asked to 'Sign in with passcode'; after 'Send passcode' the model was asked to type
the code itself and was refused twice. Earlier it had typed a brief field's placeholder 'E.g. Flyer for summer sale'
into that field.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import STRATEGIES, SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal
from checkout_navigator.engine.navigator import refuse_placeholder_value
from checkout_navigator.engine.verification import code_requested

PASSCODE = """<!doctype html><html><body><h2>Sign in with passcode</h2><p>Check your inbox.</p>
<label for="p">Enter passcode</label><input id="p" type="text" name="passcode"><button>Sign in</button></body></html>"""
VERIFY = """<!doctype html><html><body><input type="text" placeholder="Verification code"><button>Next</button></body></html>"""
NEWS = """<!doctype html><html><body><p>Get our news</p><input type="text" placeholder="Your email"><button>Go</button></body></html>"""


@needs_chrome
@pytest.mark.parametrize(("html", "asks"), [(PASSCODE, True), (VERIFY, True), (NEWS, False)])
def test_a_passcode_field_is_a_code_prompt(tmp_path: Path, html: str, asks: bool) -> None:
    assert bool(on_page(html, tmp_path, code_requested)) is asks


BRIEF = {"tag": "input", "type": "text", "label": "E.g. Flyer for summer sale | brief-title", "xpath": "/i"}


@pytest.mark.parametrize(
    "instruction",
    ["Type 'E.g. Flyer for summer sale' into the 'E.g. Flyer for summer sale' text field",
     "Type 'e.g. a pizza shop in the city' into the 'Describe your business' field"],
)  # fmt: skip
def test_typing_the_placeholder_is_refused(instruction: str) -> None:
    target = SimpleNamespace(description="'E.g. Flyer for summer sale' text field (empty)", method="fill")
    with pytest.raises(SelfExplainedRefusal, match="example"):
        refuse_placeholder_value(instruction, target, Observation(dom={"controls": [BRIEF]}))


def test_typing_a_real_value_is_not() -> None:
    refuse_placeholder_value("Type 'Summer sale' into the 'Title' field", None, Observation(dom={"controls": [BRIEF]}))
    refuse_placeholder_value("Type %email% into the 'Email' field", None, Observation(dom={"controls": [BRIEF]}))


def test_the_retail_strategy_avoids_paid_design_services() -> None:
    text = STRATEGIES[SiteArchetype.CATALOG_RETAIL].lower()
    assert "design service" in text and "template" in text
