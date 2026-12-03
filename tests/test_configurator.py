"""A configurator that says 'Please make a choice' names the option group still without a choice, top to bottom.

A laptop configurator showed processor, colour, memory and storage groups; the storage options all stayed
'not selected'. The model switched processors (which resets the groups below) and pressed 'Review and checkout' for
the rest of the run. Its options had no group name, only the product card they sit in.
"""

from __future__ import annotations

from checkout_navigator.engine.archetype import STRATEGIES, SiteArchetype
from checkout_navigator.engine.cdp_guard import is_site_sign_in
from checkout_navigator.engine.classifier import form_blockers


def _option(option: str, group: str = "", checked: bool = False, y: int = 0) -> dict:
    return {"tag": "button", "role": "radio", "choice": True, "option": option, "text": option, "group": group,
            "checked": checked, "y": y}  # fmt: skip


CONFIGURATOR = {
    "page_errors": ["Please make a choice"],
    "controls": [
        _option("6144-core GPU and 20-core CPU From AU$6,199.00", "Processor", True, 100),
        _option("5120-core GPU and 18-core CPU From AU$4,397.00", "Processor", False, 110),
        _option("Nightfall", "Colour", True, 300),
        _option("32 GB unified memory", "Memory", True, 400),
        _option("Nightfall, 1 TB SSD, Windows 11 Pro AU$6,199.00", "Storage", False, 500),
        _option("Nightfall, 2 TB SSD, Windows 11 Pro AU$6,599.00", "Storage", False, 510),
        {"tag": "button", "text": "Review and checkout", "y": 50},
    ],
}


def test_the_group_with_no_choice_is_named() -> None:
    blockers = "; ".join(form_blockers(CONFIGURATOR))
    assert "not chosen yet" in blockers
    assert "'Storage'" in blockers and "Nightfall, 1 TB SSD" in blockers
    assert "'Processor'" not in blockers.split("not chosen yet", 1)[1]


def test_groupless_options_are_grouped_by_their_card() -> None:
    dom = {"page_errors": ["Please select an option"],
           "controls": [{**_option("Nightfall, 1 TB SSD", y=500), "card": "Laptop Ultra"},
                        {**_option("Nightfall, 2 TB SSD", y=510), "card": "Laptop Ultra"},
                        {**_option("No thanks I don't have a device to trade in.", checked=True, y=700),
                         "card": "Trade-in"}]}  # fmt: skip
    blockers = "; ".join(form_blockers(dom))
    assert "Nightfall, 1 TB SSD" in blockers and "trade in" not in blockers.split("not chosen yet", 1)[1]


def test_without_the_prompt_there_is_no_line() -> None:
    assert not any("not chosen yet" in b for b in form_blockers({**CONFIGURATOR, "page_errors": []}))


def test_the_retail_strategy_prefers_a_direct_add_to_cart() -> None:
    text = STRATEGIES[SiteArchetype.CATALOG_RETAIL].lower()
    assert "configur" in text and "accessor" in text


def test_a_microsoft_account_page_after_a_click_is_the_sites_own_sign_in() -> None:
    start = "https://www.store.example/en-au/"
    assert is_site_sign_in("https://login.live.com/oauth20_authorize.srf?client_id=1", start)
    redirect = "https://login.microsoftonline.com/common/oauth2/authorize?redirect_uri=https%3A%2F%2Fwww.store.example%2Fsignin"
    assert is_site_sign_in(redirect, start)
    network = "https://login.microsoftonline.com/tenant/saml2?SAMLRequest=abc"
    assert not is_site_sign_in(network, start)
    assert not is_site_sign_in("https://www.store.example/cart", start)
