"""The element list built from the DOM scan, with no observe() call (dom_elements.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.engine.cdp_guard import scan_dom
from checkout_navigator.engine.classifier import described_cart_button
from checkout_navigator.engine.dom_elements import describe, dom_actions
from checkout_navigator.engine.navigator import select_action


def _control(**fields: Any) -> dict[str, Any]:
    return {"tag": "button", "text": "", "label": "", "xpath": f"/html[1]/body[1]/x[{len(fields)}]", **fields}


def test_ranking_dialog_then_fields_then_forward_then_cards_then_chrome() -> None:
    controls = [
        _control(tag="a", text="Women", region="nav", xpath="/n", y=10),
        _control(tag="a", text="Privacy policy", region="footer", xpath="/f", y=3000),
        _control(tag="a", text="Ribbed Socks $9.95", xpath="/card", y=600),
        _control(text="Add to bag", xpath="/add", y=500),
        _control(tag="input", type="email", label="Email", required=True, xpath="/email", y=400),
        _control(text="Accept cookies", in_dialog=True, xpath="/cookie", y=900),
        _control(text="Learn more", xpath="/more", y=700),
    ]
    order = [a.selector for a in dom_actions({"controls": controls})]
    assert order == ["xpath=/cookie", "xpath=/email", "xpath=/add", "xpath=/card", "xpath=/more", "xpath=/n",
                     "xpath=/f"]  # fmt: skip


def test_unusable_controls_are_left_out() -> None:
    controls = [
        _control(text="Checkout", disabled=True, xpath="/disabled"),  # a disabled button cannot be pressed
        _control(text="In a frame"),  # no xpath key below
        _control(text="Hidden copy", a11y_hidden=True, xpath="/hidden"),
        _control(tag="input", type="text", label="Postcode", disabled=True, xpath="/field"),  # a field: kept
    ]
    controls[1].pop("xpath")
    assert [a.selector for a in dom_actions({"controls": controls})] == ["xpath=/field"]


def test_methods_and_descriptions() -> None:
    email = _control(tag="input", type="email", label="Email | email", required=True, xpath="/e")
    state = _control(tag="select", label="State", value="Please select", xpath="/s")
    size = _control(tag="button", choice=True, group="Size", option="M", xpath="/m")
    add = _control(text="Add to bag", in_dialog=True, xpath="/a")
    actions = {a.selector: a for a in dom_actions({"controls": [email, state, size, add]})}
    assert (actions["xpath=/e"].method, actions["xpath=/e"].description) == (
        "fill",
        "'Email' text field (empty, required)",
    )
    assert actions["xpath=/s"].method == "selectOptionFromDropdown"
    assert actions["xpath=/s"].description == "'State' dropdown (empty)"
    assert actions["xpath=/m"].description == "'Size' option 'M' (not selected)"
    assert actions["xpath=/a"].description == "'Add to bag' button (in the open dialog)"


def test_the_cart_panel_rules_read_the_new_descriptions() -> None:
    assert described_cart_button(describe(_control(text="Review cart", in_dialog=True))) == "Review cart"


def test_a_dropdown_gets_the_option_the_instruction_quotes() -> None:
    state = Action(selector="xpath=/s", description="'State' dropdown (empty)", method="selectOptionFromDropdown",
                   arguments=[])  # fmt: skip
    chosen = select_action("Select 'ACT' from the 'State' dropdown", state)
    assert chosen is not None and chosen.arguments == ["ACT"]
    assert select_action("Click the 'State' dropdown", state) is None  # no option named: resolve afresh
    button = Action(selector="xpath=/b", description="'Go' button", method="click", arguments=[])
    assert select_action("Click 'Go'", button) is button


PAGE = """<!doctype html><html><body>
<header><nav><a href="#w">Women</a> <a href="#m">Men</a></nav><input type="search" aria-label="Search products"></header>
<main>
  <a href="#p1">Ribbed Socks $9.95</a>
  <form><label for="e">Email</label><input id="e" type="email" required>
    <label for="st">State</label><select id="st"><option value="">Please select</option><option>ACT</option></select>
    <button type="button">Continue</button></form>
</main>
<footer><a href="#t">Terms</a></footer>
<div role="dialog" aria-modal="true" style="position:fixed;bottom:0;left:0;right:0;background:#fff">
  We use cookies <button>Accept cookies</button></div>
</body></html>"""


@needs_chrome
def test_the_scan_yields_actions_that_point_at_their_elements(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[list[str], list[str]]:
        actions = dom_actions(await scan_dom(page))
        texts = []
        for action in actions:
            xpath = action.selector.removeprefix("xpath=")
            texts.append(await page.evaluate(
                f"(() => {{ const n = document.evaluate({xpath!r}, document, null, 9, null).singleNodeValue;"
                " return n ? (n.innerText || n.getAttribute('aria-label') || n.id || '').trim() : null; })()"
            ))  # fmt: skip
        return [a.description for a in actions], texts

    descriptions, texts = on_page(PAGE, tmp_path, check)
    assert descriptions[0] == "'Accept cookies' button (in the open dialog)"
    assert descriptions[1].startswith("'Email' text field (empty, required")
    assert descriptions[2].startswith("'State' dropdown")
    names = [d.split("'")[1] for d in descriptions]
    assert names.index("Continue") < names.index("Ribbed Socks $9.95") < names.index("Women")
    assert descriptions[-1] == "'Terms' link (in the footer)"
    assert "'Women' link (in the header / navigation)" in descriptions
    assert None not in texts and texts[0] == "Accept cookies"


def test_listing_filters_rank_below_products() -> None:
    controls = [
        _control(
            tag="input",
            type="checkbox",
            choice=True,
            group="Product Category",
            option="TV Wall Brackets has 68 products",
            xpath="/facet",
            y=100,
        ),
        _control(
            tag="input", type="checkbox", choice=True, group="add Hisense TV", option="Compare", xpath="/cmp", y=150
        ),
        _control(tag="a", text="Hisense 40in Smart TV $399", xpath="/card", y=300),
        _control(tag="button", choice=True, group="Size", option="M", xpath="/size", y=400),
    ]
    order = [a.selector for a in dom_actions({"controls": controls})]
    assert order.index("xpath=/size") < order.index("xpath=/card") < order.index("xpath=/facet")
    assert order.index("xpath=/card") < order.index("xpath=/cmp")


def test_a_card_button_is_named_by_its_card() -> None:
    add = _control(text="Add to Cart", card="Ozito 18V Drill $99", xpath="/a")
    assert dom_actions({"controls": [add]})[0].description == "'Add to Cart' button for 'Ozito 18V Drill $99'"


def test_many_option_groups_are_a_listings_filters() -> None:
    groups = ["Brand", "Price", "Colour", "Type", "Rating"]
    controls = [_control(tag="button", choice=True, group=g, option="x", xpath=f"/{g}", y=100) for g in groups]
    controls.append(_control(tag="a", text="Hisense TV $399", xpath="/card", y=300))
    assert dom_actions({"controls": controls})[0].selector == "xpath=/card"


CARDS = (
    """<!doctype html><html><body>
<header><nav>"""
    + "".join(f'<a href="#m{i}">Menu item {i}</a> ' for i in range(150))
    + """</nav></header>
<main><div class="card"><h3>Ozito 18V Drill</h3><span>$99.00</span><button>Add to Cart</button></div>
<div class="card"><h3>Ryobi Sander</h3><span>$59.00</span><button>Add to Cart</button></div></main>
</body></html>"""
)


@needs_chrome
def test_a_long_menu_does_not_crowd_out_the_page_and_card_buttons_carry_their_card(tmp_path: Path) -> None:
    async def check(page: Any) -> list[str]:
        return [a.description for a in dom_actions(await scan_dom(page))]

    descriptions = on_page(CARDS, tmp_path, check)
    assert descriptions[:2] == ["'Add to Cart' button for 'Ozito 18V Drill $99.00'",
                                "'Add to Cart' button for 'Ryobi Sander $59.00'"]  # fmt: skip


def test_cart_side_fields_and_continue_shopping_rank_low() -> None:
    controls = [
        _control(tag="input", type="text", label="Coupon code", required=True, error="Coupon code", xpath="/coupon"),
        _control(text="Continue shopping", xpath="/back"),
        _control(text="Checkout", xpath="/checkout"),
    ]
    assert dom_actions({"controls": controls})[0].selector == "xpath=/checkout"


def test_one_link_per_product_card() -> None:
    card = "Grants Mild Mint Toothpaste 110g $2.70"
    controls = [
        _control(tag="a", text="$2.70 $2 . 70", card=card, xpath="/price"),
        _control(tag="a", text="4.6 out of 5 stars 136", card=card, xpath="/stars"),
        _control(tag="a", text="Grants of Australia Mild Mint Natural Toothpaste, 110g", card=card, xpath="/title"),
        _control(text="Add to Cart", card=card, xpath="/add"),
    ]
    assert sorted(a.selector for a in dom_actions({"controls": controls})) == ["xpath=/add", "xpath=/title"]


MANY = (
    """<!doctype html><html><body><main>
<section>"""
    + "".join(f'<a href="#r{i}">Recommended item {i} $9</a> ' for i in range(400))
    + """</section>
<div id="buy"><span>$12.00</span><button>Add to Cart</button><button>Buy Now</button></div>
</main></body></html>"""
)


@needs_chrome
def test_a_page_with_hundreds_of_links_keeps_its_buttons(tmp_path: Path) -> None:
    async def check(page: Any) -> list[str]:
        dom = await scan_dom(page)
        return [str(c.get("text")) for c in dom.get("controls") or []]

    texts = on_page(MANY, tmp_path, check)
    assert len(texts) <= 200 and "Add to Cart" in texts and "Buy Now" in texts


OVERLAY = """<!doctype html><html><body><main><h1>Mild Mint Toothpaste</h1><span>$2.70</span>
<span class="a-button" style="position:relative;display:inline-block;width:200px;height:32px;background:#fd0">
  <input id="add" type="submit" value="Add to cart" aria-labelledby="add-label"
         style="position:absolute;inset:0;width:100%;height:100%;opacity:0.01;cursor:pointer">
  <span id="add-label" style="line-height:32px">Add to cart</span></span>
</main></body></html>"""


@needs_chrome
def test_a_transparent_submit_over_its_label_is_listed_and_clickable(tmp_path: Path) -> None:
    from checkout_navigator.engine.cdp_guard import actions_checked  # noqa: PLC0415

    async def check(page: Any) -> tuple[list[str], Any]:
        actions = dom_actions(await scan_dom(page))
        return [a.description for a in actions], await actions_checked(page, actions, len(actions))

    descriptions, (unavailable, blocked, _) = on_page(OVERLAY, tmp_path, check)
    assert descriptions[0].startswith("'Add to cart' button")
    assert not unavailable and not blocked


def test_a_chat_box_is_not_a_form_field_to_fill() -> None:
    controls = [
        _control(tag="input", type="text", label="Ask me a question", required=True, xpath="/chat"),
        _control(text="Add to cart", xpath="/add"),
    ]
    assert dom_actions({"controls": controls})[0].selector == "xpath=/add"


PARKED = """<!doctype html><html><body><main><a href="#p">Game Over Socks $14.95</a></main>
<div role="dialog" aria-modal="true" style="position:fixed;top:0;left:-3000px;width:400px;height:300px">
  Join our mailing list <input type="email" aria-label="Email"><button>Close</button></div>
</body></html>"""


@needs_chrome
def test_a_modal_parked_off_screen_is_not_the_open_dialog(tmp_path: Path) -> None:
    async def check(page: Any) -> list[str]:
        return [a.description for a in dom_actions(await scan_dom(page))]

    descriptions = on_page(PARKED, tmp_path, check)
    assert not any("in the open dialog" in d for d in descriptions)
    assert descriptions.index("'Game Over Socks $14.95' link") < descriptions.index("'Close' button")


SHADOW = """<!doctype html><html><body><main><h1>Search results</h1><search-results></search-results></main>
<script>
customElements.define('search-results', class extends HTMLElement {
  connectedCallback() {
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = Array.from({ length: 8 }, (_, i) => `<a href="#p${i}">Socks ${i} $9.95</a>`).join(' ');
  }
});
</script></body></html>"""


SHADOW_BUY_BOX = """<!doctype html><html><body><main><h1>Laptop</h1><buy-box></buy-box></main><p id="out"></p>
<script>
customElements.define('buy-box', class extends HTMLElement {
  connectedCallback() {
    const root = this.attachShadow({ mode: 'open' });
    root.innerHTML = '<div><span>$699.00</span><button id="add">Add to cart</button></div>';
    root.getElementById('add').addEventListener('click', () => { document.getElementById('out').textContent = 'added'; });
  }
});
</script></body></html>"""


@needs_chrome
def test_controls_in_shadow_dom_are_listed_with_hop_xpaths(tmp_path: Path) -> None:
    """The Iconic, Best & Less, HP: size pickers and buy boxes drawn in shadow roots made every step an observe()
    call (33k tokens each on HP). They are listed with '<host>//<path in the shadow root>' xpaths."""

    async def check(page: Any) -> tuple[list[str], int]:
        dom = await scan_dom(page)
        return [str(c.get("xpath")) for c in dom["controls"] if "Socks" in str(c.get("text"))], dom["shadow_controls"]

    xpaths, unlisted = on_page(SHADOW, tmp_path, check)
    assert len(xpaths) == 8 and unlisted == 0
    assert xpaths[0] == "/html[1]/body[1]/main[1]/search-results[1]//a[1]"


@needs_chrome
def test_a_shadow_control_is_read_and_clicked_through_its_hop_xpath(tmp_path: Path) -> None:
    from checkout_navigator.engine.cdp_guard import actions_unavailable, element_text  # noqa: PLC0415

    async def check(page: Any) -> tuple[str, Any, str]:
        [add] = [c for c in (await scan_dom(page))["controls"] if c.get("text") == "Add to cart"]
        selector = f"xpath={add['xpath']}"
        text = await element_text(page, selector)
        action = Action(selector=selector, description="'Add to cart' button", method="click", arguments=[])
        unavailable = await actions_unavailable(page, [action])
        await page.locator(selector).click()
        return text, unavailable, await page.evaluate("document.getElementById('out').textContent")

    text, unavailable, out = on_page(SHADOW_BUY_BOX, tmp_path, check)
    assert text.startswith("Add to cart") and not unavailable.get(0) and out == "added"


STYLED_DROPDOWN = """<!doctype html><html><body><div role="dialog" aria-modal="true">
<label>City/Suburb</label>
<span><select style="position:absolute;opacity:0;width:1px;height:1px"><option>Choose city or suburb</option>
<option>LATHAM</option></select>
<span role="button" aria-hidden="true" style="display:inline-block;width:300px;height:30px;border:1px solid">
Choose city or suburb</span></span>
<button>Use this address</button></div></body></html>"""


@needs_chrome
def test_a_styled_dropdown_hidden_from_accessibility_but_on_screen_is_listed(tmp_path: Path) -> None:
    """Its select is hidden and the box beside it is focusable: listed as the dropdown, at the box (18a)."""

    async def check(page: Any) -> list[tuple[str, str, str]]:
        return [(a.description, str(a.method), str(a.selector)) for a in dom_actions(await scan_dom(page))]

    listed = on_page(STYLED_DROPDOWN, tmp_path, check)
    assert any(d.startswith("'Choose city or suburb") and " dropdown (empty" in d and m == "selectOptionFromDropdown"
               and s == "xpath=/html[1]/body[1]/div[1]/span[1]/span[1]" for d, m, s in listed), listed


TRANSPARENT_SELECT = """<!doctype html><html><body><label for="city">City/Suburb</label>
<span style="position:relative;display:inline-block;width:300px;height:30px">
<span aria-hidden="true" style="line-height:30px">Choose city or suburb</span>
<select id="city" style="position:absolute;inset:0;width:100%;height:100%;opacity:0">
<option>Choose city or suburb</option><option>LATHAM</option></select></span></body></html>"""


@needs_chrome
def test_a_transparent_select_over_its_button_is_a_listed_dropdown(tmp_path: Path) -> None:
    async def check(page: Any) -> list[tuple[str, str]]:
        return [(a.description, str(a.method)) for a in dom_actions(await scan_dom(page))]

    listed = on_page(TRANSPARENT_SELECT, tmp_path, check)
    assert ("'City/Suburb' dropdown (empty, options: 'LATHAM')", "selectOptionFromDropdown") in listed


SR_ONLY = "position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0,0,0,0)"
SHOPPING_METHOD = f"""<!doctype html><html><body><main><h2>Shopping method</h2>
<label style="display:block;width:300px;height:120px"><input type="radio" name="m" value="pickup" style="{SR_ONLY}">
  <span>Click &amp; Collect</span><span>All items eligible</span></label>
<label style="display:block;width:300px;height:120px"><input type="radio" name="m" value="delivery" style="{SR_ONLY}">
  <span>Delivery</span><span>All items eligible</span></label>
<p>Please select a shopping method</p><button>Continue to checkout</button></main></body></html>"""


@needs_chrome
def test_a_card_whose_radio_is_hidden_for_screen_readers_is_listed_by_its_label(tmp_path: Path) -> None:
    """Bunnings' shopping method: the radios are 1x1 'sr-only' inputs inside visible label cards. They are listed by
    the card's words and point at the label, which is what gets clicked."""

    async def check(page: Any) -> tuple[list[dict[str, Any]], list[str]]:
        dom = await scan_dom(page)
        return dom["controls"], [a.description for a in dom_actions(dom)]

    controls, descriptions = on_page(SHOPPING_METHOD, tmp_path, check)
    cards = [c for c in controls if c["type"] == "radio"]
    assert [c["text"][:15] for c in cards] == ["Click & Collect", "DeliveryAll ite"]
    assert all(c["xpath"].endswith(f"label[{i}]") for i, c in enumerate(cards, 1))
    assert any("Delivery" in d and "not selected" in d for d in descriptions)


SLIDE_OUT = (
    "<!doctype html><html><body><main>"
    + "".join(f'<div class="tile"><button>Add to Cart</button> Item {i} ${i}.00</div>' for i in range(260))
    + """</main><div style="position:fixed;top:0;right:0;width:400px;height:100%;background:#fff">
<h1>Set your shopping method to continue</h1><button><span>Close Drawer</span></button>
<p>Order delivery to Latham, 2615</p><button>Continue</button></div></body></html>"""
)


@needs_chrome
def test_a_slide_out_after_hundreds_of_buttons_keeps_its_own_buttons(tmp_path: Path) -> None:
    """Officeworks: the shopping-method drawer is the last thing in the page, after hundreds of carousel buttons; the
    scan's 200-control cap cut its 'Continue'. What is on screen is kept first."""

    async def check(page: Any) -> list[str]:
        return [str(c.get("text")) for c in (await scan_dom(page))["controls"]]

    texts = on_page(SLIDE_OUT, tmp_path, check)
    assert "Continue" in texts and "Close Drawer" in texts
    assert len(texts) <= 200


def test_in_page_tabs_in_a_priced_box_are_both_kept() -> None:
    """Supercheap Auto: 'Click & Collect Free' and 'Delivery' are href='#' tabs in a box that shows the price; one
    link per card dropped 'Delivery'. A product card's links to the same page are still collapsed to its title."""
    box = {"card": "Confirm your delivery or collection method: $38.99", "card_id": "/box"}
    tabs = [_control(tag="a", text="Click & Collect Free", href="#", xpath="/cnc", **box),
            _control(tag="a", text="Delivery", href="#", xpath="/home", **box)]  # fmt: skip
    card = {"card": "Ribbed Socks $9.95", "card_id": "/card"}
    product = [_control(tag="a", text="Ribbed Socks", href="/p/socks", xpath="/title", **card),
               _control(tag="a", text="$9.95", href="/p/socks", xpath="/price", **card)]  # fmt: skip
    descriptions = [a.description for a in dom_actions({"controls": tabs + product})]
    assert any(d.startswith("'Delivery' link") for d in descriptions)
    assert any(d.startswith("'Click & Collect Free' link") for d in descriptions)
    assert sum("Ribbed Socks" in d or "$9.95" in d for d in descriptions) == 1


BAG_DRAWER_IN_FOOTER = (
    "<!doctype html><html><body><main>"
    + "".join(f'<button style="display:inline-block;width:20px;height:20px">S{i}</button>' for i in range(150))
    + "</main><footer>"
    + "".join(f'<a href="/f{i}">Footer link {i}</a> ' for i in range(100))
    + """<div role="dialog" aria-modal="true" style="position:fixed;top:0;right:0;width:400px;height:100%;background:#fff">
<h2>MY BAG</h2><a href="/cart">VIEW BAG</a><a href="/checkout">CHECKOUT</a></div></footer></body></html>"""
)


@needs_chrome
def test_an_open_dialog_inside_the_footer_after_a_full_screen_keeps_its_buttons(tmp_path: Path) -> None:
    """Showpo: the bag drawer is a dialog inside a <footer> of 400 links, last in the page; the chrome cap and the
    120 on-screen places taken by the product page left out its 'VIEW BAG' and 'CHECKOUT'."""

    async def check(page: Any) -> list[str]:
        return [a.description for a in dom_actions(await scan_dom(page))][:4]

    top = on_page(BAG_DRAWER_IN_FOOTER, tmp_path, check)
    assert any(d.startswith("'CHECKOUT' link") and "in the footer" not in d for d in top)
    assert any(d.startswith("'VIEW BAG' link") for d in top)


PINNED_COPY = """<!doctype html><html><body><main><h1>Massager</h1><p>$19</p>
<div><button id="own">ADD TO CART</button></div><div style="height: 2000px"></div>
<div style="position: fixed; top: 0; left: 0; right: 0; background: #fff; opacity: 0.4"><span>Massager $19</span>
<button id="pinned">ADD TO CART</button><button>Compare</button></div></main></body></html>"""


@needs_chrome
def test_a_pinned_bars_copy_of_a_page_button_is_left_out(tmp_path: Path) -> None:
    """A sticky 'Add to cart' bar fades out as the page scrolls: its copy was refused as greyed out."""
    dom = on_page(PINNED_COPY, tmp_path, scan_dom)
    pinned = [c for c in dom["controls"] if c.get("pinned")]
    assert {c["text"] for c in pinned} == {"ADD TO CART", "Compare"}
    names = [a.description for a in dom_actions(dom)]
    assert sum("ADD TO CART" in n for n in names) == 1
    assert any("Compare" in n for n in names)  # a pinned button with no copy on the page stays


def test_a_pinned_button_is_kept_when_the_pages_own_is_unavailable() -> None:
    dom = {"controls": [_control(text="Add to cart", xpath="/a", unavailable="sold out"),
                        _control(text="Add to cart", xpath="/b", pinned=True)]}  # fmt: skip
    assert "xpath=/b" in [a.selector for a in dom_actions(dom)]


POINTER_TABS = """<!doctype html><html><body><main><h1>My cart</h1><p>Shampoo 400mL $12.00</p>
<p>Select delivery method or Click &amp; Collect below:</p>
<div class="tab-layout"><div class="col-4 tab cc" style="cursor: pointer"><div>Click &amp; Collect</div></div>
<div class="col-4 tab sd" style="cursor: pointer"><div>Standard Delivery</div></div>
<div class="col-4 tab fd">Fast Delivery</div></div>
<p>Please enter your postcode to check stock availability</p><button disabled>Checkout</button></main></body></html>"""


@needs_chrome
def test_a_plain_div_tab_with_a_pointer_cursor_is_listed(tmp_path: Path) -> None:
    """Delivery tabs drawn as <div class="tab"> with only a pointer cursor: the cart's way on was not in the list."""
    dom = on_page(POINTER_TABS, tmp_path, scan_dom)
    texts = [c["text"] for c in dom["controls"]]
    assert "Standard Delivery" in texts and "Click & Collect" in texts
    assert "Fast Delivery" not in texts  # no pointer cursor: not shown as clickable
    assert any("Standard Delivery" in a.description for a in dom_actions(dom))


SIZE_ITEMS = """<!doctype html><html><body><main><h1>Boys Satin Boxer Shorts</h1><p>$2.98</p><p>Size</p>
<ul><li class="pointer size-item" style="cursor: pointer"><span class="text-value">4</span></li>
<li class="pointer size-item" style="cursor: pointer"><span class="text-value">6</span></li></ul>
<button>Add to bag</button></main></body></html>"""


@needs_chrome
def test_size_items_with_only_a_pointer_cursor_are_listed(tmp_path: Path) -> None:
    """'Please select a size' with sizes drawn as <li class="size-item">: the model hopped products for 15 steps."""
    dom = on_page(SIZE_ITEMS, tmp_path, scan_dom)
    assert {"4", "6"} <= {c["text"] for c in dom["controls"]}


ADD_TILE = """<!doctype html><html><body><main><h2>2. Delivery options</h2><a href="#">Ship to address</a>
<div class="selectable-box-content border"><div data-test="add-new-address" class="box-container add-new-address"
style="cursor: pointer; width: 270px; height: 210px"><div class="text header">+ ADD NEW ADDRESS</div></div></div>
<button disabled>Save and continue</button></main></body></html>"""


@needs_chrome
def test_an_add_new_address_tile_is_listed(tmp_path: Path) -> None:
    """A checkout's delivery step showed no address form until its '+ ADD NEW ADDRESS' tile (a div) was clicked."""
    dom = on_page(ADD_TILE, tmp_path, scan_dom)
    assert "+ ADD NEW ADDRESS" in [c["text"] for c in dom["controls"]]


HIDDEN_RADIOS = """<!doctype html><html><body><main><h1>Delivery method</h1><fieldset>
<label><input type="radio" name="ship" style="opacity: 0; position: absolute"><span>Standard Shipping</span>
<s>$9.99</s> <span class="badge">Free</span></label>
<label><input type="radio" name="ship" style="opacity: 0; position: absolute"><span>Express Shipping</span>
<span>$14.99</span></label></fieldset></main></body></html>"""


@needs_chrome
def test_a_radio_hidden_under_its_styled_label_is_not_greyed_out(tmp_path: Path) -> None:
    """Shipping radios drawn by their labels (the native input at opacity 0) were both called greyed out, so the
    model was told no delivery was available and to remove the item."""
    dom = on_page(HIDDEN_RADIOS, tmp_path, scan_dom)
    radios = [c for c in dom["controls"] if "Shipping" in str(c.get("option"))]
    assert len(radios) == 2
    assert all(not c.get("unavailable") for c in radios)


SET_LOCATION = """<!doctype html><html><body><main><h1>My cart</h1><p>Shampoo 400mL $12.00</p>
<p>Your set location *</p><p>to <span>Set your location</span></p>
<span class="chg-loc" style="cursor: pointer">Change location</span>
<span style="cursor: pointer">Free shipping over $50</span><span>Change of mind returns</span>
<p>Please enter your postcode to check stock availability</p><button disabled>Checkout</button></main></body></html>"""


@needs_chrome
def test_a_plain_text_action_with_a_pointer_cursor_is_listed(tmp_path: Path) -> None:
    """'Change location' was a <span> with only a pointer cursor; the cart's checkout waited for it."""
    dom = on_page(SET_LOCATION, tmp_path, scan_dom)
    texts = [c.get("text") for c in dom["controls"]]
    assert "Change location" in texts
    assert "Set your location" not in texts  # no pointer cursor
    assert "Free shipping over $50" not in texts and "Change of mind returns" not in texts
    assert any("Change location" in a.description for a in dom_actions(dom))


CART_ICON = """<!doctype html><html><body><header><nav><a href="/">Home</a>
<span class="mini-cart-icon" aria-label="1 items currently in your cart" style="display: inline-block; width: 24px;
height: 17px; cursor: pointer"></span></nav></header><main><h1>Boys Boxer Shorts</h1><p>$8.00</p>
<button>Add to bag</button></main></body></html>"""


@needs_chrome
def test_a_text_less_cart_icon_is_listed(tmp_path: Path) -> None:
    """The header bag was a <span aria-label> with a pointer cursor: an added item had no way to the bag."""
    dom = on_page(CART_ICON, tmp_path, scan_dom)
    assert any("currently in your cart" in str(c.get("label") or c.get("text")) for c in dom["controls"])


@pytest.mark.parametrize(
    ("name", "first"),
    [("1 items currently in your cart", True), ("Bag (2)", True), ("0 items currently in your cart", False),
     ("Cart", False)],
)  # fmt: skip
def test_a_header_cart_holding_items_ranks_with_the_forward_buttons(name: str, first: bool) -> None:
    filler = [_control(tag="a", text=f"Product {i} $9.95", xpath=f"/p{i}") for i in range(60)]
    dom = {"controls": [*filler, _control(tag="span", label=name, region="nav", xpath="/cart")]}
    selectors = [a.selector for a in dom_actions(dom)]
    assert ("xpath=/cart" in selectors) is first


def test_the_header_cart_ranks_forward_once_the_page_says_added() -> None:
    """The bag icon's label still read '0 items currently in your cart' (its badge showed 3) after '✓ 1 Added to bag'."""
    filler = [_control(tag="a", text=f"Product {i} $9.95", xpath=f"/p{i}") for i in range(60)]
    cart = _control(tag="span", label="0 items currently in your cart", region="nav", xpath="/cart")
    before = {"controls": [*filler, cart, _control(text="Add to bag", xpath="/add")]}
    after = {"controls": [*filler, cart, _control(text="✓ 1 Added to bag", xpath="/add")]}
    assert "xpath=/cart" not in [a.selector for a in dom_actions(before)]
    assert "xpath=/cart" in [a.selector for a in dom_actions(after)][:5]
