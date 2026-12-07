"""The GitHub Actions workflows (.github/workflows/ci.yml, deploy.yml).

GitHub Actions cannot be run from here, so two kinds of check stand in for a run:

* structure: the YAML is parsed and the properties that matter are asserted (matrix, Postgres service,
  triggers, job order, pinned actions, secrets only through `env:`);
* behaviour: the `run:` script of the secret/branch gates and of the SSH deploy step is pulled out of the
  YAML and executed under bash with a stub `ssh`, so "fails safe without secrets" is shown, not asserted.

What this cannot show: that GitHub accepts the expressions (${{ ... }}), that the service container starts, or
that any dependency installs on Python 3.13.
"""

from __future__ import annotations

import re
import stat
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from conftest import REPO_ROOT

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
DEPLOY_SECRETS = {"DEPLOY_HOST", "DEPLOY_USER", "DEPLOY_SSH_KEY", "DEPLOY_KNOWN_HOSTS"}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def triggers(workflow: dict) -> dict:
    # YAML 1.1 (PyYAML) reads the bare key `on` as the boolean True.
    value = workflow["on"] if "on" in workflow else workflow[True]
    return value if isinstance(value, dict) else {name: None for name in ([value] if isinstance(value, str) else value)}


def step(job: dict, name_start: str) -> dict:
    matches = [s for s in job["steps"] if s.get("name", "").startswith(name_start)]
    assert len(matches) == 1, f"expected exactly one step named {name_start!r}, got {len(matches)}"
    return matches[0]


def all_steps(workflow: dict):
    for job in workflow["jobs"].values():
        yield from job.get("steps", [])


def all_text(name: str) -> str:
    return (WORKFLOWS / name).read_text(encoding="utf-8")


# --- ci.yml ------------------------------------------------------------------------------------------

def test_ci_runs_on_push_and_pull_request_and_can_be_called_by_other_workflows():
    on = triggers(load("ci.yml"))
    assert {"push", "pull_request", "workflow_call"} <= set(on)
    assert "pull_request_target" not in on  # that trigger runs fork code with the repository's secrets


def test_ci_matrix_is_python_3_12_and_3_13_and_one_failure_does_not_hide_the_other():
    job = load("ci.yml")["jobs"]["test"]
    assert job["strategy"]["matrix"]["python-version"] == ["3.12", "3.13"]
    assert job["strategy"]["fail-fast"] is False


def test_ci_matrix_matches_what_the_project_declares_it_supports():
    requires = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["requires-python"]
    assert requires == ">=3.12"  # so 3.12 and 3.13 are both inside the declared range
    image = re.search(r"^FROM python:(\d+\.\d+)", (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M).group(1)
    assert image in load("ci.yml")["jobs"]["test"]["strategy"]["matrix"]["python-version"]  # what ships is what CI tests


def test_ci_has_a_postgres_service_the_tests_are_pointed_at_with_matching_credentials():
    job = load("ci.yml")["jobs"]["test"]
    service = job["services"]["postgres"]
    assert re.fullmatch(r"postgres:16(-alpine)?", service["image"])  # the version production runs (docker-compose.yml)
    compose_image = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["postgres"]["image"]
    assert service["image"].split("-")[0] == compose_image.split("-")[0]
    assert "pg_isready" in service["options"]  # the job only starts once the server accepts connections
    host_port, container_port = service["ports"][0].split(":")
    assert container_port == "5432"

    url = urlsplit(job["env"]["TEST_DATABASE_URL"])
    assert url.scheme == "postgresql" and url.hostname == "localhost" and str(url.port) == host_port
    assert (url.username, url.password) == (service["env"]["POSTGRES_USER"], service["env"]["POSTGRES_PASSWORD"])


def test_ci_installs_editable_with_dev_extras_then_lints_then_tests():
    job = load("ci.yml")["jobs"]["test"]
    names = [s.get("name", "") for s in job["steps"]]
    install = step(job, "Install")["run"]
    lint = step(job, "Lint")["run"]
    test = step(job, "Test")["run"]
    assert 'pip install -e ".[dev]"' in install
    assert lint.strip() == "ruff check src tests scripts"
    assert test.strip() == "pytest"
    assert names.index(step(job, "Install")["name"]) < names.index(step(job, "Lint")["name"]) < names.index(step(job, "Test")["name"])
    # every tool the job runs comes from the dev extras it just installed
    dev = {re.split(r"[<>=;\s]", r)[0] for r in tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]["dev"]}
    assert {"ruff", "pytest"} <= dev


def test_ci_python_comes_from_the_matrix_with_pip_caching():
    job = load("ci.yml")["jobs"]["test"]
    setup = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/setup-python"))
    assert setup["with"]["python-version"] == "${{ matrix.python-version }}"
    assert setup["with"]["cache"] == "pip"


def test_the_lint_targets_exist_and_the_rule_set_is_the_narrow_bug_finding_one():
    for target in ("src", "tests", "scripts"):
        assert (REPO_ROOT / target).is_dir()
    ruff = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["ruff"]
    assert ruff["lint"]["select"] == ["E4", "E7", "E9", "F"]
    assert ruff["target-version"] == "py312"


@pytest.mark.parametrize("name", ["ci.yml", "deploy.yml"])
def test_workflows_are_read_only_and_every_action_is_pinned_to_a_version(name):
    workflow = load(name)
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        assert "permissions" not in job  # nothing widens the read-only default
    for uses in re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", all_text(name), re.M):
        assert uses.startswith("./") or re.fullmatch(r"[\w.-]+/[\w.-]+@v\d+", uses), f"{uses} is not pinned to a major version"


def test_ci_needs_no_secrets_at_all():
    """A public CI run must work for anyone's fork, and must not be able to leak what it never receives."""
    assert "secrets." not in all_text("ci.yml") and "secrets:" not in all_text("ci.yml")


# --- deploy.yml: structure -------------------------------------------------------------------------------

def test_deploy_is_manual_only():
    assert set(triggers(load("deploy.yml"))) == {"workflow_dispatch"}


def test_deploy_runs_preflight_then_the_same_tests_as_ci_then_the_deploy():
    jobs = load("deploy.yml")["jobs"]
    assert set(jobs) == {"preflight", "test", "deploy"}
    assert "needs" not in jobs["preflight"]
    assert jobs["test"]["needs"] == "preflight" and jobs["test"]["uses"] == "./.github/workflows/ci.yml"
    assert set(jobs["deploy"]["needs"]) == {"preflight", "test"}  # nothing is deployed unless both passed


def test_deploy_never_runs_twice_at_once_and_is_never_cancelled_halfway():
    concurrency = load("deploy.yml")["concurrency"]
    assert concurrency["cancel-in-progress"] is False and concurrency["group"]


def test_deploy_secrets_are_the_four_documented_names_and_only_ever_reach_scripts_through_env():
    workflow = load("deploy.yml")
    text = all_text("deploy.yml")
    assert set(re.findall(r"secrets\.([A-Z_]+)", text)) == DEPLOY_SECRETS
    for s in all_steps(workflow):
        script = s.get("run", "")
        assert "${{" not in script, f"expression interpolated into a script (injection risk): {s.get('name')}"
        for value in (s.get("env") or {}).values():
            if "secrets." in str(value):
                assert re.fullmatch(r"\$\{\{ secrets\.[A-Z_]+ \}\}", str(value))
    # the repository must not contain anything that looks like a real credential
    assert not re.search(r"-----BEGIN|ghp_[A-Za-z0-9]{20}|AKIA[0-9A-Z]{16}", text)
    assert not re.search(r"\bset -x\b|\bcurl\b.*\|\s*(ba)?sh", text)  # no shell tracing that could echo secrets


def test_deploy_pins_the_ssh_host_key_and_never_prompts():
    script = step(load("deploy.yml")["jobs"]["deploy"], "Deploy")["run"]
    for option in ("StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes", "UserKnownHostsFile="):
        assert option in script
    assert "ssh-keyscan" not in script and "StrictHostKeyChecking=no" not in script  # no trust-on-first-use


def test_the_script_piped_to_the_vm_is_the_one_in_the_repository():
    script = step(load("deploy.yml")["jobs"]["deploy"], "Deploy")["run"]
    assert "< deploy/scripts/deploy.sh" in script and (REPO_ROOT / "deploy" / "scripts" / "deploy.sh").is_file()


# --- deploy.yml: behaviour of the scripts, run for real under bash -------------------------------------------

GOOD = {
    "DEPLOY_HOST": "203.0.113.7",  # RFC 5737 documentation address
    "DEPLOY_USER": "ubuntu",
    "DEPLOY_SSH_KEY": "-----BEGIN FAKE TEST KEY-----\nZmFrZWtleQ==\n-----END FAKE TEST KEY-----",
    "DEPLOY_KNOWN_HOSTS": "203.0.113.7 ssh-ed25519 AAAAFAKEHOSTKEY",
    "DEPLOY_PATH": "bharatdata",
    "COMMIT": "a" * 40,
}


class Runner:
    """Runs one workflow step's script under bash with a stub `ssh` on the PATH and an empty HOME."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.record = tmp_path / "ssh-record"
        self.record.mkdir()
        ssh = self.bin / "ssh"
        ssh.write_text(
            "#!/bin/sh\n"
            f'R="{self.record}"\n'
            'echo "$@" > "$R/args"\n'
            'cat > "$R/stdin"\n'
            'stat -c %a "$HOME/.ssh/deploy_key" > "$R/keymode"\n'
            'cat "$HOME/.ssh/deploy_key" > "$R/keycontent"\n'
            'cat "$HOME/.ssh/known_hosts" > "$R/known_hosts"\n'
            'exit "${STUB_SSH_EXIT:-0}"\n',
            encoding="utf-8",
        )
        ssh.chmod(ssh.stat().st_mode | stat.S_IXUSR)

    def run(self, script: str, env: dict[str, str]):
        file = self.root / "step.sh"
        file.write_text(script, encoding="utf-8")
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(file)],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.home), "GITHUB_STEP_SUMMARY": str(self.root / "summary"), **env},
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=30,
        )

    @property
    def ssh_called(self) -> bool:
        return (self.record / "args").exists()


@pytest.fixture
def runner(tmp_path) -> Runner:
    return Runner(tmp_path)


def deploy_script() -> str:
    return step(load("deploy.yml")["jobs"]["deploy"], "Deploy")["run"]


def secrets_gate() -> str:
    return step(load("deploy.yml")["jobs"]["preflight"], "Every deploy secret")["run"]


def branch_gate() -> str:
    return step(load("deploy.yml")["jobs"]["preflight"], "Only the default branch")["run"]


def test_a_complete_deploy_connects_once_with_a_verified_host_and_pipes_the_deploy_script(runner):
    result = runner.run(deploy_script(), GOOD)
    assert result.returncode == 0, result.stderr
    args = (runner.record / "args").read_text(encoding="utf-8")
    assert f"-i {runner.home}/.ssh/deploy_key" in args
    assert "StrictHostKeyChecking=yes" in args and "BatchMode=yes" in args
    assert f"UserKnownHostsFile={runner.home}/.ssh/known_hosts" in args
    assert args.strip().endswith(f"ubuntu@203.0.113.7 bash -s -- '{GOOD['COMMIT']}' 'bharatdata'")
    # the script on stdin is byte-for-byte the repository's own
    assert (runner.record / "stdin").read_text(encoding="utf-8") == (REPO_ROOT / "deploy" / "scripts" / "deploy.sh").read_text(encoding="utf-8")
    # the key was private while in use, the host key was pinned from the secret, and the key is gone afterwards
    assert (runner.record / "keymode").read_text().strip() == "600"
    assert (runner.record / "keycontent").read_text().strip() == GOOD["DEPLOY_SSH_KEY"]
    assert (runner.record / "known_hosts").read_text().strip() == GOOD["DEPLOY_KNOWN_HOSTS"]
    assert not (runner.home / ".ssh" / "deploy_key").exists()
    assert "ZmFrZWtleQ" not in result.stdout + result.stderr  # the key is never printed
    assert (runner.root / "summary").read_text().strip() == f"Deployed {GOOD['COMMIT']}"


@pytest.mark.parametrize("missing", sorted(DEPLOY_SECRETS))
@pytest.mark.parametrize("how", ["unset", "empty"])
def test_the_deploy_step_refuses_to_connect_when_any_secret_is_missing(runner, missing, how):
    env = {k: v for k, v in GOOD.items() if k != missing}
    if how == "empty":
        env[missing] = ""  # what GitHub passes for a secret that does not exist
    result = runner.run(deploy_script(), env)
    assert result.returncode == 1
    assert missing in result.stdout  # ::error:: annotations go to stdout
    assert not runner.ssh_called


@pytest.mark.parametrize(
    ("variable", "bad"),
    [
        ("DEPLOY_HOST", "-oProxyCommand=touch /tmp/pwned"),
        ("DEPLOY_HOST", "host name"),
        ("DEPLOY_HOST", "a;b"),
        ("DEPLOY_HOST", "203.0.113.7\n"),
        ("DEPLOY_HOST", "-203.0.113.7"),
        ("DEPLOY_USER", "root; id"),
        ("DEPLOY_USER", "-oProxyCommand=x"),
        ("DEPLOY_USER", "UPPER"),
        ("DEPLOY_PATH", "x'; echo pwned; '"),
        ("DEPLOY_PATH", "a b"),
        ("DEPLOY_PATH", "$(id)"),
        ("DEPLOY_PATH", "a`id`"),
        ("COMMIT", "main"),
        ("COMMIT", "a" * 39),
        ("COMMIT", "A" * 40),
        ("COMMIT", "a" * 40 + "; id"),
    ],
)
def test_the_deploy_step_refuses_values_that_could_inject_an_ssh_option_or_a_command(runner, variable, bad):
    result = runner.run(deploy_script(), {**GOOD, variable: bad})
    assert result.returncode == 1 and variable in result.stdout
    assert not runner.ssh_called


@pytest.mark.parametrize("path", ["bharatdata", "~/bharatdata", "/srv/bharatdata", "apps/bharat-data_2"])
def test_ordinary_checkout_paths_are_accepted(runner, path):
    result = runner.run(deploy_script(), {**GOOD, "DEPLOY_PATH": path})
    assert result.returncode == 0, result.stderr
    assert (runner.record / "args").read_text().strip().endswith(f"'{path}'")


def test_a_failing_remote_deploy_fails_the_step_and_reports_no_success(runner):
    result = runner.run(deploy_script(), {**GOOD, "STUB_SSH_EXIT": "1"})
    assert result.returncode == 1
    assert not (runner.root / "summary").exists()  # "Deployed <sha>" is only written after ssh succeeded
    assert not (runner.home / ".ssh" / "deploy_key").exists()  # the key is removed on failure too


def test_the_secret_gate_passes_only_when_all_four_are_set(runner):
    ok = runner.run(secrets_gate(), {k: GOOD[k] for k in DEPLOY_SECRETS})
    assert ok.returncode == 0


@pytest.mark.parametrize("missing", sorted(DEPLOY_SECRETS))
def test_the_secret_gate_names_exactly_the_missing_secret_and_leaks_no_value(runner, missing):
    env = {k: GOOD[k] for k in DEPLOY_SECRETS}
    env[missing] = ""
    result = runner.run(secrets_gate(), env)
    assert result.returncode == 1
    assert f"not set: {missing}." in result.stdout.replace("\n", " ") or f"not set: {missing}" in result.stdout
    for other in DEPLOY_SECRETS - {missing}:
        assert other not in result.stdout  # only the missing name is reported
        assert GOOD[other] not in result.stdout + result.stderr  # and never a value


def test_the_secret_gate_lists_every_missing_secret_when_none_are_set(runner):
    result = runner.run(secrets_gate(), {})
    assert result.returncode == 1
    assert all(name in result.stdout for name in DEPLOY_SECRETS)


@pytest.mark.parametrize(
    ("ref", "default_ref", "allowed"),
    [
        ("refs/heads/main", "refs/heads/main", True),
        ("refs/heads/master", "refs/heads/master", True),
        ("refs/heads/feature/x", "refs/heads/main", False),
        ("refs/tags/v1.0", "refs/heads/main", False),
        ("refs/pull/7/merge", "refs/heads/main", False),
    ],
)
def test_only_the_default_branch_can_be_deployed(runner, ref, default_ref, allowed):
    result = runner.run(branch_gate(), {"REF": ref, "DEFAULT_REF": default_ref})
    assert (result.returncode == 0) is allowed
    if not allowed:
        assert ref in result.stdout and "default branch" in result.stdout
