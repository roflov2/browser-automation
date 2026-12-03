"""The scan's counts for Step 0, and the store check that overrides the model (landing_facts.py)."""

from __future__ import annotations

from typing import Any

from checkout_navigator.engine.landing_facts import page_facts, store_evidence


def _card(i: int) -> dict[str, Any]:
    return {"tag": "a", "text": f"Linen shirt {i}", "card": f"Linen shirt {i} $49.99", "card_id": f"/div[{i}]"}


CART = {"tag": "a", "text": "Bag", "label": "View bag"}
BUY = {"tag": "button", "text": "Add to cart"}
FLIGHTS: dict[str, Any] = {
    "title": "Cheap flights",
    "controls": [
        {"tag": "input", "type": "text", "label": "From"},
        {"tag": "input", "type": "text", "label": "To"},
        {"tag": "input", "type": "text", "label": "Depart date"},
        {"tag": "button", "text": "Search flights"},
        *({"tag": "a", "text": f"Sydney to Melbourne from ${i}9"} for i in range(8)),  # fares, but no cart
    ],
}


def test_a_product_grid_with_a_cart_is_a_store() -> None:
    assert store_evidence({"controls": [*map(_card, range(6)), CART]})


def test_buy_buttons_on_several_products_are_a_store() -> None:
    assert store_evidence({"controls": [BUY, BUY, BUY]})


def test_a_few_prices_or_no_cart_are_not() -> None:
    assert not store_evidence({"controls": [*map(_card, range(5)), CART]})
    assert not store_evidence({"controls": list(map(_card, range(10)))})
    assert not store_evidence(FLIGHTS)


def test_the_facts_count_what_the_page_has() -> None:
    facts = page_facts(FLIGHTS)
    assert "title: Cheap flights" in facts
    assert "date fields: 1, origin/destination fields: 2" in facts
    assert "cart / bag / basket / trolley link: no" in facts
    store = page_facts({"controls": [*map(_card, range(7)), CART, BUY], "dialogs": 1})
    assert "links showing a price (product cards): 7" in store and "add-to-cart / buy-now buttons: 1" in store
    assert "open dialog or overlay: yes" in store
