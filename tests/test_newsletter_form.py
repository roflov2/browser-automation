"""A newsletter / loyalty sign-up band is not part of the checkout.

On a bag page, a 'Join ... to enjoy treats and rewards [Enter your email address] [Go]' band above the footer headed
the element list. The model typed the email ('the form requires the email address to proceed to checkout'), pressed
Go, and a 'Join / Sign in' panel opened; its required first name, last name and password then ended the run BLOCKED.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.engine.cdp_guard import Observation, SelfExplainedRefusal, scan_dom
from checkout_navigator.engine.classifier import NextActionModel, _blocked_outcome, form_gaps
from checkout_navigator.engine.dom_elements import dom_actions
from checkout_navigator.engine.navigator import refuse_newsletter

BAG = """<!doctype html><html><body><main><h1>Your bag</h1><p>Total (excluding delivery) AU$28.99</p>
<a href="/checkout/login" class="btn checkout-btn">Checkout</a></main>
<section class="loyalty-band"><p>Join our rewards club to enjoy treats and rewards every time you shop</p>
<form><input type="email" required placeholder="Enter your email address" aria-label="Enter your email address">
<button type="submit">Go</button></form></section>
<footer><a href="/help">Help</a></footer></body></html>"""


# A short checkout page: its first step asks for the email, and the order summary beside it offers a sign-up. The whole
# page is under 400 characters, so the step's email field and Continue were read as a sign-up band and refused.
CHECKOUT_DETAILS = """<!doctype html><html><body><a href="/">Continue Shopping</a>
<div class="checkout"><div class="steps"><div class="step"><h2>1 Details</h2><p>Let's start with your email address.</p>
<label for="e">Email address*</label><input id="e" type="email" required><button type="button">Continue</button></div>
<h2>2 Delivery</h2><h2>3 Payment</h2></div>
<div class="summary"><h2>Order Summary</h2><a href="/cart">Edit cart</a><p>Subtotal $8.99</p><p>Total: $4.49</p>
<p>Log in during checkout or <a href="/register">sign up</a> to access exclusive offers</p></div></div></body></html>"""


@needs_chrome
def test_a_short_checkout_step_is_not_a_sign_up_band(tmp_path: Path) -> None:
    dom = on_page(CHECKOUT_DETAILS, tmp_path, scan_dom)
    email = next(c for c in dom["controls"] if c.get("tag") == "input")
    go_on = next(c for c in dom["controls"] if c.get("text") == "Continue")
    assert not email.get("newsletter") and not go_on.get("newsletter")


@needs_chrome
def test_the_band_is_tagged_and_ranked_last(tmp_path: Path) -> None:
    dom = on_page(BAG, tmp_path, scan_dom)
    email = next(c for c in dom["controls"] if c.get("tag") == "input")
    go = next(c for c in dom["controls"] if c.get("text") == "Go")
    assert email.get("newsletter") and go.get("newsletter")
    checkout = next(c for c in dom["controls"] if c.get("text") == "Checkout")
    assert not checkout.get("newsletter")
    descriptions = [a.description for a in dom_actions(dom)]
    assert descriptions[0].startswith("'Checkout'")
    assert any("newsletter sign-up" in d for d in descriptions)
    assert not form_gaps(dom["controls"]).empty_required


SIGNUP_EMAIL = {"tag": "input", "type": "email", "label": "Enter your email address", "newsletter": True,
                "xpath": "/s/input"}  # fmt: skip
GO = {"tag": "button", "text": "Go", "newsletter": True, "xpath": "/s/button"}


@pytest.mark.parametrize(
    ("instruction", "target"),
    [("Click the 'Go' button", SimpleNamespace(description="'Go' button (newsletter sign-up)", method="click")),
     ("Type %email% into the 'Enter your email address' field", None)],
)  # fmt: skip
def test_signing_up_is_refused(instruction: str, target: object) -> None:
    observed = Observation(dom={"controls": [SIGNUP_EMAIL, GO]})
    with pytest.raises(SelfExplainedRefusal, match="newsletter"):
        refuse_newsletter(instruction, target, observed)


def test_a_checkout_email_field_is_not_refused() -> None:
    field = {"tag": "input", "type": "email", "label": "Email address", "xpath": "/f/input"}
    refuse_newsletter("Type %email% into the 'Email address' field", None, Observation(dom={"controls": [field]}))


def test_a_block_on_the_sign_up_panel_our_click_opened_is_only_stuck() -> None:
    reason = ("Progression is blocked because essential fields ('dwfrm_profile_customer_firstname', "
              "'dwfrm_profile_customer_lastname', 'dwfrm_profile_login_password') are required")  # fmt: skip
    decision = NextActionModel(instruction=None, blocked_reason=reason, reason="sign-up fields")
    history = ["step 8: Click the 'Go' button -> ok (a panel opened)"]
    outcome = _blocked_outcome(decision, Observation(), {}, history)
    assert outcome is not None and outcome.stuck and not outcome.blocked_reason
    first = _blocked_outcome(NextActionModel(instruction=None, blocked_reason=reason, reason="x"), Observation(), {}, [])
    assert first is not None and first.blocked_reason


# A checkout's contact block: the order's email (its note names the confirmation email and tax invoice) beside a tick
# box to join the rewards club, the rest of the form below, and a footer sign-up band. The contact block is short and
# says 'join' and 'rewards', so its required email was refused as a newsletter sign-up and the form could not be done.
ORDER_EMAIL = """<!doctype html><html><body><main><h1>Delivery details</h1>
<div class="contact"><label for="em">Email address*</label><input id="em" type="email" aria-required="true">
<p>A confirmation email and tax invoice will be sent to this address</p>
<label><input type="checkbox"> Keep me posted and join our rewards club</label></div>
<div class="names"><label>First name*<input name="first" required></label><label>Last name*<input name="last" required>
</label><label>Phone*<input name="phone" type="tel" required></label><label>Address*<input name="addr" required></label>
</div><button type="button">Continue to payment</button></main>
<footer><div class="band"><p>Subscribe to our newsletter</p><input type="email" placeholder="Your email">
<button>Subscribe</button></div></footer></body></html>"""
# The same block with no order wording: a required email beside a 'join' tick box and the step's own 'Continue'.
REQUIRED_EMAIL = ORDER_EMAIL.replace(
    "<p>A confirmation email and tax invoice will be sent to this address</p>", "<button>Continue</button>"
)


@needs_chrome
@pytest.mark.parametrize("html", [ORDER_EMAIL, REQUIRED_EMAIL], ids=["order-wording", "required"])
def test_the_order_email_is_not_a_sign_up_but_the_band_still_is(tmp_path: Path, html: str) -> None:
    dom = on_page(html, tmp_path, scan_dom)
    fields = [c for c in dom["controls"] if c.get("tag") == "input" and c.get("type") == "email"]
    order, band = (next(c for c in fields if "Email address" in c["label"]),
                   next(c for c in fields if "Your email" in c["label"]))  # fmt: skip
    assert not order.get("newsletter")
    assert band.get("newsletter")


# The checkout's 'enter your email -> Next' step (Phase 5 #15): its text says 'help you sign up', its email has no
# `required`, and the order summary is a sibling column. Both controls were tagged as a newsletter and refused 9 times.
GUEST_EMAIL = """<!doctype html><html><body><div class="checkout"><div class="main"><h1>Guest Checkout</h1>
<ol class="progress"><li>1. Order Details</li><li>2. Payment</li></ol>
<div class="identify"><p>Let's get started! Enter your email address so we can find your account (if you have one) or
help you sign up (it's easy, we promise!).</p><input type="email" placeholder="Enter your email address">
<button>Next</button><p>This site is protected by reCAPTCHA.</p></div></div>
<div class="side"><h2>Order Summary</h2><p>Subtotal $32.00</p><p>Total $32.00</p><button>My Bag - 2 items</button></div>
</div></body></html>"""


@needs_chrome
@pytest.mark.parametrize("folder", ["checkout", "account"])
def test_the_checkout_s_email_step_is_not_a_sign_up(tmp_path: Path, folder: str) -> None:
    where = tmp_path / folder
    where.mkdir()
    dom = on_page(GUEST_EMAIL, where, scan_dom)
    email = next(c for c in dom["controls"] if c.get("tag") == "input")
    step = next(c for c in dom["controls"] if c.get("text") == "Next")
    assert not email.get("newsletter") and not step.get("newsletter")
    observed = Observation(dom=dom, url="https://shop.example/en-au/checkout/")
    refuse_newsletter("Type %email% into the 'Enter your email address' field", None, observed)
