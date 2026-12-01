"""DV-080: the production stack (compose.prod.yaml, deploy/Caddyfile, deploy/pg-backup.sh).

These are static checks of the files the owner deploys, plus one real run of the backup script
against Postgres. The deploy itself (HTTPS on the public URL, the reboot test) is the owner's step
in deploy/RUNBOOK.md.
"""

import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psycopg
import pytest
import yaml
from psycopg.conninfo import conninfo_to_dict

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "compose.yaml"
PROD = ROOT / "compose.prod.yaml"
CADDYFILE = ROOT / "deploy" / "Caddyfile"
BACKUP_SCRIPT = ROOT / "deploy" / "pg-backup.sh"
ENV_EXAMPLE = ROOT / ".env.example"
CONFIG = ROOT / "contracts" / "config.yaml"

SECRETS = {
    "POSTGRES_PASSWORD",
    "ANTHROPIC_API_KEY",
    "HINDSIGHT_API_KEY",
    "SLACK_SIGNING_SECRET",
    "SLACK_BOT_TOKEN",
    "HINDSIGHT_API_LLM_API_KEY",
}


class _ComposeLoader(yaml.SafeLoader):
    """SafeLoader that understands Compose's `!reset` and `!override` merge tags."""


def _tagged(loader: yaml.SafeLoader, node: yaml.Node) -> dict[str, object]:
    if isinstance(node, yaml.SequenceNode):
        return {"__tag__": node.tag, "value": loader.construct_sequence(node)}
    if isinstance(node, yaml.MappingNode):
        return {"__tag__": node.tag, "value": loader.construct_mapping(node)}
    return {"__tag__": node.tag, "value": loader.construct_scalar(node)}


_ComposeLoader.add_constructor("!reset", _tagged)
_ComposeLoader.add_constructor("!override", _tagged)


def _load(path: Path) -> dict[str, Any]:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_ComposeLoader)  # noqa: S506


def _services() -> tuple[dict[str, Any], dict[str, Any]]:
    return _load(BASE)["services"], _load(PROD)["services"]


def _env_example() -> dict[str, str]:
    values = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def test_only_caddy_publishes_ports() -> None:
    base, prod = _services()
    for name in set(base) | set(prod):
        ports = prod.get(name, {}).get("ports", base.get(name, {}).get("ports"))
        if name == "caddy":
            assert ports == ["80:80", "443:443", "443:443/udp"]
        elif ports is not None:
            assert ports == {"__tag__": "!reset", "value": []}, f"{name} still publishes {ports}"


def test_every_service_restarts_and_has_limits() -> None:
    base, prod = _services()
    for name in set(base) | set(prod):
        service = {**base.get(name, {}), **prod.get(name, {})}
        assert service.get("restart") == "unless-stopped", name
        limits = prod[name]["deploy"]["resources"]["limits"]
        assert limits["memory"] and limits["cpus"], name


def test_memory_limits_fit_the_box() -> None:
    _, prod = _services()
    units = {"M": 1, "G": 1024}
    total_mb = sum(
        int(s["deploy"]["resources"]["limits"]["memory"][:-1])
        * units[s["deploy"]["resources"]["limits"]["memory"][-1]]
        for s in prod.values()
    )
    assert total_mb <= 11 * 1024, f"{total_mb} MB of limits leaves too little of 12 GB for the OS"


def test_probeable_services_have_healthchecks() -> None:
    base, prod = _services()
    # api and web inherit their image HEALTHCHECK; the loop-only helpers have no probe.
    for name in ("postgres", "redis", "caddy", "worker", "pg-backup", "hindsight"):
        check = {**base.get(name, {}).get("healthcheck", {}), **prod[name].get("healthcheck", {})}
        assert check.get("test") and not check.get("disable"), name


def test_caddy_routes_api_and_web_without_stripping_the_prefix() -> None:
    text = CADDYFILE.read_text(encoding="utf-8")
    directives = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "handle_path" not in directives
    api = text.index("handle /delphisvision/api/*")
    web = text.index("handle @app")
    assert api < web, "the API block must come first so /delphisvision/api never reaches Next.js"
    assert re.search(r"@app path /delphisvision /delphisvision/\*", text)
    api_block = text[api:web]
    assert "reverse_proxy api:8000" in api_block
    assert "flush_interval -1" in api_block  # SSE unbuffered
    assert "encode" not in api_block  # never compress event streams
    assert "reverse_proxy web:3000" in text[web:]
    assert "www.{$DV_DOMAIN:richardslin.com}" in text


def test_env_example_documents_every_variable_with_no_secret_values() -> None:
    documented = _env_example()
    referenced = set()
    for path in (BASE, PROD, CONFIG):
        referenced |= set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", path.read_text(encoding="utf-8")))
    referenced |= set(re.findall(r"_env: ([A-Z_]+)", CONFIG.read_text(encoding="utf-8")))
    missing = referenced - set(documented)
    assert not missing, f".env.example is missing {sorted(missing)}"
    assert SECRETS <= set(documented)
    assert all(documented[name] == "" for name in SECRETS)


def _major(version_text: str) -> int:
    """`pg_dump (PostgreSQL) 16.15 (Ubuntu ...)` -> 16."""
    match = re.search(r"\(PostgreSQL\) (\d+)", version_text)
    return int(match.group(1)) if match else 0


def test_backup_script_dumps_and_rotates(db_url: str, tmp_path: Path) -> None:
    if shutil.which("pg_dump") is None or shutil.which("pg_restore") is None:
        pytest.skip("pg_dump not installed")
    with psycopg.connect(db_url) as conn:
        server_major = conn.info.server_version // 10000
        conn.execute("CREATE TABLE backup_probe (id int)")
        conn.execute("INSERT INTO backup_probe VALUES (42)")
    client = subprocess.run(["pg_dump", "--version"], capture_output=True, text=True, check=True)
    if _major(client.stdout) < server_major:
        pytest.skip("local pg_dump is older than the server; production uses the server image")

    stale = tmp_path / "delphisvision-20000101T000000Z.dump"
    stale.write_bytes(b"old")
    old = time.time() - 30 * 86400
    os.utime(stale, (old, old))

    params = conninfo_to_dict(db_url)
    env = {
        **os.environ,
        "BACKUP_DIR": str(tmp_path),
        "BACKUP_KEEP_DAYS": "14",
        "PGHOST": str(params.get("host", "127.0.0.1")),
        "PGPORT": str(params.get("port", "5432")),
        "PGUSER": str(params["user"]),
        "PGDATABASE": str(params["dbname"]),
    }
    if params.get("password"):
        env["PGPASSWORD"] = str(params["password"])
    result = subprocess.run(
        ["sh", str(BACKUP_SCRIPT), "once"], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr

    dumps = sorted(tmp_path.glob("delphisvision-*.dump"))
    assert len(dumps) == 1 and dumps[0] != stale, "the stale dump is rotated out, a new one written"
    assert not list(tmp_path.glob("*.partial"))
    listing = subprocess.run(
        ["pg_restore", "--list", str(dumps[0])], capture_output=True, text=True, check=True
    )
    assert "backup_probe" in listing.stdout
