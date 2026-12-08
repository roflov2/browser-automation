"""Typed fields the page empties again (18c): a checkout re-drew its guest form after the address lookup, and the
names typed before it were empty. The form state names them so the model types them again."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from browser_page import needs_chrome, on_page

from checkout_navigator.engine.archetype import SiteArchetype
from checkout_navigator.engine.cdp_guard import Observation, scan_dom
from checkout_navigator.engine.classifier import TypedFields, _form_state_text

GUEST = """<!doctype html><html><body><main><h1>Guest information</h1><form id="guest"></form>
<button id="find" type="button">Find address</button><button type="button" disabled>CONFIRM</button></main>
<script>
const draw = () => { document.getElementById('guest').innerHTML =
  '<label for="given">Given name</label><input id="given" required>' +
  '<label for="family">Family name</label><input id="family" required>' +
  '<label for="q">Search products</label><input id="q" type="search">'; };
draw();
document.getElementById('find').addEventListener('click', draw);
</script></body></html>"""
GIVEN = "/html[1]/body[1]/main[1]/form[1]/input[1]"
FAMILY = "/html[1]/body[1]/main[1]/form[1]/input[2]"
SEARCH = "/html[1]/body[1]/main[1]/form[1]/input[3]"
URL = "https://shop.example/checkout/guest"


def _typed(xpath: str) -> SimpleNamespace:
    return SimpleNamespace(instruction="Type it", target=SimpleNamespace(method="fill", selector=f"xpath={xpath}"))


async def _run(page: Any, redraw: bool) -> tuple[TypedFields, Observation]:
    fields = TypedFields()
    fields.see(Observation(dom=await scan_dom(page), url=URL))
    for xpath, text in ((GIVEN, "Alex"), (FAMILY, "Testbooking"), (SEARCH, "socks")):
        await page.locator(f"xpath={xpath}").fill(text)
        fields.record(_typed(xpath), Observation(dom=await scan_dom(page), url=URL))
    if redraw:
        await page.locator("xpath=/html[1]/body[1]/main[1]/button[1]").click()
    observed = Observation(dom=await scan_dom(page), url=URL)
    fields.see(observed)
    return fields, observed


@needs_chrome
def test_fields_emptied_by_a_redraw_are_named(tmp_path: Path) -> None:
    fields, observed = on_page(GUEST, tmp_path, lambda page: _run(page, True))
    assert fields.cleared == ["Given name", "Family name"]
    context = {"archetype": SiteArchetype.CATALOG_RETAIL, "typed_fields": fields}
    assert "Cleared by the page since you typed them: 'Given name', 'Family name'" in _form_state_text(observed, context)


@needs_chrome
def test_fields_that_kept_their_text_are_not(tmp_path: Path) -> None:
    fields, _observed = on_page(GUEST, tmp_path, lambda page: _run(page, False))
    assert fields.cleared == [] and fields.line() == ""


def test_a_new_page_forgets_the_old_fields() -> None:
    field = {"tag": "input", "label": "Given name", "value": "Alex", "xpath": GIVEN}
    fields = TypedFields()
    fields.see(Observation(dom={"controls": [field]}, url=URL))
    fields.record(_typed(GIVEN), Observation(dom={"controls": [field]}, url=URL))
    fields.see(Observation(dom={"controls": [{**field, "value": ""}]}, url="https://shop.example/checkout/payment"))
    assert fields.cleared == [] and not fields.typed
