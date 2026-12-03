"""Fix 5: after %address% is typed, its suggestion is picked, and 'Yes, use this address' is clicked, with no
decision call; each at most twice per page."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from browser_page import needs_chrome, on_page

from checkout_navigator.config import NavigatorConfig
from checkout_navigator.engine import navigator
from checkout_navigator.engine.archetype import EntryClassification
from checkout_navigator.engine.cdp_guard import CONFIRM_ADDRESS, address_controls
from checkout_navigator.engine.classifier import NextAction
from checkout_navigator.engine.navigator import AddressFollowUp, street_word


@pytest.mark.parametrize(
    ("address", "word"),
    [
        ("1 Jeffcott Place, Latham ACT 2615", "Jeffcott"),
        ("Unit 3/12 Smith St, Sydney NSW 2000", "Smith"),
        ("Level 2, 10 Queen St, Melbourne", "Queen"),  # the first part names no street
        ("12A O'Connell Street, Sydney", "O'Connell"),
        ("", ""),
    ],
)
def test_street_word(address: str, word: str) -> None:
    assert street_word(address) == word


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("Yes, use this address", True),
        ("Use this address", True),
        ("yes use this address", True),
        ("Use suggested address", True),
        ("Use the suggested address", True),
        ("Confirm address", True),
        ("No, use my entered address", False),
        ("Use a different address", False),
        ("Continue to shipping", False),
    ],
)
def test_confirm_address(text: str, matches: bool) -> None:
    assert bool(CONFIRM_ADDRESS.search(text)) is matches


def test_each_follow_up_at_most_twice_per_page() -> None:
    follow = AddressFollowUp()
    assert [follow.allow("confirm", "https://shop/checkout") for _ in range(3)] == [True, True, False]
    assert follow.allow("suggestion", "https://shop/checkout")  # counted separately
    assert follow.allow("confirm", "https://shop/checkout/shipping")  # a new page starts again


class Page:
    async def url(self) -> str:
        return "https://shop.example/checkout"


def _address_step(
    found: dict[str, Any], follow: AddressFollowUp, monkeypatch: pytest.MonkeyPatch
) -> tuple[bool, list[Any], list[str]]:
    acted: list[Any] = []

    async def fake_controls(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        return {
            "suggestions": found["suggestions"] if street else [],
            "confirm": found.get("confirm"),
            "manual": found.get("manual"),
            "route": "aria",
            "field": None,
        }

    async def fake_scan(_page: Any) -> dict[str, Any]:
        return {}

    async def fake_act(_sh: Any, _page: Any, step: int, decision: NextAction, *_rest: Any) -> None:
        acted.append(decision)
        history.append(f"step {step}: {decision.instruction} -> ok")

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    monkeypatch.setattr(navigator, "scan_dom", fake_scan)
    monkeypatch.setattr(navigator, "_act", fake_act)
    monkeypatch.setattr(navigator, "CONFIRM_APPEARS_S", 0.0)
    history: list[str] = []
    did, result = asyncio.run(
        navigator._address_step(None, Page(), 9, NavigatorConfig().context(), EntryClassification(None), follow,
                                history)
    )  # fmt: skip
    assert result is None
    return did, acted, history


SUGGESTION = {"text": "1 Jeffcott Pl, Latham ACT, Australia", "xpath": "/html[1]/body[1]/ul[1]/li[1]"}
CONFIRM = {"text": "Yes, use this address", "xpath": "/html[1]/body[1]/button[1]"}


def test_the_pending_suggestion_is_clicked(monkeypatch: pytest.MonkeyPatch) -> None:
    follow = AddressFollowUp(street="Jeffcott")
    did, acted, history = _address_step({"suggestions": [SUGGESTION], "confirm": None}, follow, monkeypatch)
    assert did
    assert acted[0].target.selector == "xpath=/html[1]/body[1]/ul[1]/li[1]"
    assert history == ["step 9: Click the address suggestion '1 Jeffcott Pl, Latham ACT, Australia' -> ok"]
    assert follow.street == ""  # once


def test_after_a_suggestion_the_confirmation_is_waited_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bunnings shows 'Confirm Address' a moment after the pick: wait for it, so the next step clicks it (not the
    model, which clicked 'Continue to checkout' and lost the address)."""
    polls: list[str] = []

    async def late_confirm(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        polls.append(street)
        return {"confirm": CONFIRM if len(polls) >= 3 else None}

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(navigator, "address_controls", late_confirm)
    monkeypatch.setattr(navigator.asyncio, "sleep", instant)
    asyncio.run(navigator._await_confirmation(Page(), AddressFollowUp()))
    assert len(polls) == 3  # stopped once it showed


def test_the_confirmation_is_clicked_twice_at_most(monkeypatch: pytest.MonkeyPatch) -> None:
    follow = AddressFollowUp()
    found = {"suggestions": [SUGGESTION], "confirm": CONFIRM}
    results = [_address_step(found, follow, monkeypatch) for _ in range(3)]
    assert [did for did, _, _ in results] == [True, True, False]
    assert results[0][2] == ["step 9: Click the address confirmation 'Yes, use this address' -> ok"]


def test_nothing_to_do(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _address_step({"suggestions": [SUGGESTION]}, AddressFollowUp(), monkeypatch) == (False, [], [])


def test_typing_the_address_lines_up_its_suggestion(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_controls(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        return {
            "suggestions": [SUGGESTION] if street == "Jeffcott" else [],
            "confirm": None,
            "manual": None,
            "route": "aria",
            "field": None,
        }

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    follow, decision = AddressFollowUp(), NextAction(instruction="Type %address% into the 'Address' field")
    history = ["step 4: Type %address% into the 'Address' field -> ok"]
    asyncio.run(navigator._after_typing_address(Page(), 4, decision, NavigatorConfig().context(), follow, history))
    assert follow.street == "Jeffcott"
    assert len(history) == 1


def test_no_suggestion_is_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_controls(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        return {"suggestions": [], "confirm": None, "manual": None, "route": "", "field": None}

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    monkeypatch.setattr(navigator, "SUGGESTION_WAIT_S", 0.0)
    follow, decision = AddressFollowUp(), NextAction(instruction="Type %address% into the 'Address' field")
    history = ["step 4: Type %address% into the 'Address' field -> ok"]
    context = NavigatorConfig().context()
    asyncio.run(navigator._after_typing_address(Page(), 4, decision, context, follow, history))
    assert follow.street == ""
    assert history[-1] == f"step 4: {navigator.NO_SUGGESTION}"
    assert context["address_pending"] is False  # no suggestion will come: the form state must not ask for one


def test_other_steps_are_left_alone() -> None:
    history = ["step 4: Type %email% into the 'Email' field -> ok"]
    decision = NextAction(instruction="Type %email% into the 'Email' field")
    asyncio.run(navigator._after_typing_address(Page(), 4, decision, NavigatorConfig().context(), AddressFollowUp(),
                                                history))  # fmt: skip
    assert len(history) == 1


PAGE = """<!doctype html><html><body>
  <input id="addr" role="combobox" value="1 Jeffcott Place">
  <ul role="listbox"><li><span>1 Jeffcott Pl, Latham ACT, Australia</span></li><li>1 Jeffcott St, Wantirna</li>
    <li>12 Smith St, Sydney</li></ul>
  <div class="pac-container" style="display:none"><div class="pac-item">1 Jeffcott hidden</div></div>
  <p>Is this address correct?</p><button id="yes">Yes, use this address</button><button>No, use my entered address</button>
</body></html>"""


@needs_chrome
def test_address_controls_in_a_real_page(tmp_path: Path) -> None:
    async def check(page: Any) -> Any:
        found = await address_controls(page, "jeffcott")
        texts = []
        for item in [*found["suggestions"], found["confirm"]]:
            texts.append(
                await page.evaluate(f"""document.evaluate({item["xpath"]!r}, document, null,
                XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue.innerText""")
            )
        return found, texts

    found, texts = on_page(PAGE, tmp_path, check)
    assert [s["text"] for s in found["suggestions"]] == [
        "1 Jeffcott Pl, Latham ACT, Australia",
        "1 Jeffcott St, Wantirna",
    ]
    assert found["confirm"]["text"] == "Yes, use this address"
    assert texts == ["1 Jeffcott Pl, Latham ACT, Australia", "1 Jeffcott St, Wantirna", "Yes, use this address"]


def _locality(instruction: str, rows: list[str], monkeypatch: pytest.MonkeyPatch) -> AddressFollowUp:
    async def fake_controls(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        hits = [{"text": r, "xpath": f"/li[{i}]"} for i, r in enumerate(rows, 1) if street.lower() in r.lower()]
        return {"suggestions": hits, "route": "selector"}

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    monkeypatch.setattr(navigator, "LOCALITY_WAIT_S", 0.0)
    follow = AddressFollowUp()
    context = {**NavigatorConfig().context(), "acted_selector": "xpath=/html[1]/body[1]/input[1]"}
    decision = NextAction(instruction=instruction, reason="")
    history = [f"step 4: {instruction} -> ok"]
    asyncio.run(navigator._after_typing_locality(Page(), 4, decision, context, follow, history))
    return follow


def test_a_suburb_lookup_lines_up_the_testers_suburb(monkeypatch: pytest.MonkeyPatch) -> None:
    """Big W: %postcode% typed into 'Suburb search' lists every suburb of 2615; the tester's is picked next step."""
    rows = ["CHARNWOOD ACT 2615", "HOLT ACT 2615", "LATHAM ACT 2615"]
    follow = _locality("Type %postcode% into the 'Suburb search' field", rows, monkeypatch)
    assert follow.street == "Latham" and follow.field_selector.endswith("input[1]")


def test_a_list_without_the_suburb_falls_back_to_the_postcode(monkeypatch: pytest.MonkeyPatch) -> None:
    follow = _locality("Type %suburb% into the 'Suburb' field", ["2615 - Canberra region"], monkeypatch)
    assert follow.street == "2615"


def test_other_typing_and_plain_fields_line_up_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _locality("Type %email% into the 'Email' field", ["LATHAM ACT 2615"], monkeypatch).street == ""
    assert _locality("Type %postcode% into the 'Postcode' field", [], monkeypatch).street == ""


SUBURB_LOOKUP = """<!doctype html><html><body><div style="width:500px">
<input aria-label="Postcode or suburb" id="pc"><div id="drop" style="height:300px;overflow:auto"></div></div>
<script>document.getElementById('pc').addEventListener('input', () => {
  const names = ['CHARNWOOD', 'DUNLOP', 'FLOREY', 'FLYNN', 'FRASER', 'HIGGINS', 'HOLT', 'KIPPAX', 'LATHAM'];
  document.getElementById('drop').innerHTML = names.map((n, i) =>
    `<div class="location-dropdown-items" style="height:${i === 8 ? 40 : 80}px"><span>2615 ${n} ACT</span></div>`).join('');
});</script></body></html>"""


@needs_chrome
def test_plain_div_suburb_rows_are_found_and_a_list_is_not_a_row(tmp_path: Path) -> None:
    """Fantastic Furniture: the suburb rows are plain divs found only by where they appeared, which needs the page
    marked before typing; LATHAM is scrolled out of reach, so only the list around it showed the word, and that list
    was offered as a 'row'."""
    from checkout_navigator.engine.cdp_guard import mark_visible  # noqa: PLC0415

    async def check(page: Any) -> tuple[list[str], list[str]]:
        await mark_visible(page)
        await page.locator("xpath=//input[@id='pc']").click()
        await page.locator("xpath=//input[@id='pc']").type("2615")
        await asyncio.sleep(0.3)
        latham = await address_controls(page, "Latham", field_xpath="/html[1]/body[1]/div[1]/input[1]")
        postcode = await address_controls(page, "2615", field_xpath="/html[1]/body[1]/div[1]/input[1]")
        return [s["text"] for s in latham["suggestions"]], [s["text"] for s in postcode["suggestions"]]

    latham, postcode = on_page(SUBURB_LOOKUP, tmp_path, check)
    assert all(text.count("2615") == 1 for text in latham)  # never the whole list
    assert postcode[:2] == ["2615 CHARNWOOD ACT", "2615 DUNLOP ACT"]


def test_a_lookup_that_needs_key_presses_gets_the_street_typed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 'Start typing your address' lookup showed nothing for the pasted address (15 steps of 'Please enter a valid
    address'): the street is typed again key by key, and the suggestions that then appear are lined up."""
    typed: list[str] = []

    async def fake_controls(_page: Any, street: str = "", **_kwargs: Any) -> dict[str, Any]:
        return {"suggestions": [SUGGESTION] if typed else [], "confirm": None, "manual": None, "route": "aria",
                "field": None}  # fmt: skip

    async def retype(_page: Any, _selector: str, text: str) -> tuple[bool, dict[str, Any] | None]:
        typed.append(text)
        return True, {"value": text}

    monkeypatch.setattr(navigator, "address_controls", fake_controls)
    monkeypatch.setattr(navigator, "_retype", retype)
    monkeypatch.setattr(navigator, "SUGGESTION_WAIT_S", 0.0)
    follow, decision = AddressFollowUp(), NextAction(instruction="Type %address% into the 'Address' field")
    history = ["step 4: Type %address% into the 'Address' field -> ok"]
    context = NavigatorConfig().context()
    context["typed_field"] = "xpath=//input[@id='addr']"
    asyncio.run(navigator._after_typing_address(Page(), 4, decision, context, follow, history))
    assert typed and "," not in typed[0]
    assert follow.street == "Jeffcott" and history[-1] == f"step 4: {navigator.KEYED_LOOKUP}"
    assert context["address_pending"] is True
