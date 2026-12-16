# Retail hardening plan

Goal: any CATALOG_RETAIL site reaches the payment wall (`DONE`), or stops for a reason that is genuinely the site's
(sign-in with no guest path, CAPTCHA, item not sold online). It must never stop for a reason that is ours: a loop, a
misread page or a broken model answer. We get there by running the 50 Australian retail sites below one at a time,
diagnosing every failure from what the run recorded, and fixing it **generically**.

This plan is written for the agent doing the work (Claude), and for the user reviewing it.

## Rules (from the user)

1. **Generic retail only.** No site names, domains or site-specific selectors in `checkout_navigator/` or `tests/`.
   A fixture taken from a site's `final.html` is cut down to the widget that matters and renamed.
2. **Customisation lives in the Step-0 category.** Any behaviour that is not universal goes into
   `ARCHETYPE_PROFILES[SiteArchetype.CATALOG_RETAIL]` (strategy text, `observe`, `stages`, `stage_budget`,
   `fallbacks`) in `checkout_navigator/engine/archetype.py`, or behind `archetype in RETAIL_ARCHETYPES`. It never
   lives in a per-site branch.
3. **Token-frugal.** Each run has a hard token cap (Phase 0). Diagnose from logs, screenshots and `final.html`
   before re-running anything live. Replay fixtures offline instead of revisiting sites.
4. **Every run is recorded.** The run folder (`logs/<site>/<timestamp>/`) is already written. On top of that, every
   live run gets one line in the committed ledger (`docs/retail-ledger.md`), including runs that crash at start.

## What today's Myer fixes taught us

Three failures in a row were each invisible to the next layer:

| Run | Symptom | Real cause | Lesson for the loop |
| --- | --- | --- | --- |
| 09:29 | `ERROR`, `failure_stage: infra` | Chrome only installed as a Flatpak; `CHROME_PATH` commented out | Preflight the environment before spending tokens |
| 09:32 | 22 steps of "Click the primary button", 0 tokens counted | Together's `AsyncAPIResponse.parse()` is async and was not awaited | "0 tokens over N calls" or the same exception on every step means the **plumbing** is broken: stop the run, don't let fallbacks hide it |
| 09:38 | 30 × "Click Search textbox", 590k tokens | The model dropped `instruction`; code invented "Click <target>" | When `reason` and `instruction` disagree (reason says *type*, action is *click*), the contract is broken, not the page |
| 09:42 | `BLOCKED` at cart, 75k tokens | Chosen product not deliverable to the default postcode; checkout buttons disabled | A real page state the retail strategy should recover from (remove the item, choose another), not give up on |

So the diagnosis order for every failed run is: **environment → model contract → loop/stagnation → page state →
Step-0 classification → genuine block**. Each one is checked from recorded data before any code is changed.

## Phase 0: guard rails (before the first site)

1. **Commit today's fixes** (async `parse()`, missing-`instruction` re-ask, tests) on a branch, so `code_version` is
   clean and runs are comparable.
2. **Get the test suite running**: `pip install -e '.[dev]'`, then `pytest` green. It is the gate for every fix.
3. **Preflight command** (`python -m checkout_navigator.preflight`, new): Chrome launches with `CHROME_PATH`, one
   tiny model call returns a parsed answer with token usage, and the profile dir is writable. It costs about 200
   tokens and replaces finding these failures mid-run.
4. **Per-run token cap**: `MAX_RUN_TOKENS` (default **200,000**). When it is reached, the run ends with a new status
   `TOKEN_BUDGET` and keeps its `failure_stage`. The good Myer run used 75k and the looping one 590k, so 200k
   allows a slow but honest run and stops a loop.
5. **Plumbing tripwire**: end the run as `ERROR` / `infra` when the same exception fails 3 decisions in a row, or
   when 5 calls report no token usage. This stops 09:32-type runs after about 3 steps instead of 30.
6. **Contract tripwire**: log and count a `contract_violation` when a model answer is missing a field it should
   have (`instruction` without `blocked_reason`), or when its `reason` names a verb (type/select) its `instruction`
   doesn't. The count goes into `result.json`, so the ledger shows which model or provider breaks the contract.
7. **Ledger writer**: `run.py` appends one JSON line per run to `logs/ledger.jsonl` (machine-readable, local), and
   `python -m checkout_navigator.ledger render` renders it into `docs/retail-ledger.md` (committed); `ledger note
   <run timestamp> --category ... --diagnosis ... [--fix <sha>]` records a diagnosis, `ledger backfill` adds runs
   from before the ledger. Columns: date, site, archetype,
   status, failure_stage, steps, tokens, code_version, run folder, diagnosis, fix commit.

Exit: preflight passes, `pytest` is green, and a Myer run is recorded in the ledger with a clean `code_version`.

## Phase 1: survey (one run per site, no fixes)

Run every site once, headed and sequentially, with `--max-steps 30` and the token cap. Don't fix anything yet. The
point is a baseline and a failure census, not an early win.

```bash
python -m checkout_navigator.preflight && while read -r url; do python main.py --url "$url"; done < docs/retail-sites.txt
```

`docs/retail-sites.txt` holds the 50 URLs below (liquor sites left out). Expected outcomes are set **before** running, so a "correct
block" isn't mistaken for a bug, and a bug isn't excused as a block:

| Expectation | Sites | Why |
| --- | --- | --- |
| DONE expected | Bunnings, Bed Bath N' Table †, JB Hi-Fi, Toyworld †, Microsoft, Harvey Norman, Officeworks, Kitchen Warehouse †, Petbarn ‡, Chemist Warehouse, Myer, IKEA, The Good Guys, Supercheap Auto, Platypus †, EB Games, Spotlight, David Jones, Rebel, Cotton On, BCF, Fantastic Furniture, Priceline, Booktopia, Best & Less, City Beach, HP, Forever New, Oz Hair & Beauty †, Bonds, SurfStitch, Sephora, Jeanswest, Showpo, Nourished Life, Birdsnest, Marks & Spencer, Beserk, Anaconda, Dymocks †, Bing Lee †, Appliances Online †, Baby Bunting †, Kathmandu †, Lorna Jane ‡, Peter Alexander †, Country Road †, Freedom †, Universal Store †, Lovisa † | Standard browse → product → cart → guest checkout |

† New to the list on 2026-12-09, with no runs in the ledger yet. ‡ New since Phase 7 (2026-12-10): Petbarn and Lorna Jane replace Kogan (the user's call) and Decathlon (its checkout needs an account: a genuine login BLOCKED in both Phase 7 runs). Both reached DONE as guests in the 2026-12-08 held-out runs, but not yet on this list: the next batch is their first run here. Dropped on the same day: Amazon Australia, Woolworths, Kmart, Big W, Coles, Target, Catch, The Iconic, ASOS, Mecca, Ozsale, Adore Beauty, Vistaprint and GraysOnline.

Budget for Phase 1: 50 runs × ≤200k = **≤10M tokens** worst case. Average runs should land near 100k.

Exit: 50 ledger rows, and a census table in the ledger that counts runs by `failure_stage` × diagnosis category.

## Phase 2: diagnose and fix, one failure class at a time

Work on the **largest failure class first**, not site by site. One generic fix that unblocks 8 sites beats eight
patches.

### The loop for each failed run (mostly offline)

1. **Read the record**: `result.json` (status, failure_stage, history, reason), the last 3 screenshots and
   `final.html`. Grep `run.log` for `WARNING|ERROR|contract_violation|refused|no effect`.
2. **Classify** with the order above. Write the one-line diagnosis into the ledger row.
3. **Decide**: our bug, a genuine block, or expected. Only our bugs go on.
4. **Reproduce offline**: cut `final.html` down to the widget that stopped the run. Add it as a fixture test under
   `tests/` (see `tests/browser_page.py`), with no site named and the failing assertion first.
5. **Fix generically**, in the right layer: the DOM scan for perception, `classifier.py` for prompts and decision
   handling, and the `CATALOG_RETAIL` profile for retail behaviour.
6. **`pytest` green.**
7. **One live confirmation run** on the site that failed. If it moves past the failure, record it. If it fails
   differently, go back to step 1. At most **3 live runs per site per phase**. After that, leave it in the ledger
   as "open" and move on.

### Failure classes already expected, and the generic fix for each

**A. Page-state errors the DOM already shows but the decision ignores** (Myer 09:42 is one).
Extend the scan (`cdp_guard.py` `JS_SCAN`) and `form_blockers` into **cart and product blockers**:
- cart lines marked unavailable, "not available for <postcode>", "in-store only" or "out of stock";
- a primary checkout CTA that is `disabled` / `aria-disabled`;
- `role=alert`, `aria-live` toasts, `aria-invalid` fields, and "minimum order" / "select a delivery method"
  banners.

These go into the decision prompt as "Cart blockers", the same way "Page messages" already does for forms. Retail
profile behaviour (`CATALOG_RETAIL` only): if every cart line is unavailable, remove it, go back to browse, and open
a different product. Prefer cards that say "delivery available", or that have no "in-store only" badge. The site's
own "Change delivery location" link is also fair game: set `%address%` there, then re-check.

**B. Delivery postcode before stock** (Myer showed 2600, its default, not our 2615).
Retail profile: when a product or cart page offers "check delivery / enter postcode", fill in the persona postcode
**before** Add to cart. This is generic and has no site names.

**C. Step-0 misclassification** (Myer was once labelled SUBSCRIPTION_OR_GATED because of a Myer One modal the DOM
scan didn't see).
Cross-check the vision verdict against the DOM: if the scan finds ≥ N priced product cards and no blocking overlay,
override SUBSCRIPTION_OR_GATED → CATALOG_RETAIL and log the override. The archetype check already compares the
model's overlay claim with the DOM; this extends it to the verdict. Fixture: a homepage with a membership modal
over a product grid.

*Done (2026-12-03).* Phase 1 classed only 20 of 46 runs CATALOG_RETAIL. The prompt was tuned offline first:
landing screenshot + scan captured for the 48 sites and 13 non-retail controls (flights, hotels, tickets, food
delivery, meal kits, streaming), no navigation. The old prompt got 13/32 stores and 3/11 controls right. The new
one gets 183/183 over three runs. It does this with its own short system prompt instead of the navigator's, the
archetype definitions in the prompt, a list of what does *not* change the archetype (popups, sign-in links, store
selectors, interstitials, bot checks: judged by the URL), and the scan's counts as text (`landing_facts.page_facts`).
Behind it, `store_evidence` (≥ 6 priced links and a cart, or ≥ 3 buy buttons) overrides any other answer to
CATALOG_RETAIL. The same applies to a failed call and to an unusable answer (empty, "...", not in English). It fired
on 24 of 48 stores and on none of the 13 controls. Grocery came out CATALOG_RETAIL.

**D. Contract breaks and loops.** These are mostly handled by Phase 0. Add a test whenever a new provider or model
quirk appears: a missing key, a wrong type, or prose around the JSON.

**E. Gates.** Country/region pickers and cookie walls, handled in the generic popup and overlay path with Australia
as the country. Age gates are out of scope with the liquor sites.

**F. Search and product selection.** A search box that needs typing, products with configurators (laptops, phones,
furniture). Retail strategy: avoid "Customise / Build" products in favour of ones with a direct "Add to cart"
button. If the only path is a configurator, accept its defaults.

New classes found in Phase 1 are added to this list with the sites that show them before anyone writes code.

## Phase 3: regression and confidence

- **Regression set**: every site that has reached DONE. After each batch of fixes, re-run the regression set
  **headed, once**, and stop the batch if any site regresses. (Changed 2026-12-05: headless runs hit bot, CDN or
  Chrome error pages on 7 of 27 sites that pass headed. A headless block that ends within 8 steps means "recheck
  headed", not a regression.)
- **Confidence run**: when all failure classes are closed or parked, run the 41 "DONE expected" sites **twice**
  each with one `code_version`.
- **Held-out check**: 5 Australian retail sites that are **not** on this list (chosen at that point, not tuned on).
  This is the only honest measure of "any retail site". If they do much worse than the list, the fixes were
  overfit.

## Done means

- ≥ 85% of "DONE expected" sites reach DONE in ≥ 1 of 2 confidence runs, and ≥ 75% in both.
- 4 of the 5 held-out sites reach DONE.
- Every "legit BLOCKED" and "probably not completable" site stops in ≤ 8 steps with an honest reason.
- No run uses more than 200k tokens. Median tokens per DONE run is ≤ 120k.
- No run repeats the same action more than twice on one page.
- Zero runs hide a plumbing error behind a fallback: every `ERROR` / `infra` is detected within 3 steps.
- Every fix has a fixture test that names no site, and every live run has a ledger row.

## Token budget (whole campaign)

| Phase | Runs | Cap |
| --- | --- | --- |
| 0 | preflight + 1 Myer run | ~0.2M |
| 1 | 50 | ≤ 10M |
| 2 | ≤ 3 per failing site, ~25 sites | ≤ 15M |
| 3 | regression + 82 confidence + 5 held-out | ≤ 20M |

If the campaign passes **100M tokens**, stop and report the ledger before going on.

## Decisions (2026-12-02)

1. **Provider: an open-weights model on Together AI** for the whole campaign. It drops optional JSON keys: with
   `instruction` optional it left it out of every answer in an A/B test on real decision prompts (6/6), and each
   such answer cost a second call (15 of 52 calls in the Phase 0 exit run). `instruction` is now required (still
   nullable for a block): 0/6 left out. The re-ask stays as a backstop and is counted as `missing_instruction`.
2. **Liquor is out of scope**: Dan Murphy's and Naked Wines are not run.
3. **Grocery** (Woolworths, Coles) is left to Step 0. A grocery archetype is only added if both fail the same way.

## Found in Phase 0, for Phase 2

- **A transient "Something went wrong, please retry."** after a form's submit (Myer exit run): the model cancelled and
  re-edited the address instead of retrying. Class A addition: when the page's own message asks for a retry, press
  the same button once more before changing anything else.
