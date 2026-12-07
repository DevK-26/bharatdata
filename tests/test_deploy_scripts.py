"""deploy/scripts/deploy.sh and deploy/scripts/backup.sh, run for real under bash.

Docker and git are replaced by tiny stub executables that record every call, so what is checked is the
scripts' own logic: the order of the steps, what makes them stop, and what they leave behind. What this
cannot show is that the real `docker compose` accepts the commands; that needs a Docker host.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile
import time
from pathlib import Path

import pytest
from conftest import REPO_ROOT

SCRIPTS = REPO_ROOT / "deploy" / "scripts"
DEPLOY = SCRIPTS / "deploy.sh"
BACKUP = SCRIPTS / "backup.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"


def make_stubs(directory: Path, **scripts: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, body in scripts.items():
        path = directory / name
        path.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return directory


def run_script(script: Path, args: list[str], tmp_path: Path, stubs: Path, env: dict[str, str] | None = None, cwd: Path | None = None):
    log = tmp_path / "calls.log"
    full_env = {
        "PATH": f"{stubs}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "STUB_LOG": str(log),
        **(env or {}),
    }
    (tmp_path / "home").mkdir(exist_ok=True)
    result = subprocess.run(
        ["bash", str(script), *args], env=full_env, cwd=cwd or tmp_path, capture_output=True, text=True, timeout=60
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result, calls


# --- deploy.sh --------------------------------------------------------------------------------------

DEPLOY_STUBS = dict(
    git="""
echo "git $*" >> "$STUB_LOG"
case "$1" in
  fetch) exit "${STUB_GIT_FETCH_EXIT:-0}" ;;
  cat-file) if [ "${STUB_GIT_HAS_COMMIT:-1}" != 1 ]; then echo "fatal: Not a valid object name" >&2; exit 128; fi ;;
  merge) exit "${STUB_GIT_MERGE_EXIT:-0}" ;;
  rev-parse) echo "${STUB_GIT_HEAD:-}" ;;
esac
""",
    docker="""
echo "docker $*" >> "$STUB_LOG"
case "$1 $2" in
  "compose config") exit "${STUB_DOCKER_CONFIG_EXIT:-0}" ;;
  "compose up") exit "${STUB_DOCKER_UP_EXIT:-0}" ;;
  "compose ps") if [ "$3" = "-q" ]; then echo "cid-api"; else echo "NAME   STATUS"; fi ;;
  "compose logs") echo "stub log line from the api" ;;
esac
if [ "$1" = "inspect" ]; then
  counter="$STUB_LOG.polls"
  n=$(( $(cat "$counter" 2>/dev/null || echo 0) + 1 ))
  echo "$n" > "$counter"
  if [ "$n" -ge "${STUB_HEALTHY_AFTER:-1}" ]; then echo "${STUB_API_HEALTH:-healthy}"; else echo "starting"; fi
fi
""",
    sleep="""
echo "sleep $*" >> "$STUB_LOG"
""",
)


@pytest.fixture
def checkout(tmp_path) -> Path:
    path = tmp_path / "bharatdata"
    path.mkdir()
    return path


@pytest.fixture
def deploy_stubs(tmp_path) -> Path:
    return make_stubs(tmp_path / "bin", **DEPLOY_STUBS)


def deploy(tmp_path, deploy_stubs, checkout, args=None, **env):
    environment = {"STUB_GIT_HEAD": SHA, **env}
    return run_script(DEPLOY, args if args is not None else [SHA, str(checkout)], tmp_path, deploy_stubs, environment)


def names(calls: list[str]) -> list[str]:
    return [c for c in calls if not c.startswith("sleep")]


def test_a_good_deploy_goes_through_the_steps_in_order(tmp_path, deploy_stubs, checkout):
    result, calls = deploy(tmp_path, deploy_stubs, checkout)
    assert result.returncode == 0, result.stderr
    assert names(calls) == [
        "git fetch --prune origin",
        f"git cat-file -e {SHA}^{{commit}}",
        f"git merge --ff-only {SHA}",
        "git rev-parse HEAD",
        "docker compose config --quiet",
        "docker compose up -d --build --remove-orphans",
        "docker compose ps -q api",
        "docker inspect --format {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} cid-api",
        "docker compose ps",
        "docker image prune -f",
    ]
    assert f"{SHA} is deployed" in result.stdout


def test_the_checkout_is_updated_before_anything_is_built(tmp_path, deploy_stubs, checkout):
    _, calls = deploy(tmp_path, deploy_stubs, checkout)
    assert calls.index(f"git merge --ff-only {SHA}") < calls.index("docker compose up -d --build --remove-orphans")
    assert calls.index("docker compose config --quiet") < calls.index("docker compose up -d --build --remove-orphans")


@pytest.mark.parametrize(
    "bad",
    ["", "main", "abc123", SHA[:-1], SHA.upper(), SHA + "0", f"{SHA[:-1]};id", "$(id)" + SHA[5:], "-" + SHA[1:]],
)
def test_anything_but_a_full_lowercase_commit_id_is_refused_before_any_command_runs(tmp_path, deploy_stubs, checkout, bad):
    result, calls = deploy(tmp_path, deploy_stubs, checkout, args=[bad, str(checkout)])
    assert result.returncode == 2 and "usage" in result.stderr
    assert calls == []  # not even a git fetch


def test_no_argument_at_all_is_refused(tmp_path, deploy_stubs):
    result, calls = deploy(tmp_path, deploy_stubs, tmp_path, args=[])
    assert result.returncode == 2 and calls == []


@pytest.mark.parametrize(
    ("env", "failed_step"),
    [
        ({"STUB_GIT_FETCH_EXIT": "1"}, "git fetch --prune origin"),
        ({"STUB_GIT_HAS_COMMIT": "0"}, f"git cat-file -e {SHA}^{{commit}}"),
        ({"STUB_GIT_MERGE_EXIT": "1"}, f"git merge --ff-only {SHA}"),
        ({"STUB_DOCKER_CONFIG_EXIT": "1"}, "docker compose config --quiet"),
    ],
)
def test_a_failure_before_the_build_stops_everything_and_nothing_is_started(tmp_path, deploy_stubs, checkout, env, failed_step):
    result, calls = deploy(tmp_path, deploy_stubs, checkout, **env)
    assert result.returncode != 0
    assert failed_step in calls
    assert "docker compose up -d --build --remove-orphans" not in calls


def test_a_vm_that_is_already_ahead_is_never_rolled_back(tmp_path, deploy_stubs, checkout):
    """`merge --ff-only` of an older commit is a no-op, so HEAD stays where it was: that must be an error."""
    newer = "f" * 40
    result, calls = deploy(tmp_path, deploy_stubs, checkout, STUB_GIT_HEAD=newer)
    assert result.returncode == 1
    assert "refusing to deploy" in result.stderr and newer in result.stderr and SHA in result.stderr
    assert "docker compose up -d --build --remove-orphans" not in calls


def test_a_failed_build_is_not_followed_by_a_health_wait(tmp_path, deploy_stubs, checkout):
    result, calls = deploy(tmp_path, deploy_stubs, checkout, STUB_DOCKER_UP_EXIT="1")
    assert result.returncode != 0
    assert not any(c.startswith("docker inspect") for c in calls)


def test_it_keeps_waiting_until_the_api_turns_healthy(tmp_path, deploy_stubs, checkout):
    result, calls = deploy(tmp_path, deploy_stubs, checkout, STUB_HEALTHY_AFTER="4")
    assert result.returncode == 0
    assert sum(c.startswith("docker inspect") for c in calls) == 4
    assert sum(c == "sleep 2" for c in calls) == 3  # slept between the polls, not after the healthy one


def test_an_api_that_never_gets_healthy_fails_after_a_bounded_wait_and_shows_the_logs(tmp_path, deploy_stubs, checkout):
    result, calls = deploy(tmp_path, deploy_stubs, checkout, STUB_API_HEALTH="unhealthy", STUB_HEALTHY_AFTER="1")
    assert result.returncode == 1
    assert "did not become healthy (last status: unhealthy)" in result.stderr
    assert "stub log line from the api" in result.stderr  # the logs are printed, to stderr
    assert sum(c.startswith("docker inspect") for c in calls) == 90  # bounded: ~3 minutes, then give up
    assert "docker image prune -f" not in calls


def test_a_missing_checkout_directory_fails_without_touching_git_or_docker(tmp_path, deploy_stubs):
    result, calls = deploy(tmp_path, deploy_stubs, tmp_path, args=[SHA, str(tmp_path / "nowhere")])
    assert result.returncode != 0 and calls == []


def test_a_relative_checkout_dir_is_relative_to_home_and_tilde_is_expanded(tmp_path, deploy_stubs):
    home = tmp_path / "home"
    (home / "bharatdata").mkdir(parents=True)
    (home / "apps" / "bd").mkdir(parents=True)
    # `cd` resolves against the SSH login directory, which is $HOME; the stub scripts run from a different cwd.
    for arg in ("~/bharatdata", "~/apps/bd"):
        result, _ = run_script(
            DEPLOY, [SHA, arg], tmp_path, deploy_stubs, {"STUB_GIT_HEAD": SHA}, cwd=home
        )
        assert result.returncode == 0, (arg, result.stderr)
    result, _ = run_script(DEPLOY, [SHA, "bharatdata"], tmp_path, deploy_stubs, {"STUB_GIT_HEAD": SHA}, cwd=home)
    assert result.returncode == 0, result.stderr


# --- backup.sh --------------------------------------------------------------------------------------

BACKUP_STUBS = dict(
    docker="""
echo "docker $*" >> "$STUB_LOG"
# docker compose exec -T <service> <command...>
service="$4"
case "$service" in
  postgres)
    if [ "$5" = "sh" ]; then
      [ "${STUB_PG_DUMP_EXIT:-0}" = 0 ] || exit 1
      if [ "${STUB_PG_DUMP_EMPTY:-0}" = 1 ]; then exit 0; fi
      printf 'PGDMP-stub'
    elif [ "$5" = "pg_restore" ]; then
      cat > /dev/null
      exit "${STUB_PG_RESTORE_EXIT:-0}"
    fi ;;
  ingest)
    # $5 $6 = sh -c, $7 = the command line. Run it for real, with a fake `tar` first on its PATH.
    exec env PATH="$STUB_TAR_BIN:$PATH" sh -c "$7" ;;
esac
""",
)
FAKE_TAR = """
# Stands in for the tar INSIDE the ingest container: maps /data/<zone> to a host directory, runs the real
# tar, then exits with the status the test asked for (1 = "a file changed while it was read").
args=()
for a in "$@"; do args+=("${a/#\\/data\\//$STUB_DATA/}"); done
if [ "${STUB_TAR_GARBAGE:-0}" = 1 ]; then printf 'this is not a gzip stream'; exit 0; fi
/usr/bin/tar "${args[@]}"
exit "${STUB_TAR_RC:-0}"
"""


@pytest.fixture
def backup_env(tmp_path):
    data = tmp_path / "volumes"
    (data / "raw" / "mandi").mkdir(parents=True)
    (data / "raw" / "mandi" / "20261207T010000.000000Z.json").write_text('{"records": []}', encoding="utf-8")
    (data / "clean" / "mandi").mkdir(parents=True)
    (data / "clean" / "mandi" / "20261207T010000.000000Z-abc.parquet").write_bytes(b"PAR1stub")
    tar_bin = make_stubs(tmp_path / "tarbin", tar=FAKE_TAR)
    stubs = make_stubs(tmp_path / "bin", **BACKUP_STUBS)
    return {"stubs": stubs, "env": {"STUB_DATA": str(data), "STUB_TAR_BIN": str(tar_bin)}, "data": data}


def backup(tmp_path, backup_env, directory=None, **env):
    directory = directory or tmp_path / "backups"
    result, calls = run_script(
        BACKUP, [str(directory)], tmp_path, backup_env["stubs"], {**backup_env["env"], **env}, cwd=tmp_path
    )
    return result, calls, directory


def files(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir()) if directory.exists() else []


def test_a_good_backup_writes_a_dump_and_two_archives_and_nothing_else(tmp_path, backup_env):
    result, calls, directory = backup(tmp_path, backup_env)
    assert result.returncode == 0, result.stderr
    postgres, raw, clean = (sorted(directory.glob(pattern)) for pattern in ("postgres-*.dump", "raw-*.tar.gz", "clean-*.tar.gz"))
    assert len(postgres) == len(raw) == len(clean) == 1
    assert len(files(directory)) == 3  # no .partial file left behind
    assert postgres[0].read_bytes() == b"PGDMP-stub"
    with tarfile.open(raw[0]) as archive:
        assert "./mandi/20261207T010000.000000Z.json" in archive.getnames()
    with tarfile.open(clean[0]) as archive:
        assert "./mandi/20261207T010000.000000Z-abc.parquet" in archive.getnames()
    stamps = {p.name.split("-", 1)[1].split(".", 1)[0] for p in (postgres[0], raw[0], clean[0])}
    assert len(stamps) == 1 and stamps.pop().endswith("Z")  # one UTC stamp for the whole run


def test_the_database_is_dumped_before_either_data_zone_is_archived(tmp_path, backup_env):
    _, calls, _ = backup(tmp_path, backup_env)
    dump = next(i for i, c in enumerate(calls) if "pg_dump" in c)
    first_archive = next(i for i, c in enumerate(calls) if " ingest " in c)
    assert dump < first_archive
    assert [c for c in calls if " ingest " in c][0].count("/data/raw") == 1
    assert [c for c in calls if " ingest " in c][1].count("/data/clean") == 1


def test_backups_are_private_to_the_owner(tmp_path, backup_env):
    _, _, directory = backup(tmp_path, backup_env)
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name  # the database holds e-mails and key hashes


@pytest.mark.parametrize(
    ("env", "why"),
    [
        ({"STUB_PG_DUMP_EXIT": "1"}, "pg_dump failed"),
        ({"STUB_PG_DUMP_EMPTY": "1"}, "pg_dump produced nothing"),
        ({"STUB_PG_RESTORE_EXIT": "1"}, "the dump cannot be read back"),
    ],
)
def test_a_bad_database_dump_leaves_no_backup_and_deletes_nothing_old(tmp_path, backup_env, env, why):
    directory = tmp_path / "backups"
    directory.mkdir()
    old = directory / "postgres-20260101T000000Z.dump"
    old.write_bytes(b"older good backup")
    os.utime(old, (time.time() - 90 * 86400,) * 2)  # old enough that a successful run WOULD prune it
    result, _, _ = backup(tmp_path, backup_env, directory, **env)
    assert result.returncode != 0, why
    assert files(directory) == [old.name]  # no new file of any kind, and the old backup was not pruned


def test_a_tar_status_of_1_is_only_a_warning_but_2_is_a_failure(tmp_path, backup_env):
    ok, _, directory = backup(tmp_path, backup_env, STUB_TAR_RC="1")
    assert ok.returncode == 0 and len(list(directory.glob("*.tar.gz"))) == 2

    bad, _, directory2 = backup(tmp_path, backup_env, tmp_path / "backups2", STUB_TAR_RC="2")
    assert bad.returncode != 0
    assert list(directory2.glob("*.tar.gz")) == [] and list(directory2.glob("*.partial")) == []


def test_an_archive_that_cannot_be_read_back_is_not_kept(tmp_path, backup_env):
    """A non-empty file that is not a valid tarball (truncated, corrupted in transit) must not pass as a backup."""
    result, _, directory = backup(tmp_path, backup_env, STUB_TAR_GARBAGE="1")
    assert result.returncode != 0
    assert list(directory.glob("*.tar.gz")) == [] and list(directory.glob("*.partial")) == []


def test_old_backups_are_pruned_by_age_and_only_matching_files(tmp_path, backup_env):
    directory = tmp_path / "backups"
    directory.mkdir()
    old_names = ["postgres-20260101T000000Z.dump", "raw-20260101T000000Z.tar.gz", "clean-20260101T000000Z.tar.gz"]
    for name in old_names:
        path = directory / name
        path.write_bytes(b"x")
        os.utime(path, (time.time() - 20 * 86400,) * 2)
    unrelated = directory / "notes.txt"
    unrelated.write_text("keep me")
    os.utime(unrelated, (time.time() - 400 * 86400,) * 2)

    kept, _, _ = backup(tmp_path, backup_env, directory, KEEP_DAYS="30")
    assert kept.returncode == 0
    assert all((directory / n).exists() for n in old_names)  # 20 days old, kept for 30

    pruned, _, _ = backup(tmp_path, backup_env, directory, KEEP_DAYS="14")
    assert pruned.returncode == 0
    assert not any((directory / n).exists() for n in old_names)  # 20 days old, kept only 14
    assert unrelated.exists()  # never touches files it did not create
    # The new run's own backup is never pruned. (Both runs happened in the same second, so they share one UTC
    # stamp and the second replaced the first; backups are daily, so that cannot happen in production.)
    assert len(list(directory.glob("postgres-2026*.dump"))) == 1
    assert all(n not in files(directory) for n in old_names)


@pytest.mark.parametrize("bad", ["-1", "7d", "1.5", "$(id)", " 7", "7 "])
def test_a_nonsense_retention_is_refused_before_anything_runs(tmp_path, backup_env, bad):
    result, calls, directory = backup(tmp_path, backup_env, KEEP_DAYS=bad)
    assert result.returncode == 2 and calls == [] and not directory.exists()


def test_an_empty_retention_means_the_default_of_14_days(tmp_path, backup_env):
    directory = tmp_path / "backups"
    directory.mkdir()
    recent, old = directory / "postgres-20261201T000000Z.dump", directory / "postgres-20260101T000000Z.dump"
    for path, age_days in ((recent, 10), (old, 15)):
        path.write_bytes(b"x")
        os.utime(path, (time.time() - age_days * 86400,) * 2)
    result, _, _ = backup(tmp_path, backup_env, directory, KEEP_DAYS="")
    assert result.returncode == 0
    assert recent.exists() and not old.exists()  # 10 days kept, 15 days pruned: the default is 14


def test_the_default_directory_is_under_home(tmp_path, backup_env):
    result, _ = run_script(BACKUP, [], tmp_path, backup_env["stubs"], backup_env["env"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert len(list((tmp_path / "home" / "backups" / "bharatdata").glob("postgres-*.dump"))) == 1


def test_both_scripts_are_executable_and_pass_a_bash_syntax_check():
    for script in (DEPLOY, BACKUP):
        assert os.access(script, os.X_OK), f"{script.name} must be executable"
        assert script.read_text(encoding="utf-8").startswith("#!/usr/bin/env bash\n")
        assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0
        assert "set -euo pipefail" in script.read_text(encoding="utf-8")
