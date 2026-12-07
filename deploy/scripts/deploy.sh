#!/usr/bin/env bash
# Deploy one commit of BharatData on the VM, then wait until the API container reports healthy.
#
#   bash deploy/scripts/deploy.sh <full 40-hex commit sha> [<checkout dir>]
#
# <checkout dir> is where the repository is cloned on the VM; a relative path is relative to the SSH user's
# home, and the default is `bharatdata`. The script is run by .github/workflows/deploy.yml over SSH (piped to
# `bash -s`, so what runs is always the copy from the commit that passed the tests) and can be run by hand.
#
# It stops, with a non-zero exit and nothing half-applied that a re-run could not finish, when:
#   * the argument is not a full commit id;
#   * the checkout cannot be fast-forwarded to exactly that commit: local edits are in the way, or the VM is
#     already ahead of it (an older run must never roll production back);
#   * `docker compose config` rejects the configuration (for example POSTGRES_PASSWORD missing from .env);
#   * the api container is not healthy within about three minutes (the last log lines are printed).
set -euo pipefail

sha="${1:-}"
dir="${2:-bharatdata}"

if ! [[ "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "usage: deploy.sh <full 40-hex commit sha> [checkout dir]" >&2
  exit 2
fi

case "$dir" in
  "~") dir="$HOME" ;;
  "~/"*) dir="$HOME/${dir#"~/"}" ;;
esac
cd "$dir"

echo "==> $(pwd): moving to commit $sha"
git fetch --prune origin
git cat-file -e "${sha}^{commit}"
git merge --ff-only "$sha"
head="$(git rev-parse HEAD)"
if [ "$head" != "$sha" ]; then
  echo "refusing to deploy: the checkout is at $head, not at the requested $sha (is the VM already ahead of it?)" >&2
  exit 1
fi

echo "==> Checking the compose configuration (.env must define POSTGRES_PASSWORD)"
docker compose config --quiet

echo "==> Building and starting"
docker compose up -d --build --remove-orphans

echo "==> Waiting for the api container to report healthy"
status="unknown"
for _ in $(seq 1 90); do
  container="$(docker compose ps -q api || true)"
  if [ -n "$container" ]; then
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || echo unknown)"
    if [ "$status" = "healthy" ]; then
      echo "==> api is healthy; $sha is deployed"
      docker compose ps
      docker image prune -f >/dev/null
      exit 0
    fi
  fi
  sleep 2
done

echo "api did not become healthy (last status: $status). Last log lines:" >&2
docker compose logs --tail=80 api ingest beat >&2 || true
exit 1
