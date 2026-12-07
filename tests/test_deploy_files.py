"""Static checks on the spark deployment files (nothing is built or started)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy" / "compose.yaml"
DOC = ROOT / "docs" / "operations" / "deploy.md"


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def test_files_exist():
    for name in ("Dockerfile", "compose.yaml", ".env.example"):
        assert (ROOT / "deploy" / name).is_file(), name
    assert DOC.is_file()


def test_services(compose):
    assert {"library", "mcp", "cloudflared"} <= set(compose["services"])


def test_named_data_volume(compose):
    vols = compose["services"]["library"]["volumes"]
    assert any(str(v).endswith(":/data") for v in vols)
    mount = next(v for v in vols if str(v).endswith(":/data"))
    assert "culture-library-data" in mount
    assert "culture-library-data" in compose["volumes"]


@pytest.mark.parametrize("svc", ["library", "mcp", "cloudflared"])
def test_restart_and_healthcheck(compose, svc):
    s = compose["services"][svc]
    assert s["restart"] == "unless-stopped"
    hc = s["healthcheck"]
    interval = int(str(hc["interval"]).rstrip("s"))
    retries = int(hc["retries"])
    start = int(str(hc.get("start_period", "0s")).rstrip("s"))
    assert start + interval * retries <= 120


@pytest.mark.parametrize("svc", ["library", "mcp"])
def test_ports_bound_to_loopback_default(compose, svc):
    ports = compose["services"][svc]["ports"]
    assert ports
    for p in ports:
        assert str(p).startswith("${LIBRARY_PUBLISH_BIND:-127.0.0.1}:"), p


def test_mcp_never_public(compose):
    # cloudflared is the only public path; it has no ports and MCP is not its target.
    cf = compose["services"]["cloudflared"]
    assert "ports" not in cf
    text = COMPOSE.read_text(encoding="utf-8")
    assert "8797" in text
    doc = DOC.read_text(encoding="utf-8")
    assert not re.search(r"--service\s+http://mcp", doc)
    assert "--service http://library:8796" in doc


def test_cloudflared_only_in_remote_profile(compose):
    assert compose["services"]["cloudflared"]["profiles"] == ["remote"]
    for name, svc in compose["services"].items():
        if name != "cloudflared":
            assert "profiles" not in svc, name
    assert "cloudflared" not in compose["services"]["mcp"].get("depends_on", {})


def test_mcp_reaches_library_by_service_name(compose):
    env = compose["services"]["mcp"]["environment"]
    assert env["CULTURE_LIBRARY_URL"] == "http://library:8796"


def test_no_literal_secrets():
    for path in (COMPOSE, ROOT / "deploy" / ".env.example", ROOT / "deploy" / "Dockerfile"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"clk_[A-Za-z0-9]{8,}", text), path
        assert not re.search(r"eyJ[A-Za-z0-9_-]{20,}", text), path
        for line in text.splitlines():
            m = re.match(r"\s*(?:export\s+)?\w*(TOKEN|KEY|SECRET)\w*\s*[:=]\s*(\S+)", line)
            if m and not line.lstrip().startswith("#"):
                assert m.group(2) in ('""', "''") or m.group(2).startswith("${"), line


def test_doc_has_cultureflare_dry_run():
    doc = DOC.read_text(encoding="utf-8")
    cmd = re.search(r"^cultureflare remote-login setup .*?(?=^```)", doc, re.M | re.S)
    assert cmd, "no cultureflare setup command"
    first = cmd.group(0)
    assert "--hostname library.culture.dev" in first
    assert "--service http://library:8796" in first
    assert "--allow" in first
    assert "--shushu" in first
    assert "--tunnel-name" in first
    assert "--apply" not in first, "first command must be the dry run"
    assert "--apply" in doc
    assert "127.0.0.1" not in re.search(r"--service \S+", first).group(0)


def test_doc_verification_steps():
    doc = DOC.read_text(encoding="utf-8")
    for needle in ("401", "302", "/api/health", "keys mint --name ops --scope admin", "grant run"):
        assert needle in doc, needle


INIT_SQL = ROOT / "deploy" / "postgres-init" / "01-library.sql"


def test_postgres_service(compose):
    pg = compose["services"]["postgres"]
    assert pg["image"] == "pgvector/pgvector:pg17"
    assert "ports" not in pg
    assert pg["restart"] == "unless-stopped"
    assert any("culture-library-pgdata" in str(v) for v in pg["volumes"])
    assert "culture-library-pgdata" in compose["volumes"]
    assert "pg_isready" in " ".join(pg["healthcheck"]["test"])
    assert "127.0.0.1" in " ".join(pg["healthcheck"]["test"])  # not the init-time socket


def test_postgres_has_room_for_parallel_index_builds(compose):
    # Docker's default /dev/shm is 64 MB; a parallel HNSW build over the live vectors needs
    # about 1 GB of shared memory and fails with DiskFull without it (plan risk r7).
    shm = str(compose["services"]["postgres"].get("shm_size", ""))
    assert shm.lower() in {"1g", "1gb", "2g", "2gb"}


def test_library_waits_for_healthy_postgres(compose):
    dep = compose["services"]["library"]["depends_on"]["postgres"]
    assert dep["condition"] == "service_healthy"
    env = compose["services"]["library"]["environment"]
    assert env["CULTURE_LIBRARY_PG_HOST"] == "postgres"
    assert env["CULTURE_LIBRARY_PG_DATABASE"] == "culture_library"
    assert env["CULTURE_LIBRARY_PG_USER"] == "culture_library"
    assert "POSTGRES_PASSWORD" not in env  # the library never gets the superuser password


def test_postgres_init_script_shape():
    sql = INIT_SQL.read_text(encoding="utf-8")
    assert "NOSUPERUSER" in sql
    assert "NOCREATEROLE" in sql
    assert "NOCREATEDB" in sql
    assert "LC_COLLATE 'C'" in sql
    assert "OWNER culture_library" in sql
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    assert ":'apppw'" in sql
    assert "\\getenv apppw CULTURE_LIBRARY_PG_PASSWORD" in sql


def test_postgres_overlay_publishes_on_loopback_only():
    overlay = yaml.safe_load((ROOT / "deploy" / "compose.pg-loopback.yaml").read_text("utf-8"))
    assert set(overlay["services"]) == {"postgres"}
    assert set(overlay["services"]["postgres"]) == {"ports"}
    (port,) = overlay["services"]["postgres"]["ports"]
    # The bind address is a literal: no variable can move it off loopback.
    assert re.fullmatch(r"127\.0\.0\.1:\$\{LIBRARY_PG_PUBLISH_PORT:-55433\}:5432", port), port


def test_base_compose_still_publishes_no_postgres_port(compose):
    assert "ports" not in compose["services"]["postgres"]


def test_doc_names_the_postgres_overlay_and_its_purpose():
    doc = DOC.read_text(encoding="utf-8")
    assert "compose.pg-loopback.yaml" in doc
    assert "culture-chat" in doc
    assert "127.0.0.1:55433" in doc


OVERLAY = "compose.pg-loopback.yaml"
# A command kept as it was run before the overlay existed carries this note within a few
# lines after it (docs/operations/cutover-postgres.md); the note says the overlay is required.
HISTORICAL_MARKER = "before the overlay existed. Today this command needs the"
NOTE_WINDOW = 12
PG_SECRETS = ("POSTGRES_PASSWORD", "CULTURE_LIBRARY_PG_PASSWORD")
# What ``library`` reads at start: without them it cannot reach its database or the gateway.
LIBRARY_SECRETS = ("CULTURE_LIBRARY_PG_PASSWORD", "GATEWAY_API_KEY")
COMPOSE_COMMAND = re.compile(r"docker[ -]+compose\b")


def _compose_header() -> str:
    """The leading comment block of compose.yaml, without the comment markers."""
    lines = []
    for line in COMPOSE.read_text("utf-8").splitlines():
        if not line.startswith("#"):
            break
        lines.append(line[1:])
    return "\n".join(lines)


def _example_env_comments() -> str:
    """The comment lines of deploy/.env.example, without the comment markers."""
    lines = (ROOT / "deploy" / ".env.example").read_text("utf-8").splitlines()
    return "\n".join(line[1:] for line in lines if line.startswith("#"))


def _command_sources() -> list[tuple[str, str]]:
    docs = sorted((ROOT / "docs" / "operations").glob("*.md"))
    sources = [(f"docs/operations/{p.name}", p.read_text("utf-8")) for p in docs]
    return sources + [
        ("deploy/compose.yaml header", _compose_header()),
        ("deploy/.env.example comments", _example_env_comments()),
    ]


def _up_commands(text: str) -> tuple[list[tuple[int, str]], list[str]]:
    """Each ``docker compose ... up`` command (continuations joined) with its line index.

    ``docker-compose`` and more than one space count too; a trailing comment is cut off, so
    naming the overlay or a secret only in a comment does not count.
    """
    lines = text.replace("\\\r\n", " ").replace("\\\n", " ").splitlines()
    ups = []
    for i, line in enumerate(lines):
        command = line.split(" #")[0]
        if COMPOSE_COMMAND.search(command) and " up " in command + " ":
            ups.append((i, command))
    return ups, lines


COMMAND_SOURCES = [pytest.param(name, text, id=name) for name, text in _command_sources()]


@pytest.mark.parametrize("name, text", COMMAND_SOURCES)
def test_every_up_command_in_the_runbook_names_the_postgres_overlay(name, text):
    """An ``up`` without the overlay recreates postgres without its published port."""
    ups, lines = _up_commands(text)
    missing = [
        ln.strip()
        for i, ln in ups
        if OVERLAY not in ln
        and not any(HISTORICAL_MARKER in later for later in lines[i + 1 : i + NOTE_WINDOW])
    ]
    assert missing == [], name


def test_the_overlay_scan_finds_the_commands_it_guards():
    names = [name for name, text in _command_sources() if _up_commands(text)[0]]
    assert "docs/operations/deploy.md" in names
    assert "docs/operations/cutover-postgres.md" in names
    assert "deploy/compose.yaml header" in names


@pytest.mark.parametrize("name, text", COMMAND_SOURCES)
def test_an_up_never_recreates_postgres_without_its_passwords(name, text):
    """``up <service>`` needs ``--no-deps``, else compose may recreate postgres with the empty
    password defaults; an ``up`` of every service, or of postgres itself, must inject both
    Postgres passwords; an ``up`` that names library must inject what library reads."""
    bad = [line.strip() for _, line in _up_commands(text)[0] if _unsafe_up(line)]
    assert bad == [], name


def _unsafe_up(line: str) -> bool:
    args = line.split()
    services = [a for a in args[args.index("up") + 1 :] if not a.startswith("-")]
    needed: tuple[str, ...] = ()
    if not services or "postgres" in services:
        needed += PG_SECRETS
    if "library" in services:
        needed += LIBRARY_SECRETS
    injected = all(f"--inject {key}=" in line for key in needed)
    return not injected or (bool(services) and "--no-deps" not in args)


@pytest.mark.parametrize(
    "command, unsafe",
    [
        ("docker compose -f c.yaml up -d --no-deps postgres", True),
        ("docker-compose -f c.yaml up -d --no-deps postgres", True),
        ("grant run --inject POSTGRES_PASSWORD=A -- docker compose up -d --no-deps postgres", True),
        (
            "grant run --inject POSTGRES_PASSWORD=A --inject CULTURE_LIBRARY_PG_PASSWORD=B -- "
            "docker compose up -d --no-deps --wait postgres",
            False,
        ),
        ("docker compose up -d --no-deps library", True),
        (
            "grant run --inject CULTURE_LIBRARY_PG_PASSWORD=B --inject GATEWAY_API_KEY=K -- "
            "docker compose up -d library",
            True,
        ),
        (
            "grant run --inject CULTURE_LIBRARY_PG_PASSWORD=B --inject GATEWAY_API_KEY=K -- "
            "docker compose up -d --no-deps library mcp",
            False,
        ),
        ("docker compose up -d --no-deps cloudflared", False),
        ("docker compose up -d", True),
    ],
)
def test_what_the_password_guard_refuses(command, unsafe):
    (found,) = _up_commands(command)[0]
    assert _unsafe_up(found[1]) is unsafe


def test_a_comment_does_not_make_an_up_safe():
    text = "docker  compose -f deploy/compose.yaml up -d  # with compose.pg-loopback.yaml"
    ((_, command),) = _up_commands(text)[0]
    assert OVERLAY not in command


def test_the_example_env_file_names_the_postgres_port_setting():
    assert "LIBRARY_PG_PUBLISH_PORT" in (ROOT / "deploy" / ".env.example").read_text("utf-8")
