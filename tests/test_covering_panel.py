"""A covering panel is described, not 'closed first': a cart drawer's own buttons are named, and the stagnation hint
points at an element that can be used."""

from __future__ import annotations

from typing import Any

from stagehand._generated.models import Action

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine.cdp_guard import Observation, not_clickable_hint
from checkout_navigator.engine.classifier import _decision_prompt, described_cart_button, panel_line
from checkout_navigator.engine.navigator import Stagnation, first_unflagged, note_stagnation

DRAWER = "Item added to your cart! EZVIZ EP3X Pro "
COVERED = f"covered by '{DRAWER}'"
LISTED = [
    "Button to close the cookie modal banner.",
    "Search box for searching products, brands, and more.",
    "Add to cart button for the currently displayed product.",
    "Category link for 'Home security and monitoring'.",
    "Category link for 'Security cameras'.",
    "Textbox prompting to enter postcode or suburb for availability check.",
    "Review cart button that previews the items in the shopping cart.",
]


def action(index: int, description: str) -> Action:
    return Action(selector=f"xpath=//button[{index + 1}]", description=description, method="click", arguments=[])


def drawer_page(dom: dict[str, Any] | None = None) -> Observation:
    """The run's element list after 'Add to cart': six elements under the drawer, its Review cart button free."""
    return Observation(
        actions=[action(i, d) for i, d in enumerate(LISTED)], blocked=dict.fromkeys(range(6), COVERED),
        dom=dom or {}, url="https://shop.example/products/ezviz",
    )  # fmt: skip


def test_the_covered_flag_does_not_say_close() -> None:
    assert "close" not in not_clickable_hint("covered by 'X'").lower()
    assert not_clickable_hint("covered by 'X'") == "covered by 'X'; do not choose"


def test_the_prompt_names_the_drawers_own_button() -> None:
    prompt = _decision_prompt(drawer_page(), [], NavigatorConfig().context())
    assert f"A cart panel is open ('{DRAWER.strip()}'): use its 'Review cart' button. Don't close it." in prompt
    assert "close it with" not in prompt and "close it before" not in prompt
    assert "close that first" not in prompt
    # The line sits right above the elements.
    assert "target_index):\nA cart panel is open" in prompt


def test_the_panel_line_prefers_the_scanned_popup_controls() -> None:
    dom = {"overlay": True, "overlay_text": "Item added to your cart!", "popup_controls": [
        {"text": "×", "label": "Close", "xpath": "/x"}, {"text": "Review cart", "label": "", "xpath": "/r"},
        {"text": "Checkout", "label": "", "xpath": "/c"},
    ]}  # fmt: skip
    observed = Observation(actions=[action(0, LISTED[0])], blocked={0: COVERED}, dom=dom)
    assert panel_line(observed) == (
        f"A cart panel is open ('{DRAWER.strip()}'): use its 'Review cart' / 'Checkout' button. Don't close it."
    )
    # Open with nothing covered in the list: still named.
    assert panel_line(Observation(dom=dom)).startswith("A cart panel is open ('Item added to your cart!')")


def test_another_popup_is_closed_with_its_close_button() -> None:
    dom = {"overlay": True, "popup_controls": [{"text": "JOIN & GET MY $10"}, {"text": "", "label": "Close dialog"}]}
    observed = Observation(actions=[action(0, "Shop now link")], blocked={0: "covered by 'JB HI-FI PERKS'"}, dom=dom)
    assert (
        panel_line(observed) == "A popup covers the page ('JB HI-FI PERKS'): close it with its 'Close dialog' button."
    )


def test_a_popup_whose_buttons_are_not_listed() -> None:
    observed = Observation(actions=[action(0, "Shop now link"), action(1, "Women link")],
                           blocked={0: "covered by 'Sign up'", 1: "covered by 'Sign up'"})  # fmt: skip
    assert panel_line(observed) == (
        "A popup covers the page ('Sign up'); its buttons aren't in the list: scroll, or look for its close button."
    )


def test_a_short_sticky_link_over_one_element_is_not_a_popup() -> None:
    """A fixed 'Back' link over an order summary's 'Edit': the model pressed Back to the cart three times."""
    observed = Observation(actions=[action(0, "Edit link"), action(1, "Back link")], blocked={0: "covered by 'Back'"})
    assert panel_line(observed) == ""


def test_no_line_when_nothing_is_covered() -> None:
    assert panel_line(Observation(actions=[action(0, "Checkout button")])) == ""


def test_cart_buttons_are_read_from_anywhere_in_a_short_description() -> None:
    assert described_cart_button("Review cart button that previews the items in the shopping cart.") == "Review cart"
    assert described_cart_button("Navigate to checkout button available") == "Checkout"
    assert described_cart_button("Button labeled 'Review cart' from added items banner.") == "Review cart"
    assert described_cart_button("Checkout link in the header") is None
    assert described_cart_button("Cart icon showing 1 item") is None
    assert described_cart_button("Paragraph about checkout times") is None  # neither a button nor a link


def test_the_stagnation_hint_names_the_first_usable_element() -> None:
    guard = Stagnation(count=3)
    assert guard.message(drawer_page()) == (
        "3 actions in a row changed nothing on this page. Try 'Review cart button that previews the items in the "
        "shopping cart.' instead."
    )
    assert first_unflagged(Observation(actions=[action(0, "x")], blocked={0: COVERED})) is None
    popup = Observation(dom={"overlay": True, "overlay_text": "Seen it cheaper?"})
    assert guard.message(popup) == (
        "3 actions in a row changed nothing on this page. A popup is open ('Seen it cheaper?'): close it with its own "
        "close button first."
    )
    cart = Observation(dom={"overlay": True, "overlay_text": "Added to bag", "popup_controls": [{"text": "Checkout"}]})
    assert "click its Checkout / View cart button" in guard.message(cart)
    form = Observation(dom={"controls": [{"tag": "input", "label": "Postcode", "error": "Enter a valid postcode"}]})
    assert guard.message(form) == (
        "3 actions in a row changed nothing on this page. The form is not finished: field errors: 'Postcode' — "
        '"Enter a valid postcode". Fix those before pressing a submit button.'
    )
    assert "popup" not in guard.message(Observation()).lower()


def test_one_hint_line_that_updates() -> None:
    history: list[str] = []
    guard = Stagnation()
    for step, count in ((16, 3), (17, 4), (18, 5)):
        guard.count = count
        note_stagnation(history, f"step {step}: {guard.message(drawer_page())}")
        history.append(f"step {step}: Click the 'Close' button refused: the target is {COVERED}")
    hints = [h for h in history if "actions in a row" in h]
    assert len(hints) == 1 and hints[0].startswith("step 18: 5 actions in a row")
    assert len(history) == 4
