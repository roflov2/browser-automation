# Retail campaign: handoff

Where the retail hardening campaign stands, for the next agent (Claude) picking it up, possibly on another machine.
Read this first, then [retail-hardening-plan.md](retail-hardening-plan.md) (rules, phases, done criteria) and
[retail-ledger.md](retail-ledger.md) (every run and its diagnosis). Last updated 2026-12-07, at commit `b2543ec` plus
the handoff commit.

## Where we are

- **Branch** `feature/ReAct`, about 180 commits ahead of `main` (last merge: PR #59). Not merged yet.
- **Phase 3 (regression)** is under way. Of the 27 sites that had reached DONE, **25 reach payment again**.
- **Ledger**: 233 runs, 66 DONE, **27.85M tokens** spent. The plan says to stop and report at 30M.
- Across all 48 sites, using each site's latest run, 24 reach payment. Most of the rest stop at a sign-in or a one-time
  code (genuine blocks) or have an open page-state problem listed in the ledger.

## Next steps, in order

1. **BCF** (regression, `address` stage). Guest checkout is reached, then the order summary (a fixed side column that
   has scrolled under the fixed header) is read as an overlay, and the model "closes" it with the header's Back link,
   leaving checkout. `e716984` aimed at this and did not hold. Needs a live probe at the guest form.
2. **Sephora** (regression, `form` stage). The payment step is reached at step 17 (accordion '5. PAYMENT METHODS',
   PLACE ORDER showing), but no `payment_options` are found although `6b61440` targets this layout; the run then
   redoes delivery to the step limit. Needs a live probe of the payment step's heading and block.
3. Re-run both, **headed**, record them in the ledger, commit.
4. **Stop and ask the user** before Phase 3's confidence runs (82 runs + 5 held-out, budgeted up to 20M). That would
   take the campaign well past the 30M line, so it needs the user's go-ahead and possibly a smaller plan.

## Rules and decisions (from the user)

- Generic retail only: no site names, domains or site-specific selectors in code or tests. Customisation lives in
  the Step-0 archetype (`ARCHETYPE_PROFILES` / `RETAIL_ARCHETYPES`), never per site. Every fix gets a site-free
  fixture test.
- Token-frugal: `MAX_RUN_TOKENS` cap (200k); diagnose from the run's logs, screenshots and `final.html` before
  re-running. At most 3 live runs per site per phase.
- **Every live run is recorded** in the ledger with a diagnosis (workflow below).
- Where a run stops at a sign-in, say whether a guest path was offered and missed (the ledger's `guest_offered` and
  "Sign-in blocks" section do this; also check by hand for login loops that did not end BLOCKED).
- The model is **DeepSeek on Together AI** (`TOGETHER_MODEL`, default in `checkout_navigator/config.py`). Fixes
  must work with its quirks; do not propose switching provider. Liquor sites are out of scope. Grocery is left to
  Step 0.
- **Run regressions headed.** Headless runs hit bot, CDN or Chrome error pages on many of these sites that pass
  headed (7 of 27 on 5 Dec; 5 of them reached payment headed). A headless block that ends within 8 steps means
  "recheck headed", not a failure.
- Some steps hand over to a person at the headed browser: one-time codes, passcode fields and visible captchas wait
  for the operator (300s), then end BLOCKED.

## Setting up on Windows

```powershell
py -3.11 -m venv .venv            # Python 3.11 or later
.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-together.txt
pip install -e .
copy .env.example .env            # set TOGETHER_API_KEY; TOGETHER_MODEL may stay unset (the default is DeepSeek)
python -m checkout_navigator.preflight   # Chrome, profile and one tiny model call
python -m pytest -q               # 512 passed, 144 skipped on Linux at handoff
```

- `.env` is not committed: the API key has to be set again. `CHROME_PATH` is only needed if preflight cannot find
  Chrome (on the Linux machine Chrome was a Flatpak, so it was set there; a normal Windows install is found).
- Keep `HEADLESS` unset (headed). The `.chrome-profile/` folder is not committed and starts empty.
- One run: `python main.py --url https://www.<site>/`. Each run writes `logs/<site>/<timestamp>/` (result.json,
  run.log, screenshots, final.html) and appends a line to `logs/ledger.jsonl`.

## The ledger

`logs/ledger.jsonl` is the source and **is committed** (the rest of `logs/` is git-ignored); `docs/retail-ledger.md`
is rendered from it. Run folders are stored with forward slashes, so the Linux rows match on Windows.

```powershell
python -m checkout_navigator.ledger note <timestamp or site/timestamp> --category page_state --diagnosis "..." [--fix <sha>]
python -m checkout_navigator.ledger render     # rewrites docs/retail-ledger.md; commit both files
python -m checkout_navigator.ledger backfill   # adds any run folder the ledger missed (killed runs too)
```

The run folders of earlier runs (screenshots, `final.html`) stayed on the Linux machine. The ledger's diagnoses are
all that carries over, so BCF and Sephora need a fresh live run to probe.
