"""Fix 4: a click meant to open a page that leaves the URL unchanged is not reported as a plain 'ok'."""

from __future__ import annotations

from typing import Any

from stagehand._generated.models import Action

from checkout_navigator.engine.cdp_guard import Observation, compute_dom_hash
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import _outcome_note

URL = "https://shop.example/"
CARD_LINK = {"tag": "a", "text": "1/2 PRICE! Huawei Fit 4 Watch $147", "label": ""}
SLIDE = {"tag": "a", "text": "Slide 1 of 5: Bose", "label": "", "in_carousel": True}


def scan(*controls: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {"controls": list(controls), "dialogs": 0, "overlay": False, "headings": ["Deals"], "text_len": 900, **extra}


def card_click(selector: str = "xpath=/html/body/main/div[2]/a[3]") -> NextAction:
    card = Action(selector=selector, description="Huawei Fit 4 Watch, $147", method="click", arguments=[])
    return NextAction(instruction="Click the 'Huawei Fit 4 Watch' card", target=card)


def test_a_carousel_alone_does_not_change_the_hash() -> None:
    before = Observation(dom=scan(CARD_LINK, SLIDE), url=URL)
    after = Observation(dom=scan(CARD_LINK, {**SLIDE, "text": "Slide 2 of 5: Sony"}), url=URL)
    assert compute_dom_hash(before) == compute_dom_hash(after)


def test_carousel_headings_and_text_are_left_out_of_the_hash() -> None:
    before = scan(CARD_LINK, headings=["Deals", "Bose"], headings_stable=["Deals"], text_len_stable=500)
    after = scan(CARD_LINK, headings=["Deals", "Sony"], headings_stable=["Deals"], text_len=1400, text_len_stable=500)
    assert compute_dom_hash(Observation(dom=before)) == compute_dom_hash(Observation(dom=after))


def test_a_link_click_that_left_the_url_unchanged_did_not_open() -> None:
    before = Observation(dom=scan(CARD_LINK, SLIDE), url=URL)
    after = scan(CARD_LINK, {**SLIDE, "text": "Slide 2 of 5: Sony"})
    assert _outcome_note(True, before, after, URL, card_click()) == "ok (same page: the link did not open)"


def test_a_product_card_named_in_the_instruction_did_not_open() -> None:
    before = Observation(dom=scan(SLIDE), url=URL)
    after = scan({**SLIDE, "text": "Slide 2 of 5"})
    decision = NextAction(instruction="Click the product card for 'Red Size 10 Runner' with a price of $40.")
    assert _outcome_note(True, before, after, URL, decision) == "ok (same page: the link did not open)"


def test_a_quoted_label_of_a_scanned_link_counts_as_a_link() -> None:
    before = Observation(dom=scan(CARD_LINK), url=URL)
    decision = NextAction(instruction="Click 'Huawei Fit 4 Watch'")  # no target: matched to the scanned <a>
    assert _outcome_note(True, before, scan(CARD_LINK), URL, decision) == "ok (same page: the link did not open)"


def test_a_link_that_opened_a_page_is_ok() -> None:
    before = Observation(dom=scan(CARD_LINK), url=URL)
    assert _outcome_note(True, before, {}, URL + "p/huawei", card_click()) == "ok (new page)"


def test_clicks_meant_to_stay_on_the_page_keep_ok() -> None:
    before = Observation(dom=scan({"tag": "button", "text": "M", "checked": False}), url=URL)
    after = scan({"tag": "button", "text": "M", "checked": True})
    swatch = Action(selector="xpath=//ul/li[2]/a", description="Size M swatch", method="click", arguments=[])
    decision = NextAction(instruction="Click the 'M' size swatch", target=swatch)
    assert _outcome_note(True, before, after, URL, decision) == "ok"


def test_a_button_click_still_compares_the_hash() -> None:
    button = Action(selector="xpath=//button[1]", description="'Add to cart' button", method="click", arguments=[])
    decision = NextAction(instruction="Click 'Add to cart'", target=button)
    before = Observation(dom=scan(SLIDE), url=URL)
    assert _outcome_note(True, before, scan({**SLIDE, "text": "x"}), URL, decision) == "no visible effect (same page)"
    assert _outcome_note(True, before, scan(SLIDE, text_len=2000), URL, decision) == "ok"


def test_a_dialog_still_wins() -> None:
    before = Observation(dom=scan(CARD_LINK), url=URL)
    after = scan(CARD_LINK, dialogs=1, overlay=True)
    assert _outcome_note(True, before, after, URL, card_click()) == "ok (opened a dialog; same page)"


def test_a_step_inside_an_unreadable_frame_is_not_called_no_effect(monkeypatch: Any) -> None:
    """A checkout form in another site's frame took every field; each step read 'no visible effect', and the run
    scrolled to recover and was told 14 actions changed nothing."""
    import asyncio  # noqa: PLC0415

    from checkout_navigator.engine import navigator  # noqa: PLC0415

    dom = scan({"tag": "a", "text": "Shop", "xpath": "/html[1]/body[1]/a[1]"}, opaque_frame=True)
    before = Observation(dom=dom, url=URL)

    class Page:
        async def url(self) -> str:
            return URL

    async def same(_page: Any) -> dict[str, Any]:
        return dom

    monkeypatch.setattr(navigator, "scan_dom", same)
    decision = NextAction(instruction="Type %first_name% into the 'First Name' field", reason="r")
    framed = {"acted_selector": "xpath=/html[1]/body[1]/div[1]/iframe[1]/html[1]/body[1]/form[1]/input[1]"}
    note = asyncio.run(navigator._step_note(Page(), True, before, decision, framed))
    assert note == navigator.IN_FRAME_NOTE
    plain = {"acted_selector": "xpath=/html[1]/body[1]/form[1]/input[1]"}
    assert asyncio.run(navigator._step_note(Page(), True, before, decision, plain)) == navigator.NO_VISIBLE_EFFECT
    history = [f"step 4: Type %first_name% into the 'First Name' field -> {note}"]
    stagnation = navigator.Stagnation()
    assert not asyncio.run(navigator._recover(Page(), 5, URL, stagnation, {}, history, before))
    assert len(history) == 1
