"""An address finder whose input is inside a closed shadow root is listed as a lookup field and typed into by
clicking it and using the keyboard (cdp_guard: scan_dom, _type_into_closed_field)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from browser_page import needs_chrome, on_page
from stagehand._generated.models import Action

from checkout_navigator.engine.cdp_guard import _type_into_closed_field, scan_dom
from checkout_navigator.engine.dom_elements import dom_actions

CART = """<!doctype html><html><body><main><h1>My cart</h1><div class="tabs"><div>Standard Delivery</div></div>
<span class="loc">Your set location</span><span>*</span>
<x-address-form style="display: block"><x-place-autocomplete style="display: block; width: 400px; height: 44px">
</x-place-autocomplete></x-address-form>
<p>Please enter your postcode to check stock availability</p><button disabled>Checkout</button></main>
<script>
customElements.define('x-place-autocomplete', class extends HTMLElement {
  constructor() { super(); const root = this.attachShadow({ mode: 'closed' });
    root.innerHTML = '<input placeholder="Enter your postcode" style="width: 380px; height: 36px">';
    window.typed = () => root.querySelector('input').value; }
});
</script></body></html>"""


@needs_chrome
def test_a_closed_address_finder_is_listed_and_typed_into(tmp_path: Path) -> None:
    async def check(page: Any) -> tuple[dict[str, Any], str, str]:
        dom = await scan_dom(page)
        fields = [c for c in dom["controls"] if c.get("closed_field")]
        assert len(fields) == 1  # the innermost component, not the site's wrapper around it
        field = fields[0]
        action = Action(selector=f"xpath={field['xpath']}", description="", method="fill", arguments=["%postcode%"])
        outcome = await _type_into_closed_field(page, action, {"postcode": "2615"})
        assert outcome is not None and outcome.success
        return field, str(await page.evaluate("window.typed()")), str([a.description for a in dom_actions(dom)])

    field, typed, actions = on_page(CART, tmp_path, check)
    assert field["lookup"] and "Your set location" in field["label"]
    assert typed == "2615"
    assert "Your set location" in actions


@needs_chrome
def test_an_ordinary_field_is_left_to_fill(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        action = Action(selector="xpath=//input", description="", method="fill", arguments=["2615"])
        return await _type_into_closed_field(page, action, {})

    assert on_page("<!doctype html><html><body><input></body></html>", tmp_path, check) is None


@needs_chrome
def test_typing_again_replaces_the_text(tmp_path: Path) -> None:
    """The scan cannot read the component's value, so the field always reads empty and the model types again: the
    second time must replace the text, not add to it ('26152615' matched no suggestion)."""

    async def check(page: Any) -> str:
        field = next(c for c in (await scan_dom(page))["controls"] if c.get("closed_field"))
        action = Action(selector=f"xpath={field['xpath']}", description="", method="fill", arguments=["%postcode%"])
        for _ in range(2):
            await _type_into_closed_field(page, action, {"postcode": "2615"})
        return str(await page.evaluate("window.typed()"))

    assert on_page(CART, tmp_path, check) == "2615"
