"""The public documents (README.md and docs/*.md): they are the front door of the repository, so they are held to
the same standard as the code.

* every relative link and every repository path they name exists, and no link points at a file that is not
  published (the internal planning files);
* they stay neutral: no personal names, no other projects, no planning or sprint vocabulary;
* docs/deploy.md and README.md agree with the files they describe (workflow secrets, compose services and variables,
  the lint command, the Python versions);
* docs/metrics-local.md says what it is and its table is internally consistent.
"""

from __future__ import annotations

import re
import tomllib

import pytest
import yaml
from conftest import REPO_ROOT

DOCS = REPO_ROOT / "docs"
PUBLIC = [REPO_ROOT / "README.md", *sorted(DOCS.glob("*.md"))]
UNPUBLISHED = {"BLUEPRINT.md", "BUILD-SPRINT.md", "CLAUDE.md"}
PATH_PREFIXES = ("src/", "tests/", "deploy/", "docs/", "scripts/", "registry/", "db/", ".github/")


def text_of(path) -> str:
    return path.read_text(encoding="utf-8")


def ids(paths):
    return [p.relative_to(REPO_ROOT).as_posix() for p in paths]


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower().replace("`", ""))
    return text.replace(" ", "-")


def headings(path) -> list[str]:
    in_fence = False
    found = []
    for line in text_of(path).splitlines():
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(r"#{1,6} ", line):
            found.append(line.lstrip("#").strip())
    return found


def prose_and_code(path):
    return text_of(path)


def test_the_documents_exist():
    assert {p.name for p in PUBLIC} >= {"README.md", "architecture.md", "deploy.md", "metrics-local.md"}


@pytest.mark.parametrize("doc", PUBLIC, ids=ids(PUBLIC))
def test_every_relative_link_resolves_and_none_points_at_an_unpublished_file(doc):
    for target in re.findall(r"\]\(([^)\s]+)\)", text_of(doc)):
        if re.match(r"[a-z][a-z0-9+.-]*:", target):  # http:, https:, mailto: ...
            continue
        path, _, fragment = target.partition("#")
        resolved = doc if not path else (doc.parent / path).resolve()
        assert resolved.exists(), f"{doc.name}: link to {target!r} does not resolve"
        assert resolved.name not in UNPUBLISHED, f"{doc.name} links to {resolved.name}, which is not published"
        if fragment and resolved.suffix == ".md":
            assert fragment in {slug(h) for h in headings(resolved)}, f"{doc.name}: no heading for #{fragment} in {resolved.name}"


@pytest.mark.parametrize("doc", PUBLIC, ids=ids(PUBLIC))
def test_every_repository_path_a_document_names_exists(doc):
    for token in re.findall(r"`([^`\n]+)`", text_of(doc)):
        if token.startswith(PATH_PREFIXES) and not re.search(r"[<>*{}\s]", token):
            assert (REPO_ROOT / token).exists(), f"{doc.name} names {token}, which does not exist"


@pytest.mark.parametrize("doc", PUBLIC, ids=ids(PUBLIC))
def test_the_documents_stay_neutral(doc):
    text = text_of(doc)
    for forbidden in ("khushi", "csv doctor", "csv-doctor", "csvdoctor", "blueprint", "build-sprint", "claude"):
        assert forbidden not in text.lower(), f"{doc.name} mentions {forbidden!r}"
    planning = re.findall(r"\b(phase|sprint|milestone|roadmap|todo)\b", text, re.IGNORECASE)
    assert planning == [], f"{doc.name} uses planning vocabulary: {planning}"


@pytest.mark.parametrize("doc", PUBLIC, ids=ids(PUBLIC))
def test_no_document_contains_anything_that_looks_like_a_credential(doc):
    text = text_of(doc)
    assert not re.search(r"-----BEGIN|ghp_[A-Za-z0-9]{20}|AKIA[0-9A-Z]{16}|xox[bp]-", text)
    for match in re.finditer(r"^(POSTGRES_PASSWORD|BHARATDATA_ADMIN_TOKEN|DATA_GOV_IN_API_KEY)=(\S+)", text, re.M):
        assert match.group(2) in {"change-me", "<generated>"} or match.group(2).startswith("<"), match.group(0)


# --- README ------------------------------------------------------------------------------------------

README = REPO_ROOT / "README.md"


def test_readme_opens_with_the_ci_badge_for_this_repository():
    first = next(line for line in text_of(README).splitlines() if line.strip())
    badge = "https://github.com/DevK-26/bharatdata/actions/workflows/ci.yml"
    assert first == f"[![CI]({badge}/badge.svg)]({badge})"
    assert (REPO_ROOT / ".github" / "workflows" / "ci.yml").is_file()  # the file the badge reports on


def test_readme_has_the_required_front_matter_in_order():
    text = text_of(README)
    order = [
        text.index("# BharatData"),
        text.index("**India's open government data"),  # the one-line pitch
        text.index("Live site:"),
        text.index("Screenshot:"),
        text.index("## Status"),
        text.index("## Quickstart"),
        text.index("## How it works"),
    ]
    assert order == sorted(order)
    assert text.lower().count("placeholder") >= 2  # the live URL and the screenshot are both marked as placeholders
    assert "https://<your-domain>" in text  # not a real address


def test_readme_status_is_honest_about_what_has_not_happened():
    status = text_of(README).split("## Status")[1].split("## Quickstart")[0].lower()
    for admission in ("no call to data.gov.in has ever been made", "fixtures", "api key", "not deployed", "has never been brought up"):
        assert admission in status
    assert "production" in status  # and the performance figures are said not to be production measurements


def test_readme_quickstart_commands_are_the_ones_ci_and_the_scripts_use():
    text = text_of(README)
    quick = text.split("## Quickstart")[1].split("### Running the tests")[0]
    assert 'pip install -e ".[dev]"' in quick and "python scripts/demo_serve.py" in quick
    ci = yaml.safe_load(text_of(REPO_ROOT / ".github" / "workflows" / "ci.yml"))["jobs"]["test"]
    lint = next(s["run"] for s in ci["steps"] if s.get("name", "").startswith("Lint")).strip()
    assert lint in quick  # the README tells people to run exactly what CI runs
    for script in re.findall(r"python (scripts/\w+\.py)", quick):
        assert (REPO_ROOT / script).is_file()
    assert "Python 3.12 or 3.13" in quick
    assert ci["strategy"]["matrix"]["python-version"] == ["3.12", "3.13"]


def test_readme_explains_both_ways_to_get_a_test_database():
    text = text_of(README)
    section = text.split("### Running the tests")[1].split("## How it works")[0]
    assert "TEST_DATABASE_URL" in section and "pgserver" in section
    assert "3.13" in section  # pgserver is skipped there, so the README must say what to do instead


def test_readme_links_the_architecture_document_and_summarises_it():
    text = text_of(README)
    assert "(docs/architecture.md)" in text
    summary = text.split("## How it works")[1].split("## Documentation")[0]
    for idea in ("immutable", "content hash", "golden test", "fix"):
        assert idea in summary.lower()


# --- docs/architecture.md ------------------------------------------------------------------------------

ARCHITECTURE = DOCS / "architecture.md"


def test_architecture_has_a_diagram_the_components_the_data_flow_and_the_rationale():
    text = text_of(ARCHITECTURE)
    assert "```mermaid\nflowchart" in text and text.count("```mermaid") == 1
    titles = [h.lower() for h in headings(ARCHITECTURE)]
    assert "system overview" in titles and "components" in titles
    assert any(t.startswith("data flow") for t in titles) and "design decisions and why" in titles
    flow = text.split("## Data flow")[1].split("## Design decisions")[0]
    for stage in ("**Fetch.**", "**Raw.**", "**Clean**", "**Snapshot.**", "**Serve.**"):  # fetch -> raw -> clean -> snapshot -> serve
        assert stage in flow
    assert flow.index("**Fetch.**") < flow.index("**Raw.**") < flow.index("**Clean**") < flow.index("**Snapshot.**") < flow.index("**Serve.**")
    rationale = text.split("## Design decisions and why")[1]
    for decision in ("The raw zone is immutable", "Snapshots are content hashes", "golden test", "The fix list"):
        assert decision.lower() in rationale.lower()


def test_architecture_diagram_names_every_runtime_component_of_the_compose_stack():
    diagram = text_of(ARCHITECTURE).split("```mermaid")[1].split("```")[0].lower()
    for part in ("caddy", "redis", "postgres", "beat", "api", "fetch", "parquet", "duckdb"):
        assert part in diagram


def test_architecture_describes_the_behaviour_the_code_actually_has():
    """A few claims that are easy to let drift: pin each to the code that makes it true."""
    from bharatdata.store.content import HASH_FORMAT

    text = text_of(ARCHITECTURE)
    assert "format tag" in text and HASH_FORMAT.startswith("bharatdata-snapshot")  # the hash is versioned
    assert "SHA-256" in text
    sources = {p.name: text_of(p) for p in (REPO_ROOT / "src" / "bharatdata").rglob("*.py")}
    assert 'open("xb")' in sources["fetcher.py"]  # raw files are created exclusively, never overwritten
    assert "SELECT id FROM datasets WHERE id = %s FOR UPDATE" in sources["snapshots.py"]  # the row is locked while a snapshot is decided
    assert "os.replace" in sources["parquet.py"] and "fsync" in sources["parquet.py"]  # temp file, fsync, rename
    assert "UnrecordedChange" in sources["fixlog.py"] + sources["dispatch.py"]  # a change with no rule is refused
    assert "cleaning failed" in sources["worker.py"] and "snapshot failed" in sources["worker.py"]


# --- docs/deploy.md --------------------------------------------------------------------------------------

DEPLOY = DOCS / "deploy.md"


def test_deploy_guide_has_the_owner_only_steps_in_their_own_section():
    titles = headings(DEPLOY)
    assert "Steps only the repository owner can do" in titles
    section = text_of(DEPLOY).split("## Steps only the repository owner can do")[1].split("\n## ")[0]
    for need in ("Oracle", "VM", "domain", "DNS", "secret", "data.gov.in", "backup"):
        assert need.lower() in section.lower(), need
    # nothing the owner must do hides in the other sections: the creation steps are only named here
    rest = text_of(DEPLOY).replace(section, "")
    assert "Create the Oracle Cloud account" not in rest and "Register a domain" not in rest


def test_deploy_guide_covers_every_step_that_was_asked_for():
    text = text_of(DEPLOY)
    for needed in (
        "apt-get install -y docker-ce",  # install Docker
        "git clone", "cp .env.example .env", "docker compose up -d --build",
        "HTTPS", "DOMAIN=data.example.org", "Let's Encrypt",  # Caddy HTTPS with a real domain
        "deploy/scripts/deploy.sh", "Actions > Deploy > Run workflow",  # how updates ship
        "pg_dump", "pg_restore", "crontab", "backup.sh", "raw_data", "clean_data",  # backups of both zones and Postgres
        "Restore after losing the VM", "restore_test",
    ):
        assert needed in text, needed


def test_deploy_guide_names_exactly_the_secrets_the_workflow_reads():
    workflow = text_of(REPO_ROOT / ".github" / "workflows" / "deploy.yml")
    used = set(re.findall(r"secrets\.([A-Z_]+)", workflow))
    guide = text_of(DEPLOY)
    assert used == {"DEPLOY_HOST", "DEPLOY_USER", "DEPLOY_SSH_KEY", "DEPLOY_KNOWN_HOSTS"}
    mentioned = set(re.findall(r"\bDEPLOY_[A-Z_]+\b", guide))
    assert mentioned == used | {"DEPLOY_PATH"}  # every secret is documented, and nothing else is invented
    assert "vars.DEPLOY_PATH" in workflow  # the optional variable is real


def test_deploy_guide_explains_every_variable_of_env_example_and_every_one_compose_reads():
    guide = text_of(DEPLOY)
    env_names = {
        line.split("=", 1)[0]
        for line in text_of(REPO_ROOT / ".env.example").splitlines()
        if line and not line.startswith("#")
    }
    compose_names = set(re.findall(r"\$\{([A-Z_]+)", text_of(REPO_ROOT / "docker-compose.yml")))
    table = guide.split("## 3. Create `.env`")[1].split("## 4. Start the stack")[0]
    for name in env_names | compose_names | {"BHARATDATA_REGISTRY_DIR"}:  # the last one: read by the code, not in .env.example
        # explained in the variable table: the name is in a row's first cell, not merely mentioned somewhere
        assert re.search(rf"^\|[^|\n]*`{name}`[^|\n]*\|", table, re.M), f"{name} is not explained in docs/deploy.md"


def test_deploy_guide_only_names_compose_services_that_exist():
    services = set(yaml.safe_load(text_of(REPO_ROOT / "docker-compose.yml"))["services"])
    guide = text_of(DEPLOY)
    named = set(re.findall(r"docker compose (?:exec|run|restart|logs)(?: (?:-T|--rm|--no-deps|-f|--tail=\d+|--user \w+))* (\w+)", guide))
    assert named and named <= services, named - services
    table = {m for m in re.findall(r"^\| `(\w+)` \|", guide.split("## Steps only")[0], re.M)}
    assert services <= table | {"caddy"} and {"caddy", "api", "ingest", "beat", "postgres", "redis"} <= table


def test_deploy_guide_documents_the_exact_restore_commands_that_were_run():
    guide = text_of(DEPLOY)
    assert "pg_restore -U \"$POSTGRES_USER\" -d \"$POSTGRES_DB\" --clean --if-exists --no-owner --single-transaction" in guide
    assert "tar -xzf - -C /data/raw" in guide and "tar -xzf - -C /data/clean" in guide
    backup = text_of(REPO_ROOT / "deploy" / "scripts" / "backup.sh")
    assert "pg_dump -U \"$POSTGRES_USER\" -Fc \"$POSTGRES_DB\"" in backup  # custom format, which pg_restore reads
    restore = guide.split("### Restore after losing the VM")[1].split("## Operating it")[0]
    # in the restore steps the database comes back first, then the two data zones
    assert restore.index("postgres-<stamp>.dump") < restore.index("raw-<stamp>.tar.gz") < restore.index("clean-<stamp>.tar.gz")


def test_deploy_guide_says_what_has_not_been_verified():
    section = text_of(DEPLOY).split("## What has and has not been verified")[1].lower()
    for admission in ("docker", "caddy", "oracle", "github actions", "python 3.13", "arm"):
        assert admission in section
    assert section.index("not verified") > section.index("verified (")


# --- docs/metrics-local.md ----------------------------------------------------------------------------------

METRICS = DOCS / "metrics-local.md"


def test_metrics_document_opens_by_saying_these_are_local_fixture_numbers_not_production():
    head = "\n".join(text_of(METRICS).splitlines()[:8])
    assert head.startswith("# BharatData metrics")
    assert "local, fixture-based numbers" in head and "NOT production measurements" in head
    assert "python scripts/metrics.py --demo --latency" in head  # how to regenerate it


def test_metrics_document_states_its_method_and_its_machine():
    text = text_of(METRICS)
    for part in ("### Method", "### Machine", "timed requests", "keep-alive", "nearest-rank", "Cold:", "Warm:", "loopback", "shared development sandbox"):
        assert part in text, part
    assert "not** how latency grows with dataset size" in text
    assert "Fixture-based sections: section 1 (data); section 2 (latency)." in text


def test_metrics_warm_table_is_internally_consistent():
    text = text_of(METRICS)
    table = text.split("### Warm requests (milliseconds)")[1].split("###")[0]
    rows = [line for line in table.splitlines() if line.startswith("| ") and not line.startswith("| scenario") and "---" not in line]
    assert len(rows) == 5 and "baseline: `GET /health`" in rows[0]
    for row in rows:
        cells = [c.strip() for c in row.strip("|").split("|")]
        n, low, p50, p95, high, mean = int(cells[1]), *(float(c) for c in cells[2:])
        assert n == 200 and 0 < low <= p50 <= p95 <= high and low <= mean <= high, row
    baseline = float(rows[0].strip("|").split("|")[3])
    assert all(float(r.strip("|").split("|")[3]) > baseline for r in rows[1:])  # a rows request costs more than /health


def test_metrics_document_matches_what_the_seed_does_and_never_prints_a_bare_zero_for_missing_data():
    text = text_of(METRICS)
    assert text.count("| created |") == 3 and text.count("| unchanged |") == 2  # the five seeded fetches
    data = text.split("## 2.")[0]
    assert "n/a" not in data.split("| dataset |")[1].split("\n\n")[0]  # these two datasets do have data, so no n/a cells
    assert "100.0% (5 of 5)" in data  # and the success rate is shown with its numerator and denominator


def test_the_package_python_range_covers_what_the_readme_and_ci_promise():
    requires = tomllib.loads(text_of(REPO_ROOT / "pyproject.toml"))["project"]["requires-python"]
    assert requires == ">=3.12"
