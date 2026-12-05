"""A product option drawn as a plain link, whose text is the option ('8', '3XS') and whose own label names the group
('Size 8, available'), is listed as that group's option and ranked with the product's other options.

On a product page the size links ranked 78th and 79th of 80, below the 40 the model is shown: colour swatches, review
filters, promo links and recommended products came first, and 'Add To Bag' answered 'Please select a size' for 30
steps."""

from __future__ import annotations

from typing import Any

from checkout_navigator.engine.dom_elements import MAX_ELEMENTS, dom_actions


def _page() -> list[dict[str, Any]]:
    colours = [{"tag": "a", "text": "", "label": f"Select Colour: SHADE {i}", "xpath": f"/c[{i}]", "y": 600,
                "in_view": True} for i in range(12)]  # fmt: skip
    reviews = [{"tag": "li", "role": "option", "choice": True, "group": "Select a row below to filter reviews.",
                "option": f"{i} stars", "xpath": f"/r[{i}]", "y": 3000} for i in range(5)]  # fmt: skip
    products = [{"tag": "a", "text": f"Rib Tank {i}", "card": f"Rib Tank {i} $19.99", "href": f"/p/{i}",
                 "xpath": f"/p[{i}]", "y": 4000 + i} for i in range(40)]  # fmt: skip
    sizes = [{"tag": "a", "text": size, "label": f"Size {size}, available", "href": "#", "xpath": f"/s[{i}]",
              "y": 736, "in_view": True} for i, size in enumerate(["3XS", "2XS", "XS", "S", "M"])]  # fmt: skip
    guide = {"tag": "a", "text": "Size Guide", "label": "View Size Guide", "xpath": "/g", "y": 675, "in_view": True}
    add = {"tag": "button", "text": "Add To Bag", "xpath": "/add", "y": 800, "in_view": True}
    return [*colours, guide, *sizes, add, *reviews, *products]


def test_size_links_are_options_the_model_is_shown() -> None:
    shown = [a.description for a in dom_actions({"controls": _page()}, MAX_ELEMENTS)]
    for size in ["3XS", "2XS", "XS", "S", "M"]:
        assert f"'Size' option '{size}' (not selected)" in shown


def test_the_size_guide_and_a_selected_size() -> None:
    controls = [{"tag": "a", "text": "Size Guide", "label": "View Size Guide", "xpath": "/g", "y": 1},
                {"tag": "a", "text": "8", "label": "Size 8, selected", "xpath": "/s", "y": 2}]  # fmt: skip
    shown = [a.description for a in dom_actions({"controls": controls})]
    assert "'Size Guide' link" in shown
    assert "'Size' option '8' (selected)" in shown


def test_a_link_whose_label_names_another_text_is_left_alone() -> None:
    controls = [{"tag": "a", "text": "Shop now", "label": "Size guide for women", "xpath": "/a", "y": 1}]
    assert [a.description for a in dom_actions({"controls": controls})] == ["'Shop now' link"]
