# Launch checklist

What is left between "tested code on fixtures" and "a developer can call the API", in order, with how to know each step
worked. Only the repository owner can do most of it: the steps need accounts, a payment method, a portal login or admin
rights. Nothing here has been done.

> **Status on 25 December 2026, stated plainly.** Not deployed. No call to data.gov.in has ever been made: the API key
> is pending and every dataset's `resource_id` is `TODO_VERIFY`. A deployment today can only serve the labelled **SAMPLE**
> rows, and every response, page and CSV says so. **Never describe the sample as live or real data.** Scope is exactly
> two datasets: `daily-mandi-prices-agmarknet` and `realtime-aqi-by-station`.

**Contents:** [Labels used](#labels-used) · [A. Before any account](#a-before-any-account) ·
[B. Free-tier deploy with sample data](#b-free-tier-deploy-with-sample-data) · [C. Smoke test](#c-smoke-test-after-deploying) ·
[D. After the first deploy: what else must change](#d-after-the-first-deploy-what-else-must-change) ·
[E. Real data](#e-real-data) · [F. Quality checklist](#f-quality-checklist-implemented-vs-planned) ·
[G. Target ladder](#g-target-ladder-targets-not-claims) · [What was and was not verified](#what-was-and-was-not-verified)

## Labels used

* **Owner** means only the repository owner can do it (account, card, login, admin rights).
* **DONE** means implemented and covered by a test in this repository. **PLANNED** means not built.
* **TARGET** means an aim to work towards. It is never a result, and it must never be quoted as one.
* **Unverified** means it has not been seen working on the real service.

## A. Before any account

| ☐ | Step | Owner | How you know it worked |
|---|---|---|---|
| ☐ | Push the repository to GitHub (public). Render builds from a repository, and a public repo is what makes this verifiable by others | yes | the repository page opens while logged out |
| ☐ | Watch the first CI run: lint plus tests on Python 3.12 and 3.13 against a Postgres service container. **It has never run**, and 3.13 installation is untested | yes | both matrix jobs green; the README badge turns green. If one fails, fix it before anything else |
| ☑ | **Done:** `LICENSE` (MIT) exists at the repository root, dated 26 Dec 2026, and was pushed on 29 Dec 2026. The data's licence (GODL) is separate and already recorded in every response | yes (a decision) | GitHub shows the licence in the sidebar (check this once on the repository page: not seen from here) |
| ☑ | **Done:** `SECURITY.md` (how to report a problem) and `CONTRIBUTING.md` (how to run the tests, how to propose a dataset) exist at the repository root, both dated 26 Dec 2026 | yes | both files render on GitHub (check once on the repository page: not seen from here) |
| ☐ | Set the repository description and **topics** (see [FIRST-USERS.md](FIRST-USERS.md#github-topics-and-repository-page)) | yes | topics visible under the description |
| ☐ | Decide the public contact for dataset requests (a GitHub issue template is the cheapest; it lives under `.github/`, which these docs do not touch) | yes | a visitor can tell where to ask |

## B. Free-tier deploy with sample data

This follows the README's "Free-tier deploy" section; read that for the reasoning and the environment variables. It serves
**sample data only** and has **no ingest worker and no scheduler**.

| ☐ | Step | Owner | How you know it worked |
|---|---|---|---|
| ☐ | **Neon:** create a project. Copy the **pooled** connection string (host contains `-pooler`) and the **direct** one | yes (account; ask whether a payment card is needed at signup, not verified here) | two strings saved in a password manager, not in a file in the repository |
| ☐ | **Upstash (optional):** create a Redis database, copy the TLS URL (`rediss://...`). Skipping it is fine: the rate limit then counts in memory and `/health` says `redis: not_configured` | yes | one URL saved |
| ☐ | **Seed once from your machine** with the *direct* Neon string: `pip install -e .`, set `DATABASE_URL`, run `python -m bharatdata.seed --init-schema` | yes (the connection string) | output lists both datasets as `created` (8 and 11 rows); run it again and it says `unchanged` |
| ☐ | **Render:** use the *New +* menu entry that reads `render.yaml` from the repository; paste `DATABASE_URL` (the **pooled** string) and `REDIS_URL` when asked. Do **not** set `BHARATDATA_ADMIN_TOKEN` | yes (account; a payment card may be asked: unverified) | the build finishes and the service is "live" in Render's dashboard. **Expect to fix something**: neither `render.yaml` nor the image build has ever run on Render |
| ☐ | Run the smoke test below | no | every line passes |
| ☐ | Note the real URL and the date of the first successful smoke test | yes | written down for section D |

## C. Smoke test after deploying

There is no automated end-to-end or smoke script against a deployed URL (PLANNED; see section F). Until there is one, run
these by hand, replacing the host. Pass means the stated result. These expectations come from the same requests run
against the real app on a local seeded database.

```bash
HOST=https://<your-service>.onrender.com        # the first request may be slow: the free service sleeps

curl -s  "$HOST/health"                         # "status": "ok", database "ok", "sample_data": true
curl -s  "$HOST/v1/datasets"                    # "count": 2; every dataset has is_sample true and a SAMPLE DATA notice
curl -s  "$HOST/v1/datasets/realtime-aqi-by-station/rows?limit=3"      # count 3, a next_cursor, is_sample true
curl -s  "$HOST/v1/datasets/daily-mandi-prices-agmarknet/rows?state=maharashtra"   # 1 row (case-insensitive exact match)
curl -s -o /dev/null -w "%{http_code}\n" "$HOST/v1/datasets/petrol-diesel-prices-by-city"   # 404: not published
curl -s -o /dev/null -w "%{http_code}\n" "$HOST/v1/datasets/daily-mandi-prices-agmarknet/rows?typo=1"   # 422
curl -s -D - -o /dev/null "$HOST/datasets/daily-mandi-prices-agmarknet.csv"   # attachment name contains SAMPLE; X-Sample-Data: true (use GET: HEAD answers 405)
curl -s  "$HOST/datasets/realtime-aqi-by-station" | grep -i -E "noindex|SAMPLE DATA"   # both present
curl -s -o /dev/null -w "%{http_code}\n" "$HOST/docs"      # 200 (Swagger UI)
curl -s -o /dev/null -w "%{http_code}\n" "$HOST/admin/fetch-runs"   # 503: admin is closed on this deployment
curl -s -H "Origin: https://example.org" -D - -o /dev/null "$HOST/v1/datasets" | grep -i access-control   # allow-origin: *
```

Then, once, check the rate limit's client address: from two different networks, read `X-RateLimit-Remaining` on `/v1/datasets`.
If both networks share one counter, Render's `X-Forwarded-For` layout is not what `BHARATDATA_TRUSTED_PROXY_HOPS=1` assumes:
raise or disable `BHARATDATA_RATE_LIMIT_PER_MINUTE`. Finally measure and **write down** the cold-start time after idle; the README
says it is unmeasured.

## D. After the first deploy: what else must change

* **The README placeholders and status text are asserted by tests.** `tests/test_docs.py` requires the README to contain
  `https://<your-domain>`, at least two "placeholder" markers, and the admissions "no call to data.gov.in has ever been made",
  "not deployed" and "has never been brought up". When something becomes true, update the README **and the matching assertion**
  in the same change, and say what you verified. Do not weaken the text to make a test pass.
* Replace the placeholder live URL and add a real screenshot of a dataset page. The screenshot will show the red SAMPLE DATA
  banner; keep it. Opening the pages in a browser has never been done.
* Fill in the unverified list in the README ("Not verified") one item at a time as each is observed: Render accepts
  `render.yaml`, the image builds, Neon's pooled endpoint works, Upstash over TLS works, the real `X-Forwarded-For` layout, the
  cold-start time, whether `/health` polling keeps Neon awake and spends its free compute.
* If you set an uptime monitor, make it read the `/health` **body** (`status`), not just the code: it is always 200.

## E. Real data

This is what turns a demo into a product. It is **blocked on the data.gov.in API key**.

| ☐ | Step | Owner | How you know it worked |
|---|---|---|---|
| ☐ | Get the personal data.gov.in API key. As the owner understands the portal today, login goes through JanParichay with an OTP and the key is under *My Account*. **Unverified here: check the portal's current flow.** Keep the key out of the repository and out of chat: it goes only in `DATA_GOV_IN_API_KEY` | yes (login and OTP) | the key works once against a resource, by hand |
| ☐ | Find each dataset's resource on the portal and copy its UUID into `registry/<slug>.yaml`; set `resource_id_status: VERIFIED` only after one real response confirms it. Both datasets still say `TODO_VERIFY`; **never guess a UUID** | yes (portal login) | the registry loader and the schema check accept it; the fetcher no longer says "not fetchable" |
| ☐ | Make one real fetch **locally** with `DATA_GOV_IN_API_KEY` set (the fetch task shown in [deploy.md](deploy.md), run outside Docker with `DATABASE_URL` pointing at a local Postgres; `scripts/demo_fetch.py` shows the same flow against a mock). **Unverified:** this has never been run with a real key. Look at the raw file: real field names and casing, date formats, units, the time zone of `last_update`, whether `aqi` and `aqi_category` exist per row | yes | you can write down the real shape |
| ☐ | Fix the connectors and the registry `expected_schema` to match; add the real (small, licence-checked) response as a new golden fixture, with the expected output written by hand. Remove the `TODO_VERIFY` notes only for what was confirmed | needs the real response | the suite stays green with the new golden tests |
| ☐ | Decide **where real data runs.** The free tier has **no worker, no scheduler and an ephemeral disk**, so real snapshots cannot be produced or kept there. Options: the Oracle VM stack in [deploy.md](deploy.md) (works as designed, never run for real), or a new loader that publishes locally produced snapshots to durable storage (PLANNED, not built). Boot-time restoring of files from a bundled sample does not scale to real data | yes (a decision) | written down in the architecture document |
| ☐ | First real run: check `fetch_runs` (admin route, needs `BHARATDATA_ADMIN_TOKEN`) shows `succeeded`, the snapshot has `is_sample` false, and `data_notice` is null | yes | and only then may the README say real data is served, for that dataset |
| ☐ | Run on schedule for a week and count successful runs against expected ones | yes | the numbers come from `fetch_runs`, not from memory |

## F. Quality checklist: implemented vs planned

A fit-for-purpose bar for a focused, public, solo product: only items that make the project verifiable, not decoration.

| Area | Item | State | Evidence or what to build |
|---|---|---|---|
| Tests | Unit, integration, golden tests | **DONE**: 1169 passed, 0 failed, 0 skipped (25 Dec 2026): 1153 code and behaviour tests plus 16 documentation checks | `tests/`; all HTTP mocked, real Postgres |
| Tests | Automated end-to-end or smoke test against a running server | **PLANNED** (partly) | the demo launcher and the launcher tests start a real process; there is no script that probes a deployed URL. Section C is the manual stand-in. A small script that runs those requests and exits non-zero on a mismatch is the next step |
| Tests | CI on push | **DONE as a file, never run** | `.github/workflows/ci.yml` |
| SEO | Page title, meta description, viewport | **DONE** | `src/bharatdata/api/render.py` |
| SEO | `noindex` on sample pages | **DONE**, deliberate: sample values must not be indexed as data | same |
| SEO | `sitemap.xml`, `robots.txt`, canonical URL, Open Graph and structured data | **PLANNED** | none exists. Add them only once pages carry **real** data; until then `noindex` is correct |
| Docs | README, architecture, deploy, API reference, local metrics | **DONE** | `README.md`, `docs/` |
| Docs | Interview pack, launch checklist, first-users plan | **DONE** (these documents) | `docs/INTERVIEW-QA.md`, this file, `docs/FIRST-USERS.md` |
| Security | Parameterised queries, escaped pages with strict CSP, closed-by-default admin route, CORS reasoned in code | **DONE** | `src/bharatdata/api/` |
| Security | `SECURITY.md` | **DONE** (file present since 26 Dec 2026) | `SECURITY.md` |
| Security | Dependency update automation, a written threat model | **PLANNED** | none exists |
| Contributing | `CONTRIBUTING.md` | **DONE** (file present since 26 Dec 2026) | `CONTRIBUTING.md` |
| Contributing | Issue templates, code of conduct | **PLANNED** | none exists |
| Licence | Code licence file | **DONE** (MIT; file dated 26 Dec 2026, pushed 29 Dec 2026) | `LICENSE` |
| Ops | Compose stack, Caddy, deploy and backup scripts, restore drill | **DONE as files**; backup and restore were run against a real Postgres with `docker` stubbed; never on a real host | `docs/deploy.md` |
| Ops | Uptime and fetch-failure alerts | **PLANNED** | the run log exists; nothing alerts on it |
| Data | Seed and demo scripts, labelled | **DONE** | `python -m bharatdata.seed` (SAMPLE), `scripts/demo_serve.py` (fixtures) |
| Admin and auth | One token-guarded read of the run log; **no** accounts, roles, login or audit log; **no** API keys | **DONE** as described; everything else PLANNED | `docs/api.md`, "Other routes" |
| Honesty | Every doc says what is implemented, planned and unverified | **DONE** here; keep it true as things change | `tests/test_docs.py` guards some of it |

## G. Target ladder (TARGETS, not claims)

**Ambition (TARGET, never a claim):** BharatData becomes a focused product with **real API consumers: developers who
build on it**, shown by public evidence, as a solo project, in a public repository, with users beyond one college and API or
hackathon proof. Today the count of real consumers is **zero**, because nothing is deployed.

Each rung says what must be true, **how it is measured**, and where the number would come from. The thresholds are suggestions;
**change them before launch, and write the date you set them**, so they cannot be moved afterwards to flatter a result.
A rung counts only with evidence you could show a stranger.

| Rung | What must be true | Evidence (source) | Suggested threshold (TARGET) |
|---|---|---|---|
| 0. Verifiable | CI green on GitHub, `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md` present | the repository page, Actions tab | all four. The three files exist (26 Dec 2026); CI has never run, so this rung is **not yet met** |
| 1. Reachable | Free-tier deploy answering with labelled SAMPLE data; smoke test passes; placeholders replaced honestly | the smoke test output, dated | smoke test fully green once; cold start measured |
| 2. Real | Key obtained, both resource ids `VERIFIED`, real fetch, golden tests from real shape | registry files, `fetch_runs`, the suite | 2 of 2 datasets with a real snapshot (`is_sample` false) |
| 3. Reliable | Scheduled runs succeed | `fetch_runs`: succeeded over expected, per dataset | a window you choose (for example 14 days) with a success rate you choose and publish |
| 4. First outsider | A person you did not ask personally makes API calls or opens an issue | request logs from the host (unique addresses outside your own), GitHub issues and forks | **TARGET: 1**, then 5 |
| 5. Builder | Someone ships something that uses the API (a notebook, an app, a dashboard) and tells you or links it | a link, a repository, an issue; with permission | **TARGET: 1**, then 3 |
| 6. Repeat | The same outsider calls again a week later | request logs | **TARGET: 3 repeat callers**; measuring this reliably needs API keys (PLANNED) or log analysis |
| 7. Proof | One public artifact that stands without you: a hackathon entry, a Kaggle notebook, a published write-up with a reproducible query | the link | **TARGET: 1** |
| 8. Pull | Dataset requests from strangers | GitHub issues labelled as requests | **TARGET: 3** |

What can be measured **today**, and what cannot: with no API keys and no analytics, "unique callers" can only be estimated
from the host's request logs (addresses are not people; many callers sit behind shared addresses), and `/health` polls and
your own tests are noise to be excluded. Page visits can be seen in Search Console only after pages are indexable, which
requires real data. GitHub's Insights give clones, visitors and referrers for the repository. Stars are not usage. If the
numbers will matter, build API keys first (PLANNED), because a key is the only honest count of consumers.

**Kill or continue.** Decide in advance, in writing, when you will stop pushing: after a fixed period with datasets actually
live, if fewer than your own rung 6 target repeat callers exist, the API bet is wrong and what remains (the pipeline, the cleaned
data, the write-ups) is portfolio value, not product value. Say so honestly in the follow-up.

## What was and was not verified

**Verified on 25 December 2026, on the development machine:** the full test suite (1169 passed, 0 failed, 0 skipped; 1153 before the new documents added 16 documentation checks); the
seed against a throwaway local Postgres; every response, status code and header quoted in [api.md](api.md) and in the smoke test
above, by running the real app against that seeded database (including the 429, the CORS preflight, the 422 and 400 bodies, a
page walk of 4 pages and 11 rows, and the CSV headers).

**Re-run on 31 December 2026, on the development machine:** the full test suite after the service index (`GET /`) and the OpenAPI
examples were added: 1192 passed, 0 failed, with `ruff check src tests scripts` clean. Same limits as above: real local Postgres, no
network, nothing deployed.

**Not verified:** anything on GitHub, Render, Neon, Upstash or the Oracle VM; the Docker image build; the JanParichay and API key
flow; any real data.gov.in response; the cold-start time; the rate limit's client address behind Render; the third-party
channel and directory rules mentioned in [FIRST-USERS.md](FIRST-USERS.md).
