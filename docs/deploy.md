# Deploying BharatData to an Oracle Cloud free-tier VM

One small VM runs the whole stack with Docker Compose: Caddy (the only public door, automatic HTTPS), the API, the
ingest worker, the scheduler (beat), Postgres and Redis. This guide takes you from an empty VM to a running stack,
shows how updates ship, and how to back up and restore it.

> **Looking for the free hosted path (Render + Neon + Upstash)?** That is a different, smaller deployment with its own
> limits (no ingest worker, no scheduler, sample data only): see
> [Free-tier deploy](../README.md#free-tier-deploy-render--neon--upstash) in the README. This guide is the Oracle VM path.

> **Read this first.** Nothing in this guide has been run against a real VM, a real Docker host or GitHub Actions.
> The configuration is covered by tests that read the files, and the shell scripts were run under stubs (see
> [What has and has not been verified](#what-has-and-has-not-been-verified)). The first real `docker compose up` is
> the real test: expect to fix something. Section [Troubleshooting](#troubleshooting) lists the likely suspects.

**Contents:** [What you are deploying](#what-you-are-deploying) ·
[Steps only the repository owner can do](#steps-only-the-repository-owner-can-do) ·
[1. Prepare the VM](#1-prepare-the-vm) · [2. Get the code](#2-get-the-code) · [3. Create `.env`](#3-create-env) ·
[4. Start the stack](#4-start-the-stack) · [5. HTTPS with a real domain](#5-https-with-a-real-domain) ·
[6. Shipping updates](#6-shipping-updates) · [7. Backups and restore](#7-backups-and-restore) ·
[Operating it](#operating-it) · [Troubleshooting](#troubleshooting) ·
[What has and has not been verified](#what-has-and-has-not-been-verified)

## What you are deploying

| Service | Role | Reachable from the internet? |
|---|---|---|
| `caddy` | TLS and routing: `/api/*` goes to the API with the `/api` prefix stripped | **yes**, ports 80 and 443 (the only published ports) |
| `api` | FastAPI: the public read API, dataset pages, the token-guarded admin endpoint | no, only through Caddy |
| `ingest` | Celery worker: fetch, raw zone, clean, snapshot | no |
| `beat` | Celery Beat: fires one fetch task per dataset, on the cron in its registry file. **Run exactly one**: two would double-fire every fetch | no |
| `postgres` | catalogue, run log, snapshot metadata, users and API keys | no |
| `redis` | task queue, and the API's rate-limit counters | no |

Data lives in named Docker volumes (Compose prefixes each with the project name, so `docker volume ls` shows
`bharatdata_raw_data` and so on):

| Volume | Mounted at | What it holds | Replaceable? |
|---|---|---|---|
| `pg_data` | postgres | the database | no: back it up |
| `raw_data` | `ingest`: `/data/raw` | every fetch, byte for byte, never modified | **no**: the source may overwrite its own data. Back it up |
| `clean_data` | `ingest`: `/data/clean`, `api`: `/data/clean` (read-only) | Parquet snapshots, one file per version | re-creatable from raw, but old versions are history: back it up |
| `beat_data` | `beat` | the scheduler's last-run state | yes |
| `redis_data`, `caddy_data`, `caddy_config` | | queue state, issued certificates | yes (certificates are re-issued, subject to Let's Encrypt rate limits) |

**What a deployment serves today.** The API and the dataset pages work, but there is no data behind them yet: there is
no data.gov.in API key and the registry's resource ids are unverified, so every scheduled fetch ends as a visible
`failed` run ("not fetchable") and the two published datasets answer with an empty result ("No data yet"). That is
deliberate: nothing is invented. The public API has no API keys; it has one generous per-client rate limit (120 requests
a minute by default, counted in Redis, see the table below) and answers `429` past it.

## Steps only the repository owner can do

These need an account, a payment method, a credential or admin rights that cannot be handed over. Everything else
in this guide can be done by anyone with SSH access to the VM.

| # | Step | Why only the owner | What you need afterwards |
|---|---|---|---|
| 1 | **Create the Oracle Cloud account and the VM.** Compute instance, Ubuntu 24.04, an Always Free shape (the Ampere A1 shape if capacity allows; the AMD micro shape has only 1 GB of RAM, too little for this stack), a public IPv4 address, your SSH public key. Then, in the VM's network (security list or network security group), add ingress rules for TCP 80, TCP 443 and UDP 443 from `0.0.0.0/0`. | identity, payment verification, console access | the VM's **public IP** and SSH access as `ubuntu` |
| 2 | **Register a domain and point it at the VM.** An `A` record (and `AAAA` if you use IPv6) for the name you will serve, for example `data.example.org`, pointing at the public IP. | owns the domain and its DNS | `dig +short data.example.org` prints the VM's IP |
| 3 | **Create the GitHub secrets** the deploy workflow reads (table below) in *Settings > Secrets and variables > Actions*. | repository admin rights | the four secrets exist |
| 4 | **Get a data.gov.in API key** (free: log in at data.gov.in, *My Account*), put it in `.env` on the VM, and **verify each dataset's resource id** in `registry/*.yaml` against the portal. | needs the owner's portal login | `DATA_GOV_IN_API_KEY` set; `resource_id_status: VERIFIED` where confirmed |
| 5 | **Generate the secrets in `.env`** (database password, admin token) and keep a copy in a password manager. | they must not be known to anyone else, and they are needed to restore | `.env` on the VM, a copy off the VM |
| 6 | **Create the off-site backup destination** (a second bucket or storage account) and its credentials. | account and credentials | a remote you can `rclone copy` to |
| 7 | *If the repository is private:* add a **read-only deploy key** to it so the VM can `git pull`. | repository admin rights | the VM can `git clone` the repository |

### The GitHub secrets

Only these four **names** appear in the repository ([`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml));
their values never do.

| Secret | What to put in it | How to produce it |
|---|---|---|
| `DEPLOY_HOST` | the VM's public IP or DNS name | from step 1 |
| `DEPLOY_USER` | the SSH login, `ubuntu` on Oracle's Ubuntu image | from step 1 |
| `DEPLOY_SSH_KEY` | the **private** half of a key made only for deploying | `ssh-keygen -t ed25519 -N "" -C bharatdata-deploy -f deploy_key` on your laptop; append `deploy_key.pub` to `~/.ssh/authorized_keys` on the VM; paste the whole content of `deploy_key` (including the `BEGIN`/`END` lines) into the secret; then delete both local files |
| `DEPLOY_KNOWN_HOSTS` | the VM's SSH **host key** line(s), so the connection is verified instead of trusted on first use | `ssh-keyscan -t ed25519 <host>` from your own machine, then **check the fingerprint against the VM itself** (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on the VM) before pasting the line |

Optional, not a secret: a repository **variable** `DEPLOY_PATH` (the *Variables* tab) if the checkout on the VM is
not `~/bharatdata`.

## 1. Prepare the VM

SSH in (`ssh -i <your-key> ubuntu@<public-ip>`) and run the following.

**Update the system and make sure a failed build cannot run out of memory** (a 2 GB swap file is cheap insurance):

```bash
sudo apt-get update && sudo apt-get -y upgrade
sudo apt-get install -y git curl ca-certificates
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

**Install Docker Engine and the Compose plugin** from Docker's own apt repository. These are Docker's published
instructions for Ubuntu as they stood when this was written; if they have changed, follow
<https://docs.docker.com/engine/install/ubuntu/> instead.

```bash
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "${UBUNTU_CODENAME:-$VERSION_CODENAME}") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"      # then log out and back in so the group applies
docker compose version               # after logging back in
```

**Open ports 80 and 443 on the VM itself.** Oracle's Ubuntu images ship host firewall rules that allow only SSH,
in addition to the cloud-side rules from owner step 1. Docker-published ports often bypass those host rules, so you
may find the site reachable without this; the rules are harmless either way:

```bash
sudo iptables -I INPUT 1 -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT 1 -p tcp --dport 443 -j ACCEPT
sudo iptables -I INPUT 1 -p udp --dport 443 -j ACCEPT
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent   # saves the rules across reboots
```

Keep SSH key-only (Oracle's default) and consider `sudo apt-get install -y unattended-upgrades` for security updates.

## 2. Get the code

```bash
git clone https://github.com/DevK-26/bharatdata.git ~/bharatdata
cd ~/bharatdata
```

(A private repository needs the deploy key from owner step 7: clone with the SSH URL instead.) Every `docker compose`
command below is run from this directory.

## 3. Create `.env`

```bash
cp .env.example .env
chmod 600 .env
```

`.env` holds secrets. It is listed in `.gitignore` (so `git add` skips it) and in `.dockerignore` (so it never enters
an image). **Never commit it, never paste it into an issue or a chat.** Docker Compose reads it for `${...}`
substitution in `docker-compose.yml`; it is not copied wholesale into the containers.

| Variable | Read by | Required? | What it is |
|---|---|---|---|
| `POSTGRES_PASSWORD` | compose (postgres, api, ingest) | **yes**: Compose refuses to start without it | The database password. Use URL-safe characters only, because Compose splices it into the connection URL (no `@ : / ? # %`): `openssl rand -hex 24`. It is applied **only when the database volume is first created**; changing it in `.env` later does not change the database (use `ALTER USER`) |
| `POSTGRES_USER` | compose | no (default `bharatdata`) | The database role |
| `POSTGRES_DB` | compose | no (default `bharatdata`) | The database name |
| `DOMAIN` | compose, then Caddy | no (default `:80`) | `:80` serves plain HTTP on the VM's IP (fine for a first smoke test). A hostname such as `data.example.org` turns on automatic HTTPS, see [section 5](#5-https-with-a-real-domain) |
| `DATA_GOV_IN_API_KEY` | ingest | needed for real data | Your personal data.gov.in key (owner step 4). Blank: every fetch fails with a clear message in the run log. The public sample key returns at most 10 records and is not enough |
| `BHARATDATA_ADMIN_TOKEN` | api | no | Guards `GET /api/admin/fetch-runs`, sent as the `X-Admin-Token` header. Blank: the admin endpoint answers 503 (closed). Generate: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Keep it long and random: it is the only thing between the internet and the run log |
| `BHARATDATA_RAW_DIR`, `BHARATDATA_CLEAN_DIR` | ingest (both), api (clean only) | no | Where the raw and clean zones live inside the containers: the mount points of the `raw_data` and `clean_data` volumes (`/data/raw`, `/data/clean`). Compose and the Dockerfile already set them; leave them alone |
| `BHARATDATA_RATE_LIMIT_PER_MINUTE`, `BHARATDATA_TRUSTED_PROXY_HOPS`, `BHARATDATA_CORS_ORIGINS`, `BHARATDATA_DB_CONNECT_TIMEOUT` | api | no | Tuning, all optional. Requests per minute per client (default 120; `0` turns the limit off). How many proxies sit in front of the API: Compose sets `1` because Caddy appends the real client address to `X-Forwarded-For`; with `0` every visitor would share Caddy's address and one bucket. Browser origins allowed to read the API (default any: it is public and read-only, and credentials are never allowed). Seconds to wait for Postgres (default 10) |
| `BHARATDATA_REGISTRY_DIR` | api, ingest, beat | no | Where the registry YAML files are read from. The image carries them at `./registry`; do not set this |
| `DATABASE_URL`, `REDIS_URL` | *not read by Compose* | no | Compose builds these itself from the variables above. The lines in `.env.example` are for running the Python code outside Docker |


## 4. Start the stack

```bash
docker compose up -d --build        # the first build downloads and installs everything: allow several minutes
docker compose ps                   # postgres and api show "healthy" once ready
docker compose logs --tail=50 api
curl -fsS http://localhost/api/health     # with DOMAIN=:80
```

Fill the catalogue table once (a fetch run does it too, but this makes `GET /api/v1/datasets` complete at once):

```bash
docker compose run --rm ingest python -m bharatdata.sync_registry
```

What is reachable (with `DOMAIN=:80`, from your own machine, `<host>` = the VM's IP):

| URL | Answers |
|---|---|
| `http://<host>/api/health` | liveness plus the state of Postgres and Redis (always HTTP 200; read `status` in the body) |
| `http://<host>/api/v1/datasets` and `.../v1/datasets/<slug>[/rows]` | the public JSON API |
| `http://<host>/api/datasets/<slug>` and `.../<slug>.csv` | the server-rendered dataset page and CSV |
| `http://<host>/api/docs` | the interactive API documentation |
| `http://<host>/` | a one-line notice that the website is not built yet |

Check that failures are visible, which they will be until fetching is set up:

```bash
curl -s -H "X-Admin-Token: <your token>" "http://<host>/api/admin/fetch-runs?status=failed"
```

Run one fetch by hand (once the key and a verified resource id exist) to see it end to end:

```bash
docker compose run --rm ingest python -c \
  "from bharatdata.ingest.worker import fetch_dataset_task as t; print(t('daily-mandi-prices-agmarknet'))"
```

## 5. HTTPS with a real domain

1. Owner step 2 done: `dig +short data.example.org` prints the VM's public IP (propagation can take minutes to hours).
2. Ports 80 and 443 reach the VM from the internet (owner step 1 plus section 1 above).
3. In `.env` set `DOMAIN=data.example.org` (just the host name: no `https://`, no path).
4. `docker compose up -d` (Caddy is recreated with the new name).
5. Watch Caddy get its certificate: `docker compose logs -f caddy`. It uses the Let's Encrypt HTTP challenge, so it
   needs the name to resolve to this VM and port 80 to be open. When done,
   `curl -fsS https://data.example.org/api/health` works from outside, and plain `http://` redirects to `https://`.

Caddy keeps its certificates in the `caddy_data` volume. Do not delete that volume repeatedly while experimenting:
Let's Encrypt limits how often certificates can be issued for one name.

## 6. Shipping updates

### From GitHub Actions (the normal way)

The workflow [`deploy.yml`](../.github/workflows/deploy.yml) is **manual**: *Actions > Deploy > Run workflow*, on the
default branch. It never runs by itself on a push. It does this, in order:

1. **preflight**: refuses a branch other than the default one, and refuses to continue unless all four secrets are
   set (it names the missing ones, never their values). With no secrets configured it stops here, before any test
   time is spent and before any SSH connection is attempted.
2. **tests**: the same lint and test run as [`ci.yml`](../.github/workflows/ci.yml), on Python 3.12 and 3.13.
3. **deploy**: connects over SSH with `StrictHostKeyChecking=yes` against the pinned host key and pipes
   [`deploy/scripts/deploy.sh`](../deploy/scripts/deploy.sh) from the **tested commit** to the VM. That script
   fast-forwards the checkout to exactly that commit (it refuses to move the VM backwards or to merge), validates
   the compose configuration, runs `docker compose up -d --build --remove-orphans`, waits up to three minutes for the
   `api` container to be healthy, and prints the last log lines if it is not.

Deploying causes a short interruption while containers are recreated. If a fetch is running at that moment it is
killed and leaves a `running` row in the run log (nothing cleans those up yet).

### By hand

```bash
cd ~/bharatdata
git fetch origin && bash deploy/scripts/deploy.sh "$(git rev-parse origin/main)"
```

### Rolling back

`deploy.sh` refuses to go backwards on purpose. To roll back, check out the old commit and rebuild:

```bash
cd ~/bharatdata
git checkout <older-full-sha>
docker compose up -d --build
# later, to resume the normal flow:  git checkout main
```

### What an update does *not* handle

* **Database schema changes.** `db/schema.sql` runs only when the database volume is first created. There is no
  migration tool: a release that changes the schema needs the change applied by hand (`docker compose exec postgres
  psql ...`) before or right after it is deployed.
* **Registry changes** are picked up on deploy (the registry ships inside the image); the API notices edits without a restart.

## 7. Backups and restore

What to protect, and in which order:

| What | How | Why |
|---|---|---|
| Postgres | `pg_dump` custom format | catalogue, run log, snapshot metadata, users and API keys |
| `raw_data` | tar archive | the immutable fetch history: irreplaceable if the source overwrites its data |
| `clean_data` | tar archive | the Parquet snapshots, i.e. every published version |
| `.env` | a password manager, **not** next to the data | needed to restore; holds the secrets |

Not worth backing up: Redis (a queue), Caddy's certificates (re-issued), `beat_data` (re-created).

### The nightly job

[`deploy/scripts/backup.sh`](../deploy/scripts/backup.sh) writes `postgres-<UTC stamp>.dump`,
`raw-<stamp>.tar.gz` and `clean-<stamp>.tar.gz` into `~/backups/bharatdata`, and deletes backups older than 14 days
(`KEEP_DAYS=30` changes that). It dumps **the database first and the files after**: a snapshot row is committed only
after its Parquet file exists, and files are never deleted, so every row in the dump has its file in the archive.
Each file is written under a `.partial` name, read back (`pg_restore --list`, `tar -t`) and only then renamed, so a
failed run never leaves something that looks like a good backup, and it deletes old backups only after the new
ones exist. A fetch running during the backup can leave one partial file in the raw archive; the next night's is complete.

```bash
mkdir -p ~/backups/bharatdata
crontab -e        # then add this line (02:15 server time; Oracle's Ubuntu image runs on UTC):
15 2 * * * /home/ubuntu/bharatdata/deploy/scripts/backup.sh >> /home/ubuntu/backups/backup.log 2>&1
```

Run it once by hand first (`deploy/scripts/backup.sh`) and look at the three files. It needs the stack to be running.

### Off-site copy (owner steps 6)

The VM's own disk is not a backup. Copy the directory somewhere else after each run, for example with
[rclone](https://rclone.org/) configured for your bucket (`rclone config`, once), as a second cron line:

```
45 2 * * * rclone copy /home/ubuntu/backups/bharatdata remote:bharatdata-backups --max-age 36h >> /home/ubuntu/backups/rclone.log 2>&1
```

The raw zone is archived in full every night, which is fine while the data is small. When it grows to several
gigabytes, move to an incremental tool (restic, borg) instead.

### Check a backup without touching production (do this once, then every few months)

A backup you have never restored is a hope. This restores the latest dump into a scratch database, looks at it, and
drops it again:

```bash
cd ~/bharatdata
DUMP=$(ls -t ~/backups/bharatdata/postgres-*.dump | head -1)
docker compose exec -T postgres sh -c 'createdb -U "$POSTGRES_USER" restore_test'
docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d restore_test --no-owner --single-transaction' < "$DUMP"
docker compose exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d restore_test -c "SELECT count(*) FROM snapshots"'
docker compose exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" restore_test'
```

### Restore after losing the VM (or the volumes)

1. Do sections 1 to 3 on the new VM: Docker, the code, and `.env` (from your password manager; use the **same**
   `POSTGRES_USER`, `POSTGRES_DB` and `POSTGRES_PASSWORD`).
2. Copy the newest `postgres-*.dump`, `raw-*.tar.gz` and `clean-*.tar.gz` from the off-site copy to `~/backups/bharatdata`.
3. Start only the database. On an empty volume it creates the schema by itself:

   ```bash
   cd ~/bharatdata
   docker compose up -d postgres
   docker compose ps                    # wait until postgres is healthy
   ```
4. Restore the dump over it, all or nothing:

   ```bash
   docker compose exec -T postgres sh -c \
     'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --single-transaction' \
     < ~/backups/bharatdata/postgres-<stamp>.dump
   ```
5. Restore the two data zones into their (empty) volumes:

   ```bash
   docker compose run --rm --no-deps -T ingest sh -c 'tar -xzf - -C /data/raw'   < ~/backups/bharatdata/raw-<stamp>.tar.gz
   docker compose run --rm --no-deps -T ingest sh -c 'tar -xzf - -C /data/clean' < ~/backups/bharatdata/clean-<stamp>.tar.gz
   ```
6. `docker compose up -d --build`, then check: `curl -fsS https://<domain>/api/health`, that
   `/api/v1/datasets/<slug>/rows` returns rows, and that `/api/admin/fetch-runs` shows the old history.

To restore onto a **running** stack instead, first `docker compose stop api ingest beat`.

## Operating it

```bash
docker compose ps                                  # what is running, and healthy or not
docker compose logs -f --tail=100 ingest           # follow a service (api, ingest, beat, caddy, postgres, redis)
docker compose restart ingest                      # restart one service
docker compose up -d --build                       # apply a changed .env or new code
docker system df ; docker volume ls                # disk use and volumes
```

Where to look when data is missing or stale: the run log, `GET /api/admin/fetch-runs?status=failed` (every failure
has its error text, prefixed with the stage that failed: `cleaning failed:`, `snapshot failed:`), then
`docker compose logs ingest`. Each dataset response also carries `last_checked_at` (the last fully successful run)
next to the time its data last changed.

## Troubleshooting

| Symptom | Likely cause and what to do |
|---|---|
| The site times out from outside, SSH works | The cloud-side ingress rules for 80/443 (owner step 1) or the host firewall (section 1). Test from the VM first: `curl -I http://localhost` |
| `docker: permission denied` | You did not log out and back in after `usermod -aG docker` |
| `docker compose` stops with `set POSTGRES_PASSWORD in .env` | `.env` is missing or does not define it |
| The image build fails while installing a Python package | Most likely no prebuilt wheel for the VM's CPU (the slim image has no compiler). The error names the package. Try the other CPU architecture (AMD x86-64), or add build tools to the `Dockerfile`. **Not checked: wheel availability on ARM (Ampere) was never tested** |
| Caddy gets no certificate | `dig +short <domain>` must print this VM's IP, ports 80 and 443 must be reachable from outside, `DOMAIN` must be only the host name. `docker compose logs caddy` says which |
| `PermissionError` under `/data/clean` or `/data/raw` in the ingest log, or `snapshot failed:` in the run log | The volume was created owned by root. Fix once: `docker compose run --rm --user root ingest chown -R bharat /data/raw /data/clean`, then restart |
| The API answers `503 ... temporarily unavailable` | The database is down or a snapshot file cannot be read; the real reason is in `docker compose logs api` (the response never contains it) |
| `/api/admin/fetch-runs` answers 503 | `BHARATDATA_ADMIN_TOKEN` is blank in `.env` (deliberate: the endpoint is closed until you set one) |
| `deploy.yml` fails in *preflight* | A secret is missing or you ran it on a non-default branch; the log names which |
| `deploy.yml` fails with `Host key verification failed` | `DEPLOY_KNOWN_HOSTS` does not match the VM (re-run `ssh-keyscan`, check the fingerprint, update the secret) |
| `deploy.sh` says `refusing to deploy: the checkout is at ...` | The VM is already ahead of the commit you asked for, or has local edits in the way. Look at `git status` and `git log` on the VM |

## What has and has not been verified

**Verified (by tests in this repository, and by runs on the machine this was written on):**

* `docker-compose.yml`, the `Dockerfile` and `.env.example` agree with each other and with the environment variables
  the code reads, including the shared clean-zone volume and its read-only mount in the API. These are tests that
  read the files, not runs.
* `deploy.yml` and `ci.yml`: structure (triggers, job order, pinned actions, secrets only through `env:`), and the
  secret and branch gates and the SSH step were executed under bash with a stub `ssh`: with any secret missing the
  step stops before connecting, hostile values are refused, and the key is removed afterwards.
* `deploy/scripts/deploy.sh` and `backup.sh` were run under bash with stub `git` and `docker`: step order, every
  stopping condition, retention, file modes.
* The backup and restore commands were run against a real PostgreSQL 16.2 seeded by the real pipeline: `backup.sh`
  produced the dump and archives; the scratch-database check and the full restore reproduced every table row for row,
  the restored zones matched the originals byte for byte, and the API served the restored data with byte-identical
  responses on seven endpoints. Only the `docker` commands were stand-ins.
* The `--root-path /api` setting: against a local `uvicorn`, `/docs` asks for `/api/openapi.json` with it and
  `/openapi.json` without, and `/health` is unaffected.

**Not verified: only a real VM or GitHub can show these:**

* Any `docker` or `docker compose` command, image builds (especially on ARM), the first `up`, volume ownership on a
  fresh named volume, container health checks.
* Caddy: the `Caddyfile` was never loaded; certificate issuance; HTTP to HTTPS redirects.
* Oracle Cloud: the console steps, capacity of the free shapes, the network rules.
* GitHub Actions: neither workflow has run. GitHub's expression syntax, the Postgres service container, and
  installing the dependencies on Python 3.13 are untested. The SSH deploy against a real host.
* `backup.sh` through a real `docker compose exec`, cron, and the off-site copy.
