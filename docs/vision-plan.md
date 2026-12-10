# Plan: a visual DONE check and a screenshot on every step

Status: Part A and B1/B3 built 2026-12-08 (`engine/vision.py`, `vision_replay.py`, `tests/test_vision.py`); B2 (marks)
not built, by design. Not yet tried on a live run or on the saved screenshots (step 1's replay needs the Windows
host's `logs/`).
Context: [retail-hardening-plan.md](retail-hardening-plan.md), [retail-ledger.md](retail-ledger.md) (Phase 3 attempt 4).

## Why

The navigator decides from the DOM: `JS_SCAN` builds the element list, and regex classifiers decide whether
the page is the payment step. The model sees a screenshot only once, at Step 0, at `detail: "low"`
(`archetype.classify_screenshot`). In Phase 3 attempt 4, many failures came from the DOM view and the screen
disagreeing:

| Failure in attempt 4 | Sites | What the screenshot showed |
|---|---|---|
| False DONE: payment signals on a page that is not the payment step | Bunnings x2, Cotton On x2 (earlier: Kogan, Target, IKEA, Myer) | A contact step or login step, with no card form |
| Missed DONE: the payment step was open, but no signal fired | Sephora, Marks & Spencer, Chemist Warehouse (attempt 3) | "Payment methods" open, with card fields |
| Controls the scan can't see or misreads | Myer (styled dropdown), Microsoft and M&S (checkout frames), Bunnings (an "Order summary" bar marked over the form) | The form, as a person sees it |

**Since then (PR 60, merged 2026-12-08), some of these have DOM fixes of their own:**
- `035b0a8`: 'Select your payment:' reads as a payment heading, and a late-rendering checkout gets a second look
  (the Sephora case).
- `c3a8080`: a cross-origin frame's card form is read over CDP and counts toward the payment wall (the M&S case).
- `05bc0a9`: a styled dropdown is listed at its box and chosen by setting the hidden select (the Myer case).
- `781f175`: a covered target names its cover's own close (the Bunnings case, in part).

None of them is live-tested yet. Part A is still worth doing, as a cross-check on every DONE rather than a fix for
named sites; whether Part B is still needed depends on how those sites do in the next batch. Step 3 below runs on
code with PR 60 in it.

Part A fixes the first two rows at a cost of about 1-3k tokens per run. Part B targets the third row at about
1.1k tokens per step (+28% tokens per run).

## Where things plug in today

- **One model call per step:** `classifier.determine_next_step` → `llm.structured(system, prompt, NextActionModel, ...)`.
  The prompt is rebuilt each step, and history is text only. `structured()` already accepts a list of content parts
  (text and `image_url`), and the rate limiter already counts 85 tokens per low-detail image and 1,100 per other
  image (`azure_llm._image_tokens`).
- **Five ways a run ends as DONE** (`navigator.py`):
  1. **Wall check:** `_walk`, `is_at_checkout(page, elements)` before the decision.
  2. **Second look:** `_second_look`, when the model claims payment and the signals agree 2.5 s later.
  3. **`purchase_next`:** `_decision_end`, when the model stops short of a final-purchase button.
  4. **Safety brake:** `_act`, `stopped_by="safety_brake"`.
  5. **Final look:** after the last step.
- **Screenshots:** `snapshot()` saves a JPEG each step for the logs, after the decision.

## Part A: visual DONE check

### A1. New module `engine/vision.py`

- **`async capture(page) -> bytes`:** a viewport JPEG at quality 70, with a 10 s timeout. It is shared with Part B.
- **`class PaymentVerdict(BaseModel)`:**
  - `payment_step_open: bool`
  - `evidence: list[str]`: the payment elements the model can see, quoted (for example 'Card number', 'Expiry', 'CVV',
    'Select your payment: Google Pay / Card').
  - `page_is: Literal["payment", "login", "contact_or_delivery", "cart", "product_or_listing", "other"]`
  - `reason: str`
- **`async check_payment_page(page, llm, url, why) -> PaymentVerdict | None`:** one `structured()` call with a short
  system prompt of its own and the screenshot at `detail: "high"`. It returns `None` on any failure, and the caller
  then behaves exactly as today.
- **What the prompt says counts:** "The payment step is open when card-entry fields (number, expiry, security code) or a
  list of payment methods to choose from is the current step of the checkout. It is NOT open on:
  - a login, contact, delivery or shipping step that shows express-pay buttons (Apple Pay, PayPal, Shop Pay) above it;
  - payment logos in a footer or banner;
  - a cart, a product page or a listing."
- **Stricter rule:** `payment_step_open` counts only if `evidence` names at least one card field or payment-method choice.
  A bare "yes" is read as no.

### A2. Gate every DONE

A new `async confirm_done(page, context, source, url) -> bool` in `navigator.py` is called at all 5 DONE exits:

| Exit | Signals say | Vision says | Result |
|---|---|---|---|
| 1. wall check | payment | open | DONE, with `confirmed_by="dom+vision"` |
| 1. wall check | payment | not open | **Veto:** no DONE. A history note tells the model what the screenshot showed ("this is a contact step; continue as guest"). The run goes on. |
| 2. second look | no payment | open | **Recover:** DONE, with `confirmed_by="vision"` (the Sephora and M&S case) |
| 2. second look | no payment | not open | Going on, as today |
| 3. `purchase_next` | (any) | not open | Veto, as row 2 |
| 4. safety brake | (any) | not open | The click stays refused and the run goes on, instead of ending DONE (the Kogan 7 Dec case) |
| 5. final look | payment | not open | MAX_STEPS_EXCEEDED instead of DONE |
| any | any | call failed (`None`) | Today's behaviour |

**Limits:**
- **One check per URL plus DOM hash:** an unchanged page isn't re-asked, and the earlier verdict is reused.
- **At most 3 vetoes per run.** After that, the signals decide alone, and the run result carries `vision_vetoes_exhausted`.
  This bounds the cost if vision is wrong in a loop.
- **The extra 2.5 s settle stays** in the second look.

### A3. Recording

- **The run result** gets `vision_checks: [{step, source, answer, page_is, evidence, reason}]`, `vision_vetoes`, and
  on every DONE `confirmed_by`: `dom` (no check, a failed one, or vetoes spent), `dom+vision` (the page and the
  screenshot agree), or `vision` (the screenshot alone). Model tokens for the checks are counted with the run's own.
- **`ledger.py`** carries `confirmed_by` and the veto count into `ledger.jsonl` (additive fields; old rows render
  unchanged). A `confirmed_by="vision"` DONE counts as a pass straight away (decided 2026-12-08); Claude checks its
  screenshot while the batch runs, and `render` lists these runs in their own section.

### A4. Config

- **`VISION_DONE_CHECK`:** default `1` with Azure (GPT-4o has vision), and default `0` with Together unless
  `TOGETHER_VISION=1`, since DeepSeek takes no images. It goes in `NavigatorConfig.vision_done_check`, `.env.example`
  and the README's settings table.

### A5. Tests (fixtures that name no site, as the plan requires)

- **`tests/test_vision_done.py`**, with a fake `llm` returning set verdicts:
  - a veto at exit 1, where the run continues and the note lands in history;
  - a recovery at exit 2;
  - a veto at exit 3 and at exit 4 (the brake refuses but doesn't end the run);
  - a failed call, which falls back to signals;
  - a yes with empty `evidence`, read as no;
  - one check per page;
  - the veto cap;
  - the flag off, which gives today's behaviour unchanged.
- **Tokens:** the image is counted at 1,100 by the rate limiter and run guard.

### A6. Offline replay before any live run

- **Script:** `python -m checkout_navigator.vision_replay <run dirs...>` runs `check_payment_page` on each run's saved
  `step-NN_checkout-reached.jpg` or `final.jpg`, and compares the verdict with the ledger's label: `ok` DONE should be
  open; `contract` false DONE should not be; the noted missed DONEs should be open.
- **Labelled set:** about 50 screenshots from attempts 1-4. That's every real DONE of attempt 4 (37), the 4 false DONEs,
  the 7 Dec false DONEs (Kogan, Target, IKEA, Myer) and the missed DONEs (Sephora x2, M&S, Chemist Warehouse).
- **Cost:** about 50k tokens, with no browser. It needs the `logs/<site>/<run>/screenshots` folders, which are on the
  Windows host and not in git.
- **Pass bar:** 0 false "open" on the false DONEs, and at least 95% "open" on the real DONEs. Below that, change the
  prompt before going live.
- **To add (Phase 5, #13 of the fix queue):** BCF `2026-12-09_09-01-54`, `step-19_click-the-credit-card-option.jpg`
  (on the Windows host) as an "open" case: a progress bar at "4 PAYMENT", the heading "Payment" and a "PAYMENT
  METHODS" list with a Credit Card radio. The check answered `not_open` with `page_is: payment` and the evidence
  `'Credit Card'`; `confirms()` now reads that contradiction as open. The one-page checkouts saved only by the veto
  cap (Microsoft, Harvey Norman, Booktopia, City Beach, HP, Forever New, Jeanswest, Showpo, Beserk, Lorna Jane,
  Culture Kings, Petbarn) are "open" cases too, now judged on a screenshot scrolled to the card fields.

**Part A cost:** about 1.1k tokens per check, 1-3 checks per run, so about 0.1-0.25M per 87-run batch.

## Part B: a screenshot on every step

### B1. Plain screenshot with the decision

- **Where the image goes:** `determine_next_step` takes the screenshot through `vision.capture` right after `_observe`,
  so the image and the element list show the same moment. It sends `[text prompt, image_url (detail high)]` to
  `structured()`. If the screenshot fails, the step goes text-only.
- **Only the current image is sent.** History stays text, so the cost per step is flat and doesn't grow across a run.
- **Reuse:** the same bytes are saved as the step's log snapshot (`snapshot()` takes optional bytes) instead of a second
  capture. Part A's check on the same page reuses them too.
- **System prompt:** one paragraph added: "A screenshot of the viewport is attached. Use it to see which dialog or
  checkout section is open and what is covered. Act only on listed elements by [index]. If what you need is visible but
  not in the list, say so in `reason` and name it as shown."
- **The re-ask in `determine_next_step`** (missing instruction) reuses the same image.

### B2. Numbered marks on the screenshot (only if B1 shows index mistakes)

- **How:** before the screenshot, a JS overlay draws each listed element's `[index]` on its bounding box (in the
  viewport only), and is removed straight after. The model can then match what it sees to an index without coordinates.
- **Gate:** do this only if B1's runs show `target_index`/instruction mismatches rising (they're logged today as
  "target_index N does not match").

### B3. Cost controls

- **`VISION_PER_STEP`:** `0` (off), `1` (every step) or `auto`. `auto` sends the image only when:
  - a dialog or overlay is open;
  - the page didn't change after the last action;
  - controls come from a frame (`frame_holds_page`);
  - the stage is `form`, `address` or `cart`;
  - or the model reported `stuck` last step.
- **`VISION_STEP_SCALE`:** `1.0`, or `0.71` to capture at about 1024 wide through CDP `Page.captureScreenshot`
  `clip.scale`. That gives 4 tiles (765 tokens) instead of 6 (1,105), with no new dependency.
- **`MAX_RUN_TOKENS`:** with `VISION_PER_STEP=1`, the default goes from 200k to 250k (decided 2026-12-08). Image
  tokens count against it. They come to about 33k on a 30-step run, and Microsoft already ended at 203k.

**Part B cost (GPT-4o, high detail):** about +1.1k tokens per step, +21k on a typical 19-step run, and +1.9M (+28%) on an
87-run batch. With `auto`, expect under half of that. With scale 0.71, about 30% less again.

### B4. Tests

- **Message shape:** the decision call carries one image when on and none when off. `auto` triggers correctly on each
  condition. A failed capture falls back to text. The snapshot reuses the bytes. The history has no images.
- **Budget:** the token budget default follows `VISION_PER_STEP`.

## Order of work and what to measure

| # | Change | Commit-sized? | Live check (on the Windows host) |
|---|---|---|---|
| 1 | `vision.py` + `check_payment_page` + replay script | yes | Offline replay only (A6) |
| 2 | `confirm_done` at the 5 exits, config, ledger fields, tests | yes | **Regression:** the 13 sites DONE in both runs (no losses allowed). **Targets:** Bunnings, Cotton On, Sephora, Marks & Spencer, Chemist Warehouse. One run each, about 18 runs. |
| 3 | B1 screenshot per step (`VISION_PER_STEP=1`) | yes | The failing sites in `loop` and `page_state`: Myer, Microsoft, Spotlight, Supercheap, Mecca, Jeanswest, Best & Less, Anaconda, Fantastic Furniture, Officeworks, plus held-out Adairs and Repco. One run each, against attempt 4. |
| 4 | Decide `auto` or `1`, and the scale, from #3's tokens and outcomes | small | none |
| 5 | B2 marks, only if #3 shows index mistakes | yes | Same sites as #3 |
| 6 | Full confidence run on **one** `code_version` | none | 41 sites x2 + 5 new held-out sites, as the plan requires |

**Measures per batch:**
- DONE in 1 and in 2 runs (excluding the 5 sites blocked by missing functionality);
- false DONEs (screenshot-checked);
- runs with `confirmed_by="vision"` and how many of them were real;
- vetoes, and vetoes later proved wrong;
- median tokens per run and per DONE;
- runs over 250k;
- median steps.

**Expected:**
- **Part A:** the 4 false DONEs of attempt 4 go away, and 2-3 missed DONEs are recovered. That's about +3 sites "DONE in
  ≥1 run" (58% → about 64% of 36), for under 0.25M tokens a batch.
- **Part B:** uncertain. It should help Myer, Microsoft, M&S and Bunnings, where the screen is right and the DOM is
  wrong. GPT-4o's loops (Supercheap item choice, Fantastic Furniture) may not change. Step 3 measures it before it is
  kept.

## Risks

- **Vision says "open" when it isn't:** then the GPT-4o check makes the very false DONE it was meant to stop. Mitigations:
  - the evidence rule (A1);
  - the replay bar (A6);
  - `confirmed_by="vision"` DONEs pass straight away; Claude checks each DONE's screenshot as the batch runs, and they
    are listed apart in the ledger.
- **Vision vetoes a real DONE:** the run goes on and may run out of steps on the payment page. Mitigations:
  - the veto cap;
  - after a veto, the safety brake still stops any pay click;
  - vetoes are logged, so wrong ones show up in the ledger.
- **Screenshot timing:** a screenshot taken while the page is still loading shows a half-drawn step. B1 takes it after
  `_observe`, which already waits for panels. A2 keeps the 2.5 s settle.
- **Bot checks:** a screenshot of a challenge doesn't change the rules. The model still reports it, and doesn't attempt it.
- **Together/DeepSeek:** both parts are off unless that model takes images.

## Decisions (2026-12-08)

1. **Run cap:** image tokens count against it, and `MAX_RUN_TOKENS` goes from 200k to 250k when screenshots are on.
2. **Step 3 batch:** `VISION_PER_STEP=1`, a screenshot every step, so the only difference from attempt 4 is the image.
   `auto` and the scale are decided in step 4 from that batch's numbers.
3. **Ledger:** a `confirmed_by="vision"` DONE counts as a pass straight away, with no separate human check. Claude
   checks each DONE's screenshot while the batch runs, as it already does when noting ledger rows, and re-notes a wrong
   one as a false DONE (`contract`).
