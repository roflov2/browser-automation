# browser-automation: checkout navigator

A site-agnostic [Stagehand](https://docs.stagehand.dev) (v4, Python) navigator. From any starting URL (a shop, a store page, an event, a travel or accommodation search) it walks the purchase or booking funnel and **stops at the payment wall**. It does not read prices, never fills in payment details and never submits an order.

Every website goes through the same loop, and the model decides every step: there are no helpers and no per-site code. Before the loop, a Step-0 vision call classifies the landing page into one of five entry archetypes, and that archetype's strategy steers every decision (see [Step 0](#step-0-landing-page-archetype)). The only per-site input is optional data in `checkout_navigator/site_hints.yaml`.

## Setup

Requires Python 3.11+ and Google Chrome or Chromium.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # or: pip install -e .
cp .env.example .env                     # then set GOOGLE_GENERATIVE_AI_API_KEY (or Azure / GovAI / Together AI, below)
```

## Usage

```bash
python main.py --url https://shop.example.com.au
python main.py --url https://shop.example.com.au --max-steps 20 --headless
python -m checkout_navigator.run --url ...          # same thing; `checkout-navigator --url ...` once installed
python -m checkout_navigator.preflight              # Chrome, profile and one tiny model call, before spending a run
```

| Option | Default | Purpose |
| --- | --- | --- |
| `--url` | (required) | Where to start |
| `--max-steps` | 50 (`MAX_STEPS`) | Step budget |
| `--headless` | off (`HEADLESS`) | Run Chrome without a window |
| `--profile-dir` | `.chrome-profile/` (`CHROME_PROFILE_DIR`) | Persistent Chrome profile, so a sign-in is kept between runs |
| `--keep-site-data` | off (`CLEAR_SITE_DATA`) | Keep the start site's cookies and storage from earlier runs (by default they are cleared, so an old cart is gone) |
| `--address` | `1 Jeffcott Place, Latham ACT 2615` (`DEFAULT_ADDRESS`) | Delivery address to use |
| `-v` | off | Debug logging on the console too (the log file always has it) |
| `--log-dir` | `logs/` | Where each run's log folder is written |

It prints one JSON status dictionary and exits with 0 for `DONE` and 1 for anything else:

```json
{"status": "DONE", "steps": 7, "url": "https://.../checkout", "archetype": "CATALOG_RETAIL", "archetype_reasoning": "Product grid with prices and a Shop now hero", "history": ["step 0: Click the 'Accept cookies' button -> ok", "..."],
 "tokens": {"input": 84210, "cached_input": 0, "output": 3120, "reasoning": 0, "total": 87330}}
```

`tokens` adds up every model call in the run, as Stagehand counts them (Azure calls included). `code_version` is the commit the run's code came from (`-dirty` with uncommitted changes), so runs of different code can be told apart. A run that does not end `DONE` also has `failure_stage`: the furthest funnel stage it reached (`landing`, `browse`, `product`, `cart`, `form`, `address`, `payment_gate`), or `infra` when it ended outside the funnel (browser closed, network sign-in, waiting room, `ERROR`). `contract_violations` counts the model answers that broke the decision contract (`missing_instruction`, `reason_contradicts_instruction`, `schema_reask`). Every run is also appended to `logs/ledger.jsonl`; `python -m checkout_navigator.ledger render` writes it to [docs/retail-ledger.md](docs/retail-ledger.md). [docs/benchmark-sites.md](docs/benchmark-sites.md) lists the sites to compare runs on. It is followed by a one-line summary, e.g. `Finished: DONE after 7 steps in 94s | tokens 87,330 (84,210 in, 3,120 out)`.

Every run also gets its own folder, `logs/<site>/<date>_<time>/` (e.g. `logs/www.qantas.com/2026-11-30_14-05-09/`), holding:

- `run.log`: every log line at DEBUG level, with timestamps and the module that wrote it, plus Stagehand's own `[stagehand]` lines and the per-request HTTP lines that the console leaves out. A failed run's traceback is here.
- `result.json`: the final status dictionary.
- `screenshots/`: `step-00_landing.jpg` (what Step 0 classified), then one JPEG of the viewport per step, taken after the model decides and before it acts, named after the action (e.g. `step-03_click-the-continue-button.jpg`), plus `final.jpg` or one for how the run ended (`checkout-reached`, `safety-brake`, `no-change`). A run that does not end `DONE` also leaves `final.html`, the page's DOM when it stopped, to turn into a fixture test without visiting the site again.

| Status | Meaning |
| --- | --- |
| `DONE` | The payment page was detected, or the safety brake refused a final-purchase action (`"stopped_by": "safety_brake"`) |
| `BLOCKED` | A CAPTCHA or bot check, a virtual queue that never let it through, a sign-in with no guest path, or a Microsoft (Azure) network sign-in that a headless run cannot complete (a headed run waits for you to sign in; automatic SSO bounces are waited out) |
| `MAX_STEPS_EXCEEDED` | The step budget ran out |
| `TOKEN_BUDGET` | The run spent `MAX_RUN_TOKENS` model tokens; `failure_stage` is where it had got to |
| `ERROR` | The browser or the model failed outright (the message is in `error`). Broken model plumbing (the same decision error three steps in a row, or five model calls with no token usage) ends the run as `ERROR` with `"error": "model plumbing: ..."` instead of letting the fallback click on blind. A browser window that was closed, or a lost connection to it, ends as `ERROR` with `"reason": "browser closed"`, the last known URL in `last_url`, and `close_cause`: `browser process gone` (the window was closed or Chrome crashed), `tab closed` (Chrome still runs with no page open) or `connection dropped` (Chrome and its tab are still there) |

## How it works

```
goto ─► Step 0: screenshot ─► classify archetype (overlay? dismiss, classify again) ─► bind strategy
               │
               ▼
observe ─► Are we at checkout? ── yes ─► DONE
               │ no
               ▼
     same URL and same page controls as last step? ── yes ─► scroll down, loop
               │ no
               ▼
     determine_next_step (one model call) ─► one atomic action (click, type or select)
               │
               ▼
     cdp_act (behind the payment brake) ─► loop
```

On each step:

1. **Observe.** Stagehand's `observe()` lists the elements that matter (buttons, empty fields, pickers, popups), and one in-page script reads every visible control.
2. **Are we at checkout?** This check needs no model call. It counts as checkout when there is a payment-provider frame (Stripe, PayPal, Adyen, Braintree, Afterpay, Klarna and others) alongside a payment button. It also counts when at least two signals are present: card number, expiry, CVV or billing-postcode fields, or "Place order", "Pay now", "Complete purchase", "Pay with card" or "Submit payment" buttons. Frames are read from the parent page, so cross-origin payment frames count.
3. **Stuck?** If the URL and the page's controls (text, values, checked states, open dialogs) are both unchanged since the last step, the last action did nothing. The navigator scrolls down to reveal off-screen buttons and sticky footers, and loops. After two such scrolls on one page it stops scrolling and adds one history line, updated each step, that depends on the page: with a popup open, its own buttons (a cart panel's Checkout); with a form that has errors or empty fields, those fields; otherwise the first element not flagged NOT CLICKABLE.
4. **What next?** One structured model call (with Azure, made directly with the prompt alone; otherwise Stagehand's `extract()`) returns a single atomic instruction, such as "Click the 'Accept cookies' button", "Type 'Sydney' into the 'Destination' field" or "Type %email% into the 'Email' field", and, where it can, the observed element to act on, so the act needs no second model call. A typing step types into that element directly too: the placeholder or the quoted text goes in as the action's argument, and Stagehand fills in `%name%` values without a model call. The prompt carries the Step-0 strategy and the test data (address, search values, dates, shopper placeholders). Cookie banners, date pickers, option choices, guest checkout and forms are all handled by the model this way, one action per step. If a CAPTCHA, bot check or sign-in with no guest path blocks the way, the model reports it and the run ends `BLOCKED`.
5. **Do it** through `cdp_act`, then loop. A few steps are refused before they reach the page, with a message that tells the model what to do instead: a typing step that names no placeholder and no quoted text (observe() would make the text up); a suburb, state or postcode typed by hand on a page with an address lookup (unless the run chose its 'Enter address manually'); a click on a disabled button, with what blocks the form (field errors, an unfinished address lookup, empty fields); a click that changed nothing twice on one page, until another step changes the page; and closing a cart panel that has a clickable 'Checkout' / 'View cart' button. An element that is still moving (a drawer sliding in) is checked again after 0.4 s rather than flagged as off-screen or covered. An element under a popup or panel is flagged NOT CLICKABLE ("do not choose"), and one line above the element list says what covers it: for a cart panel (found even when it has no dialog role, e.g. a drawer inside a full-screen backdrop), its own 'Review cart' / 'Checkout' buttons to use; for any other popup, its close button. A click that names one of the panel's buttons goes to it even when observe() did not list it. An element that observe() found only as a hidden copy (a cart's mobile-only 'Checkout') is clicked through its one visible twin. If the decision call fails, the first element that is not flagged is clicked; with none, the step counts as stuck.

**Form feedback.** The DOM scan reads each field's validation error (`aria-invalid`, `aria-errormessage` / `aria-describedby` text, an alert or error-styled text in the field's group, `:user-invalid`), and the form state leads with them: `- Field errors (fix these before any submit button): 'Postcode' — "Enter a valid postal code for New South Wales"`. Messages that belong to no field are read too: alerts and error-styled boxes that hold no field, and any visible text that reads as a form prompt or failure whatever its styling ("Please select a shopping method" in plain red text under two cards that are not inputs, "Something went wrong, please retry."). They follow the field errors as `- Page messages (why a button may do nothing; ...)`, and the refusals for a disabled or repeated button and the stagnation hint quote them (`the page says: "..."`); they never block anything by themselves. Every typed field is read back: one that kept only part of the text (a controlled input that held "1" of the address) is typed again key by key, and the step's history says so. When the text has spaces or other separators and is still cut off (a mobile field that holds at most 10 characters kept "0491 570 1"), it is typed once more without them; when the field's `maxlength` fits only that form, it is typed so straight away. The history note says what happened, never the value. A phone number or email typed as literal text into its field is refused: the model types the placeholder, never a number of its own.

**Address lookups.** The lookup is found from the field just typed into, not by class names: first the field's `aria-controls` / `aria-owns` / `aria-activedescendant`, then the usual suggestion markup, then whatever appeared within 400 px under or over the field after typing. After `%address%` is typed, the navigator waits up to 4 s for a suggestion that shows the street name and clicks it as the next step. With none, an ARIA combobox that still has the focus gets ArrowDown + Enter; else an 'Enter address manually' / "Can't find your address?" link is clicked, and the parts are typed as `%street_address%`, `%suburb%` and `%postcode%` (the state is chosen). When the site then asks "Is this address correct?", it clicks 'Yes, use this address'; never once the address is entered by hand (whether the navigator or the model clicked 'Enter address manually'), where 'Confirm Address' is the manual form's own submit. A typing step whose element is not a text field (the search icon inside the address field's wrapper) types into the one field beside it. None of this needs a model call, and each happens at most twice per page. Until the lookup is finished, the form state says so.

**Cart panels.** An open popup is read by what it does: a panel with Checkout / View cart / Continue is used, a cart that says it is empty means the add to cart failed (the run goes back to the last product page), and anything else (newsletter, promo, cookies) is closed. A drawer's own fixed parts never count as covering its buttons.

**Home delivery on retail orders.** On a retail archetype (`CATALOG_RETAIL`, `LOCATION_DELIVERY`), a step that chooses click and collect, store pickup, a collection point, a parcel locker or a store is refused before it reaches the page: `home delivery only: 'Free Click & Collect' is click and collect / store pickup. Choose the home delivery option ('Delivery to 2615') instead ...`. Typing steps, steps that close or decline a collect offer, and clauses that only name what is not chosen ("'Delivery' instead of 'Click & Collect'") are let through. When the page offers both, the form state names them: `- Delivery method: choose 'Delivery to 2615' (home delivery) if it is not selected yet; never 'Click & Collect at Sydney City'` (or that collect is selected and must be switched). Links (a promo bar's 'Free Click & Collect') and step or promo buttons are not options. Ticketing and booking are left alone: their pickup can be the only way.

**Clicks that land beside the button.** A click that quotes a label ('Continue to checkout') but whose element is not that button (the text block beside it, holding the Terms & Conditions link) is moved to the nearest visible, enabled button with that name, before the payment brake checks it. With no such button, a click that would open a terms or privacy page is refused. If a click does leave the checkout for a terms, privacy, help, returns or store-finder page (by its path or its first headings), the run goes back to the last checkout page, at most twice per page, and the history says why.

**Links that don't open.** When a click on a product card leaves the page as it was, the card's link (the `<a>` it is in, or the one page its links go to) is opened directly, on the same site only.

**Unavailable options.** On retail pages a size, colour, variant or product that is greyed out, crossed out or sold out cannot be chosen. One in-page check (`JS_UNAVAILABLE` in `engine/cdp_guard.py`) flags such controls by:

- a `disabled` or `aria-disabled` attribute
- "sold out", "out of stock", "unavailable" or "notify me" in the text or labels, or availability data attributes
- class names such as `disabled`, `unavailable` or `sold-out`
- a greyed-out look (faded opacity or a not-allowed cursor)
- a struck-through label (a struck-through price is a sale's old price and does not count)
- a thin rotated line drawn across a swatch
- in a native dropdown (`<select>`), an option that is disabled (or in a disabled group), says sold out, or has an unavailable class

The form state reports these options per group (a group with no available option reads as out of stock), a dropdown's unavailable options get their own line, and observed elements pointing at one are marked `[UNAVAILABLE]`. The decision prompt tells the model never to pick them, and `cdp_act` refuses to click one or to select an unavailable dropdown option, telling the model to choose an available one.

### Step 0: landing-page archetype

What sits between the landing page and payment depends less on what a site sells than on its first gate, so there is no single plan for every site. Before the loop, `checkout_navigator/engine/archetype.py` makes one structured call on the viewport screenshot (with Azure, the screenshot alone; otherwise `extract()` with the screenshot attached) and picks one of five entry archetypes. An overlay the model reports is dismissed only if the DOM scan sees one too, and the page is classified again only if the dismiss changed it. Each archetype binds a profile (`ArchetypeProfile`): its strategy text, the `observe()` instruction for a page, the funnel stages it expects, a step budget per stage, and a fallback hint once a stage has taken longer. Only that archetype's strategy goes into the decision prompt:

| Archetype | What the landing page shows | Strategy in the decision prompt |
| --- | --- | --- |
| `CATALOG_RETAIL` | Product grid, "Shop now" hero, category nav, prices on cards | Browse first (after 6 browse steps without a product page, use the site search), open an in-stock product, select required variants (only available ones: never greyed out, crossed out or sold out), Buy now / Add to cart, guest checkout. If Add to cart does nothing, look for an unselected option instead of clicking again |
| `LOCATION_DELIVERY` | Address or postcode bar, Delivery / Pickup toggle, store finder | Set the delivery address first (Delivery, never click and collect or pickup), then add items, meet any minimum spend, pick the first time slot |
| `DATE_BOOKING` | Origin / destination, check-in / check-out, guest counters, "Search flights / stays / cars" | Main form first: fill each unfilled field in order (the date picker in several steps), submit, pick the base fare or room, skip upsells, enter passenger / guest details |
| `EVENT_TICKETING` | Event cards with venues and dates, "Get tickets", seat-map previews | Open an event, use "Best available" or a ticket tier with quantity 1 instead of the seat map, free delivery method, contact details |
| `SUBSCRIPTION_OR_GATED` | Plan or pricing tiers, "Start free trial", a full-screen login gate | Lowest plan or default box; take a guest / email-only path at the gate, otherwise report it blocked |

- **Overlays.** If the model reports a cookie wall, age gate or similar covering the page, one safety-checked act clears it and the page is classified once more.
- **A prior, not a rule.** The prompt says the live page wins: a postcode modal on a retail site is still handled first. The strategy never goes into `observe()` or into the act calls.
- **Pinning.** A domain entry in `site_hints.yaml` with `archetype: DATE_BOOKING` (any of the five) skips the call.
- **Failure.** If the call fails, the prompt gets a neutral "follow what the page shows" line. "Main form first" is only ever given to `DATE_BOOKING`.
- **Stage budgets.** The run's stage comes from the scan (a checkout form's fields, an address lookup, the cart path, a product page's buy button). Once a stage has used its budget, the decision prompt gets a `TAKING TOO LONG:` line with the profile's fallback, e.g. "Browsing has not opened a product page in 7 steps: use the site search now".
- **Telemetry.** The log line `Step 0: <url> | archetype <X> | <reasoning>` and the `archetype` / `archetype_reasoning` result keys let you audit misclassifications.
- **Cost.** One extra model call per run (two with an overlay). With Azure OpenAI the screenshot is sent at `detail: low` (about 85 image tokens). Stagehand has no such setting for other providers, which get the viewport at normal resolution.

## Safety

Everything that clicks or types goes through `cdp_act` in `checkout_navigator/engine/cdp_guard.py`:

1. Every act carries the constraint *"NEVER click Pay, Place Order, Complete Purchase, Confirm & Pay, or Submit Payment."*
2. Before anything is touched, three things are checked against final-purchase phrases: the instruction (ignoring negated clauses such as "do not click Place order"), the model's description of the element it chose, and that element's live text in the page.
3. On a match it does not act. It raises `CheckoutReachedInterrupt`, and the loop ends with `DONE`.
4. Typing into a card number, expiry, CVV or card-holder field is refused the same way.

A small never-click list (account creation, free trials, subscriptions, plus any per-site words in `site_hints.yaml`) is refused too. A label that declines something ("No thanks", "Continue without…") is still allowed.

**Still use accounts and a browser profile with no saved payment method.** The brake is keyword-based, and a wallet button such as Shop Pay, PayPal or Google Pay can pay in one click under an unexpected label.

## Configuration

Defaults live in `checkout_navigator/config.py`. Every one can be overridden in the environment or in `.env` (see `.env.example`).

| Setting | Default | Variables |
| --- | --- | --- |
| Step budget | 50 | `MAX_STEPS` |
| Token budget per run | 350,000, or 400,000 with `VISION_PER_STEP` on (0: no cap) | `MAX_RUN_TOKENS` |
| Screenshot check before DONE | on with Azure and GovAI; with Together only if `TOGETHER_VISION=1`. One full-detail screenshot call (~1.1k tokens) asks whether the payment step is open; it can veto a DONE the page signals gave (3 times a run at most) or confirm one they missed (`confirmed_by` in the result: `dom`, `dom+vision`, `vision`). `python -m checkout_navigator.vision_replay` replays it on saved runs | `VISION_DONE_CHECK` |
| Screenshot in each decision | off. `1`: every step (~1.1k tokens a step); `auto`: only with a dialog open, a page held in a frame, a click that changed nothing, a form, address or cart step, or a stuck model. `VISION_STEP_SCALE=0.71` sends it ~1024 px wide | `VISION_PER_STEP`, `VISION_STEP_SCALE` |
| Element list per step | `dom`: built from the page scan with no model call (`stagehand`: Stagehand's observe(), which sends the accessibility tree to the model) | `OBSERVE_MODE` |
| Delivery address | `1 Jeffcott Place, Latham ACT 2615`, typed as `%address%`; its parts (`%street_address%`, `%suburb%`, `%postcode%`, state `ACT`) are read from it for forms with no lookup | `DEFAULT_ADDRESS` |
| Search defaults | `CBR → SYD`, city `Sydney`, 1 guest | `SEARCH_ORIGIN`, `SEARCH_DESTINATION`, `SEARCH_CITY`, `SEARCH_GUESTS` |
| Placeholder shopper | Alex Testbooking, `tester900010@yahoo.com` (a real inbox, for one-time codes), `0491 570 156` (ACMA fictional range) | `PERSONA_<FIELD>` |
| Model | `google/gemini-3.8-flash` | `NAVIGATOR_MODEL`, `GOOGLE_GENERATIVE_AI_API_KEY` or `MODEL_API_KEY` |
| Azure OpenAI (replaces the model) | off | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_DEPLOYMENT`, `AZURE_OPENAI_API_VERSION`, `AZURE_OPENAI_MANAGED_IDENTITY` |
| GovAI brokerage (replaces the model; Azure wins if both are set) | off | `GOVAI_API_KEY`, `GOVAI_BASE_URL`, `GOVAI_MODEL` (default `gpt-5.2`), `GOVAI_ROUTE`, `GOVAI_REASONING_EFFORT`, `GOVAI_TIMEZONE`, `GOVAI_TPM_LIMIT`, `GOVAI_RPM_LIMIT` |
| Model provider, explicitly | first one configured: local (`LOCAL=true`), Azure, GovAI, Together, Stagehand | `LLM_PROVIDER` (`local`, `azure`, `govai`, `together`, `stagehand`) |
| Together AI (replaces the model; Azure and GovAI win if set) | off | `TOGETHER_API_KEY`, `TOGETHER_MODEL` (required with the key, e.g. `meta-models/Muse-Spark-Open-816B-A42B`) |
| Local model via llama-swap (replaces the model; wins over Azure and Together) | off | `LOCAL=true`, `LOCAL_LLM_URL` (default `http://127.0.0.1:9292/v1`), `LOCAL_MODEL` (default `moe-30b-fast`), `LOCAL_VISION` (default on), `LOCAL_TIMEOUT_MS` (default 300000), `LOCAL_API_KEY` |
| Hybrid two-tier routing (fast primary + strong escalation/vision) | off | `STRONG_LLM_PROVIDER` (`azure`, `govai`, `together`, `openai`, `local`), `STRONG_LLM_URL`, `STRONG_LLM_MODEL`, `STRONG_LLM_API_KEY`, `STRONG_LLM_VISION`, `HYBRID_ESCALATE`, `HYBRID_ESCALATION_IMAGE`, `HYBRID_STAGEHAND` |
| Azure rate limits (paced to stay under) | 150,000 tokens/min, 900 requests/min | `AZURE_OPENAI_TPM_LIMIT`, `AZURE_OPENAI_RPM_LIMIT` (0 = no pacing) |
| Browser | headed, `.chrome-profile/`, no proxy | `HEADLESS`, `CHROME_PATH`, `CHROME_PROFILE_DIR`, `CHROME_ARGS`, `BROWSER_PROXY_SERVER`, `BROWSER_PROXY_BYPASS` |
| Clear the start site's data before the run | on | `CLEAR_SITE_DATA` (`0` keeps it; CLI `--keep-site-data`) |

Typed shopper details reach the page as Stagehand `%name%` variables, so they are never sent to the model.

The Chrome profile persists between runs (it keeps the Microsoft network sign-in), so before the first navigation the run clears the **start site's** cookies, local and session storage, IndexedDB, Cache Storage and service workers. That way an earlier run's cart doesn't carry over. Storage is cleared for the start URL's origin, `https://www.<domain>` and `https://<domain>`. Cookies are cleared for the domain and all its subdomains. Storage that a site keeps on another host (a `checkout.` or `shop.` origin, a third-party cart service) is not cleared. The rest of the profile is untouched.

### Site hints

`checkout_navigator/site_hints.yaml` holds data, not code. Its `default` block sets the waits (page hydration, post-action settle, virtual-queue limit, Microsoft sign-in) and the default never-click words. To tune one site, add an entry keyed by its domain (it also covers that domain's subdomains) with any of `hydration_wait_s`, `settle_ms`, `queue_wait_s`, `sso_wait_s`, `sso_login_wait_s`, `never_click` or `archetype` (pins the Step-0 archetype and skips Step 0 entirely, which saves its call on sites you run often). None ship by default.

### Azure OpenAI

Stagehand 4.4 has no setting for an Azure endpoint. Instead, `checkout_navigator/engine/azure_llm.py` plugs in as Stagehand's LLM callback: each model request becomes a chat completion on your deployment, signed in with a Microsoft Entra ID token from `DefaultAzureCredential`. No API key is used.

```bash
pip install -r requirements-azure.txt
az login        # or set AZURE_CLIENT_ID, AZURE_TENANT_ID, AZURE_CLIENT_SECRET for a service principal
export AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com AZURE_OPENAI_DEPLOYMENT=gpt-4o
python main.py --url https://shop.example.com.au
```

How the adapter behaves:

- **Sign-in first.** The token is fetched before Chrome opens, so a sign-in problem stops the run straight away.
- **Schema repair.** Off-schema answers have forbidden keys dropped and missing nullable keys filled with null, and the model is asked once more if the answer still doesn't fit.
- **Rate limits.** Calls are paced over a rolling minute to stay under the deployment's limits (150,000 tokens and 900 requests a minute by default; set `AZURE_OPENAI_TPM_LIMIT` and `AZURE_OPENAI_RPM_LIMIT` to match your deployment). A call's tokens are estimated from the prompt size until the reply reports the real count. A screenshot counts at its fixed cost, not its base64 length. Each pause is logged, and the total pause is reported at the end.
- **Direct calls for decisions and Step 0.** The per-step decision and the Step-0 classification don't go through Stagehand's `extract()`, which would attach the page's whole accessibility snapshot (about 30k tokens on a heavy homepage). The decision prompt already lists the observed elements, form state, headings and history. Step 0 sends only the viewport screenshot (at `detail: "low"`, a fixed ~85 tokens). Other providers keep `extract()`.
- **Retries.** A throttle (429) waits at least what the endpoint asks (the longer of `retry-after` and `retry-after-ms`, at most 60 s, plus up to 1 s of jitter) and is retried for up to 90 s after the first one; the wait applies to every call, not only the throttled one. Server errors and dropped connections are retried up to three times. Each retry is logged, and a 429 that arrives below the configured `AZURE_OPENAI_TPM_LIMIT` is flagged once, with the token count it was throttled at (the quota may be shared or lower than configured: set `AZURE_OPENAI_TPM_LIMIT` just under that count so calls are paced before the endpoint refuses them).

Requirements:

- The signed-in identity needs the *Cognitive Services OpenAI User* role on the resource.
- The deployment must accept JSON-schema response formats: gpt-4o 2024-08-06 or later, with API version 2024-08-01-preview or later.

### GovAI AI brokerage

`checkout_navigator/engine/govai_llm.py` plugs the GovAI brokerage in through Stagehand's LLM callback. GovAI serves gpt-5.2 on its onshore reserved route through the OpenAI **Responses** API (`POST {GOVAI_BASE_URL}/azure-openai/onshore/reserved/v1/responses`, `Authorization: Bearer GOVAI_API_KEY`), so the module turns each chat request into a Responses request (user text and screenshots as `input_text` / `input_image`, the JSON schema as `text.format`) and the reply back into a chat completion. Everything else is the Azure adapter: schema repair, the re-ask, retries, token counting, and the direct decision, Step-0 and screenshot-check calls. It uses only the standard library.

```bash
pip install -r requirements-govai.txt   # optional: only adds jsonschema, for the schema check
export GOVAI_API_KEY=... GOVAI_BASE_URL=https://<govai-brokerage-host>
python -m checkout_navigator.preflight   # one tiny call: checks the key, the route and the access window
python main.py --url https://shop.example.com.au
```

- **Access window.** The onshore reserved route only answers our organisation from 7pm to 7am. Outside those hours it returns `403 OrgAccessRestricted`; that is logged with the window and not retried. A run started outside the window (on `GOVAI_TIMEZONE`'s clock, `Australia/Sydney` by default) logs a warning first.
- **Reasoning.** `GOVAI_REASONING_EFFORT` (`none`, `low`, `medium`, `high`) is sent as `reasoning.effort`. gpt-5.2 only accepts a temperature without reasoning, so Stagehand's temperature is sent only when it is unset or `none`.
- **Rate limits.** Not paced unless you set `GOVAI_TPM_LIMIT` / `GOVAI_RPM_LIMIT`; a 429 is retried as the endpoint asks.
- Stop sequences are not part of the Responses API and are left out.

### Together AI

`checkout_navigator/engine/together_llm.py` plugs Together AI in the same way, through Stagehand's LLM callback, using the `together` SDK. Together's chat completions take the same request shape as OpenAI's, so it reuses the Azure adapter: schema repair, the re-ask, retries, token counting and the direct decision and Step-0 calls all work as above. Calls are not paced (there is no TPM/RPM setting); a 429 is retried as the endpoint asks.

```bash
pip install -r requirements-together.txt
export TOGETHER_API_KEY=...
export TOGETHER_MODEL=meta-models/Muse-Spark-Open-816B-A42B   # required: a Together model ID
python main.py --url https://shop.example.com.au
```

The model must support Together's `json_schema` response format. Step 0 sends a screenshot, so a text-only model fails that call; the run then carries on without the Step-0 classification.

### Local model (llama-swap)

`checkout_navigator/engine/local_llm.py` sends every model call to a local OpenAI-compatible server, such as llama-swap in front of llama-server. It uses the `openai` SDK with `base_url` and reuses the Azure adapter the same way Together does. `LOCAL=true` takes priority over Azure, Together and Gemini. Set `LOCAL=false` to switch back.

```bash
pip install -r requirements-local.txt
export LOCAL=true                 # LOCAL_LLM_URL=http://127.0.0.1:9292/v1 and LOCAL_MODEL=moe-30b-fast are the defaults
python main.py --url https://shop.example.com.au
```

- Point `LOCAL_LLM_URL` at llama-swap's listener port, not the llama-server port behind it. llama-swap starts or swaps the server named by `LOCAL_MODEL`.
- Any small MoE model (about 30B parameters) suits the per-step decisions with reasoning off (the default alias `moe-30b-fast`). A thinking variant works too but takes longer per step.
- Each call can take up to `LOCAL_TIMEOUT_MS` (default 300 s) to cover cold swaps and long prefills.
- Screenshot calls (the Step-0 classification and the DONE check) need the vision projector (mmproj). Set `LOCAL_VISION=0` if the model has none.
- The server must accept the `json_schema` response format (recent llama-server builds do).

### Hybrid routing (fast local + strong cloud)

`checkout_navigator/engine/hybrid_llm.py` pairs a fast primary model (such as a local small MoE model of about 30B parameters via `LOCAL=true`) with a strong model (`STRONG_LLM_PROVIDER=azure`, `govai`, `together`, `openai`, or `local`):

- **Fast tier:** routine per-step decisions (`determine_next_step`, text-only) and Step-0 archetype classification (when `fast` supports vision; otherwise Step 0 falls back to `strong`).
- **Strong tier:** visual payment-wall checks (`vision.py`), Stagehand's `observe()` / `act()` fallback calls (`HYBRID_STAGEHAND=strong`), and escalated decisions (`HYBRID_ESCALATE=true`) when a step is stuck, refused, unchanged, over its stage budget, inside a frame/overlay, or when the fast tier reports `BLOCKED` (second-opinion verification). Escalated decisions attach a viewport screenshot when `HYBRID_ESCALATION_IMAGE=true`.
- **Telemetry:** `result.json` keeps combined `tokens` (for `MAX_RUN_TOKENS`) and adds `hybrid.tiers` (per-tier call and token counts) and `hybrid.escalations`. `preflight` pings both tiers.

## Code layout

```
main.py                     # entry point: python main.py --url ...
checkout_navigator/
├── config.py               # defaults, env/.env loading, Azure, GovAI and Together settings, system prompt
├── site_hints.yaml         # optional per-domain timing / never-click data
├── run.py                  # CLI: parse --url, open the session, run the loop, print the status
├── preflight.py            # Chrome, profile and one tiny model call, checked before a run
├── ledger.py               # every run in logs/ledger.jsonl; backfill, note a diagnosis, render docs/retail-ledger.md
└── engine/
    ├── navigator.py        # the loop: Are we at checkout? -> what next? -> do
    ├── archetype.py        # Step 0: landing-page archetype (one vision call) and its profile (strategy, stage budgets)
    ├── run_guard.py        # token cap, broken-plumbing tripwire, model-contract counters
    ├── dom_elements.py     # each step's element list from the page scan, ranked, with no model call
    ├── verification.py     # a one-time code sent to the shopper: the operator enters it (headed), the site is remembered
    ├── stages.py           # where a run is in the funnel, the failure_stage of one that did not finish, pages beside it
    ├── classifier.py       # is_at_checkout (no model call) and determine_next_step (one model call)
    ├── cdp_guard.py        # frame retries, waits, profile-lock cleanup, DOM hashing, cdp_act and the payment brake
    ├── azure_llm.py        # Azure OpenAI as Stagehand's LLM callback
    ├── govai_llm.py        # the GovAI brokerage (Responses API) as Stagehand's LLM callback (reuses the Azure adapter)
    └── together_llm.py     # Together AI as Stagehand's LLM callback (reuses the Azure adapter)
```

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
mypy
```

```bash
pytest
```

The tests run without a model. Those that check in-page scripts open small fixture pages in a headless Chrome and are skipped when none is found (set `CHROME_PATH`). The navigator as a whole is validated by running it against the sites in [docs/benchmark-sites.md](docs/benchmark-sites.md).

## Limits

- Local Chrome only (no Browserbase).
- Some flows hide their next step behind a wallet button or a sign-in only. Those end as `BLOCKED` or at the step budget rather than being forced.
