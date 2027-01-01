# Security Policy

## Project status

BharatData is **pre-release**: it has not been deployed, and no call to data.gov.in has ever been made (see the status
block in [README.md](README.md#status-read-this-first)). There are no supported release versions yet; fixes go to the
default branch.

The public API is read-only: no write routes, no cookies, no sessions and no user accounts. The one privileged route is
the operator's `GET /admin/fetch-runs`, guarded by a single shared token.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem.

- Use GitHub's private vulnerability reporting: the repository's **Security** tab, then **Report a vulnerability**
  (`[TODO: confirm this is enabled in the repository settings after publishing]`).
- Include what you found, steps to reproduce, and the impact you expect. Please do not include real credentials,
  tokens or other people's data in a report.

Reports are acknowledged as maintainer time allows. There is no formal SLA.

## Known gaps (already documented, no need to report)

- **No authentication beyond one shared admin token**, and no audit log. The admin route answers `503` unless
  `BHARATDATA_ADMIN_TOKEN` is set, compares the token in constant time, and is not reachable from a browser page
  (CORS allows only `GET`/`HEAD` with no custom headers).
- **The rate limit is only as good as its deployment.** It counts in the API process unless Redis is configured, so on
  a free-tier single instance it is not shared between instances and resets on restart. Client identity depends on
  `BHARATDATA_TRUSTED_PROXY_HOPS` matching the real number of proxies in front of the API; the `X-Forwarded-For` layout
  behind Render has **not been verified**. See [docs/api.md](docs/api.md#rate-limits) and the README's "Rate limit
  and CORS" section.
- **The interactive API docs page (`/docs`) loads its scripts from a CDN.** The dataset pages themselves are
  server-rendered with no scripts.
- **No threat model, no dependency audit and no automated dependency updates** are in the repository yet. Dependencies
  are version-bounded in `pyproject.toml` and `requirements.txt`.
- **Nothing has run on Render, Neon, Upstash or a Docker host.** [docs/deploy.md](docs/deploy.md) lists exactly what
  was and was not verified. The tests use an in-process fake of Redis and a throwaway local Postgres.

## What the code does to limit harm

- Column names in queries come only from the registry schema, and values are bound parameters: no user text becomes SQL.
- Dataset pages escape every value (rows come from untrusted government feeds) and send a strict
  Content-Security-Policy with no scripts.
- Database or snapshot failures answer a fixed `503` sentence; the real cause goes to the server log, never to the caller.
- CORS never allows credentials.
- Secrets are read from environment variables only. `.env` is git-ignored and `.env.example` holds no secret values.
- The raw zone is immutable and every fetch is stored with its SHA-256, so a changed source is detectable.

## If you deploy this

Set `BHARATDATA_ADMIN_TOKEN` to a long random value (`python -c "import secrets; print(secrets.token_urlsafe(32))"`)
or leave it blank to keep the admin route off. Never commit `.env`, a data.gov.in API key, a database URL with a
password or the admin token, and rotate any that were exposed. The Render, Neon and Upstash secrets belong in the
provider dashboards or GitHub Actions secrets, never in a file.
