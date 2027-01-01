# First users: channels and drafts

How to find the first real developers for BharatData, in what order, with **drafts only**. Nothing here has been posted,
submitted or sent. Read [LAUNCH-CHECKLIST.md](LAUNCH-CHECKLIST.md) first: this plan starts where that checklist's deploy
steps end.

> **Rules that override every draft below.**
>
> 1. **No claim that is not true on the day you post.** As of 25 December 2026 nothing is deployed, no real data.gov.in data
>    has been fetched, and BharatData has **zero users**. Do not write "live", "real-time", "used by", "trusted by", or any
>    number you have not read from a real source (`fetch_runs`, host logs, GitHub Insights).
> 2. **Sample data is always called sample.** A post that links a deployment serving sample rows must say so in the first
>    paragraph. A screenshot must show the SAMPLE DATA banner.
> 3. **Every `[bracket]` in a draft is a blank to fill with a real value or delete the sentence.** There are no placeholder
>    numbers in the drafts on purpose.
> 4. **Read each community's current rules before posting.** The rules of Reddit communities, Hacker News, directories and
>    awesome lists change and were **not checked** while writing this (no network access). Where a rule is mentioned below it
>    is a thing to check, not a fact.
> 5. Not a Government of India product, not endorsed by it: say it wherever you describe the data.

**Contents:** [Who the first users are](#who-the-first-users-are) · [What a first user needs in five minutes](#what-a-first-user-needs-in-five-minutes) ·
[Channels, in order](#channels-in-order) · [GitHub topics and repository page](#github-topics-and-repository-page) ·
[Drafts](#drafts) · [Reach, measure, learn](#reach-measure-learn)

## Who the first users are

Four kinds of people, from the product's own analysis. These are **hypotheses about who wants this**, not findings.

| Who | Wants | First hook |
|---|---|---|
| Developers building India apps (agri, weather, civic) | one consistent, documented JSON API | a working `curl` that returns clean rows with the licence handled |
| Students and Kaggle users | a clean CSV in one click | the CSV download with a header row and no cleaning needed |
| Journalists and researchers | what the dataset said *before* | the snapshot history (real once real data is flowing) |
| Small-organisation analysts | the same files, refreshed, in a sheet | the CSV link that always points at the latest version |

Start with developers. They can try it without help, they leave traces you can see (issues, forks, requests) and they are the
people the portfolio goal needs. **Beyond one college** means at least some of the first users must be people you do not know
from your own campus or network: count them separately from friends.

## What a first user needs in five minutes

Before sending anyone anywhere, make sure that a stranger can, with no account:

1. open the repository README and understand in two sentences what this is, and what status it is in (it already says);
2. copy one command and see clean rows: the `curl` for `rows` from [api.md](api.md);
3. see the licence, the source and the attribution **in the response itself**;
4. find where to ask a question or request a dataset (an issue; see the checklist);
5. tell, immediately, whether they are looking at sample or real data.

If item 5 is "sample", the honest ask is for **feedback on the API shape**, not for adoption. Adoption is for after real data.

## Channels, in order

Order matters: warm and cheap first, loud and one-shot last. "Needs" refers to the rungs in the
[target ladder](LAUNCH-CHECKLIST.md#g-target-ladder-targets-not-claims).

| # | Channel | Why it fits | Needs | What to post | Check first (unverified) |
|---|---|---|---|---|---|
| 1 | **GitHub itself:** topics, description, a clear README, a pinned issue "Which dataset should be next?" | people searching for open Indian data or a FastAPI/DuckDB example land here; costs nothing | rung 0 | the repository, tidy | topic spelling and the repository's current topic limits |
| 2 | **Build in public on LinkedIn and X** (the owner's existing audience) | warm audience, honest progress posts compound; useful for hiring signal, not for API users on their own | rung 1 | progress with a real artifact each time: a golden test, a failure mode, a chart you actually produced | nothing; keep every number sourced |
| 3 | **Indian open-data and civic-tech communities** (for example the DataMeet community, if still active) | these are exactly the people who already fight with this data | rung 1 for feedback, rung 2 for adoption | a short, respectful introduction and a question, not an announcement | whether the community exists as you remember, where it is active, and its self-promotion rules |
| 4 | **Developer communities** (for example r/developersIndia, Indian developer Discord and Telegram groups, dev.to) | developers who build for India | rung 2 | a write-up that is useful without clicking: how the cleaning works, what was ugly in the data | each place's self-promotion and "show your project" rules and flair requirements |
| 5 | **Hacker News "Show HN"** | one shot; rewards a crisp, working thing | rung 3 or later | only when a stranger can try it in a minute and data is real | the current Show HN guidelines (it must be something people can try, not a landing page) |
| 6 | **API directories and awesome lists** (for example the public-apis GitHub list, other free API lists, Postman's public network) | people browsing for free APIs by category | rung 3 | a one-line entry with the right fields | the current contribution rules: usually a working HTTPS API, a link to docs, and category or auth fields; **do not submit while only sample data is served** |
| 7 | **Kaggle** (a dataset plus a notebook that uses the API) | students and analysts; a notebook is a proof artifact | rung 2 and the licence check | one cleaned dataset with the attribution text in the description and a notebook that reproduces a chart | Kaggle's current licence fields; GODL attribution must be in the description |
| 8 | **Hackathons and other colleges' clubs** | the fastest route to users beyond one college and to "API/hackathon proof" | rung 2 | offer the API as a data source; be the person in the channel who answers questions | each event's rules on external APIs; whether data sources are allowed |
| 9 | **Direct messages to individuals** who publicly complained about this exact data | highest conversion, scales to ten people | rung 2 | a short personal note with one working example for their case | whether it is welcome; never mass-send |

Sequence suggestion: 1, then 2 and 3 for **feedback** while sample-only (rung 1); do 4 to 9 only after real data (rung 2) and
a week of successful runs (rung 3).

## GitHub topics and repository page

Suggested topics (check the exact current limit and spelling rules in GitHub's settings):
`open-data`, `india`, `government-data`, `data-gov-in`, `godl`, `fastapi`, `duckdb`, `parquet`, `data-cleaning`, `etl`, `rest-api`,
`celery`, `postgresql`.

Suggested description (one line, true today): *Cleaned and versioned Government of India open data (data.gov.in) as a free
JSON API. Pipeline tested on fixtures; real data pending API key. Not a Government of India product.*

Also: pin an issue titled "Which dataset should be next?"; keep the README status block honest. The licence, security and
contributing files already exist (dated 26 Dec 2026); confirm the licence shows in the repository sidebar.

## Drafts

All drafts are **unsent, with blanks**. Edit them into your own voice; people notice a template.

### Draft 1: feedback post while only sample data is served (rung 1 earliest)

Use on LinkedIn, X or a community that welcomes work-in-progress. The ask is feedback, not users.

> Building in public: **BharatData**, an attempt to clean India's open government data once and serve it through a free API.
>
> What it is today, honestly: a pipeline that fetches, stores raw responses byte for byte, cleans with written-down rules and
> publishes a new version only when the data actually changed. **It has only run on test fixtures and clearly labelled sample
> rows. I do not have my data.gov.in API key yet, so there is no real data in it.** Not a Government of India product.
>
> It starts with two datasets: daily mandi prices and real-time air quality. The part I'm most unsure about is the API shape:
> `[link to docs/api.md in the repository]`.
>
> If you've ever fought data.gov.in: which dataset would you want cleaned next, and what did the raw data do to you?
> Repository: `[link]`

### Draft 2: "Show HN" (only at rung 3 or later; do not use with sample data)

> **Title:** Show HN: BharatData, data.gov.in cleaned and versioned, as a free JSON API
>
> **Text:** data.gov.in publishes thousands of datasets, but each is its own resource with its own quirks: strings for numbers,
> several date formats, states spelled several ways, and no history because the portal overwrites. BharatData fetches
> `[N]` datasets (`[list them]`), stores every response byte for byte with a SHA-256, cleans with tested rules, and makes a new
> version only when the cleaned data changed. Every response carries source, GODL licence and attribution as fields.
>
> `[one curl command a stranger can run]`
>
> Honest limits: `[what is unverified today]`; free hosting, so the first request may be slow; row order is arbitrary;
> not a Government of India product. Code: `[repository]`. I'd like to know which datasets you'd want next.

### Draft 3: LinkedIn, after real data (rung 2)

> A story about one dirty column. Daily mandi prices on data.gov.in arrive as `[describe what you actually saw in the real
> response]`. Here is what BharatData does with it, and what it refuses to do: `[never turns a missing price into 0; never
> corrects a misspelt state to a guess]`. Every change is recorded in a fix list that is itself audited against the data.
> `[chart or screenshot of a real result]`
>
> Free API, no signup: `[link]`. `[N]` datasets so far; the most recent snapshot changed `[date from the API]`. Not a
> Government of India product; data under GODL, attribution in every response.

### Draft 4: X / Twitter thread outline (each point must be backed by something you can show)

1. The problem, in one concrete example from the real data. `[screenshot of the raw field]`
2. The rule: raw zone immutable, why. `[link to the architecture section]`
3. The rule: a new version only if the data changed. `[a real response from the snapshots endpoint]`
4. The rule: never guess. `[a real flagged row]`
5. What is not done yet, named plainly (no API keys, free tier sleeps).
6. The ask: which dataset next? `[link]`

### Draft 5: dev.to or personal blog outline

Title idea: *What I learned cleaning India's open data without ever guessing.* Sections: the portal's pain (only what you
saw); the immutable raw zone; hashing cleaned data so versions mean something (A, B, A is three snapshots); the audited fix list;
testing with a real Postgres and no network; a failure I hit `[real one]`; what is still unverified. Every code block must run.

### Draft 6: API directory or awesome-list entry (rung 3 or later)

> **BharatData**: cleaned, versioned Government of India open data (mandi prices, air quality `[and others you actually serve]`).
> Free, no key. Docs: `[docs URL]`. Auth: none. HTTPS: `[yes once deployed]`. CORS: yes (any origin, read-only).
> Licence of the data: GODL-India. Not a Government of India product.

Use the list's own column format and wording rules.

### Draft 7: Kaggle dataset description (real data only)

> Cleaned daily mandi prices from the OGD Platform India (data.gov.in), `[date range actually covered]`. Source: Directorate of
> Marketing and Inspection (Agmarknet), Ministry of Agriculture and Farmers Welfare, Government of India, under the Government
> Open Data License – India (GODL). Cleaned and republished by BharatData, which is not a Government of India product and is
> not endorsed by it. What was changed: `[the real fix counts]`. API and version history: `[link]`.

Copy the attribution from the API's `attribution` field rather than retyping it.

### Draft 8: a short personal message (one real person, one real reason)

> Hi `[name]`, I saw your `[post/issue/question]` about `[the exact problem with data.gov.in]`. I'm building a small free API that
> cleans `[that dataset]` and keeps history. `[It serves real data / It currently serves labelled sample data only]`. Here's the
> one request that would answer your question: `[curl]`. If it doesn't fit, I'd be glad to know why.

### Draft 9: hackathon or club announcement

> If your project needs Indian open data (mandi prices, air quality), there's a free JSON API with clean types and the licence
> attribution included: `[docs link]`. No key needed. I'm `[name]` and I'll answer questions in `[channel]`.
> Status: `[real / sample only]`.

## Reach, measure, learn

For every post, record **before** you post: the date, the channel, the rung you are at, what you claimed, and what the
claim rests on. After a week, record the real numbers from real sources. Template (blank on purpose):

| Date | Channel | Rung | Claim made | Source of the claim | After one week: what came back (issues, forks, request-log callers, replies) | What to change |
|---|---|---|---|---|---|---|
| | | | | | | |

How to read results honestly:

* A **stranger's issue or request** is worth more than any number of views or stars.
* "Unique callers" from host logs are addresses, not people; exclude health checks, your own testing and crawlers.
* Repeat callers a week later are the metric that matters; without API keys it is an estimate (keys are planned).
* Keep a list of **dataset requests**; they decide what to build after the first two datasets.
* If nothing comes back after the planned effort, write that down plainly and decide using the stop rule in the checklist.
  Do not move the target afterwards.

**TARGET (not a claim):** real developers building on the API, with public evidence, and a first proof that stands without you
(a hackathon entry or a notebook someone else wrote). The ladder with measurable rungs is in the
[target ladder](LAUNCH-CHECKLIST.md#g-target-ladder-targets-not-claims); today every rung beyond rung 0 is unreached.
