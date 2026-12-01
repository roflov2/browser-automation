# Benchmark sites

"Better" means a higher DONE rate on this list, not one site getting past one step. Run every site headed, three
times, off the corporate network (or with a `--profile-dir` that already holds the Microsoft sign-in), and compare
each run's `result.json`:

- `status`: DONE is the payment wall (or the safety brake) reached.
- `failure_stage`: for a run that is not DONE, the furthest funnel stage it reached (`landing`, `browse`,
  `product`, `cart`, `form`, `address`, `payment_gate`), or `infra` (browser closed, network sign-in, waiting room,
  rate limit). `infra` runs say nothing about the navigator; leave them out of the DONE rate and re-run them.
- `code_version`: the commit the run used (`-dirty` with uncommitted changes). Only compare runs of one version.
- `steps` and `tokens.total`: the cost of getting there. Keep `tokens.total` per run well under the deployment's
  TPM limit when running sites back to back.

A failed run leaves `screenshots/final.jpg` and `screenshots/final.html`. The HTML is the page as it was when the run
stopped: cut it down to the widget that stopped the run and add it as a fixture test (see `tests/browser_page.py`),
with no site named in the test.

| Archetype | Sites |
| --- | --- |
| CATALOG_RETAIL | https://www.jbhifi.com.au, https://www.myer.com.au, https://www.bigw.com.au |
| DATE_BOOKING | https://www.qantas.com/au/en, https://www.virginaustralia.com/au/en, https://www.wotif.com |
| LOCATION_DELIVERY | https://www.dominos.com.au, https://www.menulog.com.au |
| EVENT_TICKETING | https://premier.ticketek.com.au, https://www.ticketmaster.com.au |
| SUBSCRIPTION_OR_GATED | https://www.hellofresh.com.au, https://www.marleyspoon.com.au |

```bash
for url in https://www.jbhifi.com.au https://www.myer.com.au https://www.qantas.com/au/en; do python main.py --url "$url"; done
```

```bash
jq -r '[input_filename, .code_version, .status, (.failure_stage // "-"), .steps] | @tsv' logs/*/*/result.json
```

## Done means

- No run ends with the same submit clicked more than twice on one page.
- JB and Myer reach DONE in under 30 steps in at least 2 of 3 headed runs each.
- Every new behaviour has a fixture test built from a saved `final.html` or a minimal reproduction, naming no site.
