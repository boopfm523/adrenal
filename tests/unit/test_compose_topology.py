from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from scripts.check_compose_topology import validate


def _config(*, production: bool) -> dict[str, Any]:
    host = "100.64.0.10" if production else "127.0.0.1"
    port = 443 if production else 8080
    target = 443 if production else 80
    environment = {"HC_ENVIRONMENT": "prod" if production else "dev"}
    return {
        "services": {
            "caddy": {
                "ports": [{"host_ip": host, "published": str(port), "target": target}],
                "volumes": [
                    {"target": "/etc/caddy/Caddyfile", "read_only": True},
                    {"target": "/run/tailscale-certs", "read_only": True},
                ],
            },
            "api": {"environment": deepcopy(environment)},
            "worker": {"environment": deepcopy(environment)},
            "cleanup-worker": {
                "environment": deepcopy(environment),
                "networks": {"hc-cleanup": None},
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "volumes": [
                    {"target": "/data/uploads"},
                    {"target": "/data/reports"},
                ],
            },
            "postgres": {"networks": {"hc-internal": None, "hc-cleanup": None, "hc-garmin": None}},
            "redis": {},
            "ollama": {"profiles": ["container-ollama"]},
            "document-worker": {
                "network_mode": "none",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
            },
        },
        "networks": {"hc-cleanup": {"internal": True}, "hc-garmin": {}},
    }


def test_accepts_loopback_development_and_tailnet_production() -> None:
    assert validate(_config(production=False), production=False) == []
    assert validate(_config(production=True), production=True) == []


def test_base_compose_defaults_to_host_native_ollama() -> None:
    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert services["ollama"]["profiles"] == ["container-ollama"]
    for name in ("api", "worker"):
        endpoint = services[name]["environment"]["HC_OLLAMA_BASE_URL"]
        assert "host.docker.internal:11434" in endpoint
        assert services[name]["environment"]["HC_OLLAMA_KEEP_ALIVE_S"] == (
            "${HC_OLLAMA_KEEP_ALIVE_S:-300}"
        )


def test_api_receives_the_same_garmin_schedule_defaults_as_the_isolated_worker() -> None:
    root = Path(__file__).resolve().parents[2]
    base = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    overlay = yaml.safe_load((root / "deploy/garmin.compose.yml").read_text(encoding="utf-8"))
    api_environment = base["services"]["api"]["environment"]
    worker_environment = overlay["services"]["garmin-worker"]["environment"]

    for name in ("HC_GARMIN_SYNC_HOUR_LOCAL", "HC_GARMIN_SYNC_INTERVAL_HOURS"):
        assert api_environment[name] == worker_environment[name]


def test_base_topology_preserves_the_garmin_database_path_without_the_worker() -> None:
    config = _config(production=False)
    assert "garmin-worker" not in config["services"]
    assert validate(config, production=False) == []

    config["services"]["postgres"]["networks"].pop("hc-garmin")
    assert (
        "postgres must always join hc-garmin so routine updates preserve worker access"
        in validate(config, production=False)
    )


def _mcp_service() -> dict[str, Any]:
    return {
        "profiles": ["mcp"],
        "environment": {"HC_ANALYST_DATABASE_URL": "", "HC_MCP_ALLOW_TEXT": "false"},
        "ports": [{"host_ip": "127.0.0.1", "published": "8766", "target": 8766}],
        "networks": {"hc-internal": None},
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
    }


def test_accepts_the_loopback_only_mcp_server_and_rejects_widening() -> None:
    for production in (False, True):
        config = deepcopy(_config(production=production))
        config["services"]["mcp"] = _mcp_service()
        assert validate(config, production=production) == []

    config = deepcopy(_config(production=False))
    mcp = _mcp_service()
    mcp["ports"][0]["host_ip"] = "0.0.0.0"  # noqa: S104 - the rejected binding under test
    mcp["profiles"] = []
    mcp["read_only"] = False
    mcp["networks"] = {"hc-internal": None, "hc-garmin": None}
    mcp["environment"]["HC_DATABASE_URL"] = "synthetic-placeholder"
    config["services"]["mcp"] = mcp
    errors = validate(config, production=False)
    assert "mcp must publish exactly one port on 127.0.0.1" in errors
    assert "mcp must require the mcp profile" in errors
    assert "mcp must be read-only" in errors
    assert "mcp must use only hc-internal" in errors
    assert "mcp must not receive HC_DATABASE_URL" in errors
    assert "only caddy may publish ports" not in errors

    mcp["ports"].append({"host_ip": "127.0.0.1", "published": "8767", "target": 8767})
    assert "mcp must publish exactly one port on 127.0.0.1" in validate(config, production=False)


def test_base_compose_publishes_mcp_only_on_loopback_behind_a_profile() -> None:
    root = Path(__file__).resolve().parents[2]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    mcp = compose["services"]["mcp"]

    assert mcp["profiles"] == ["mcp"]
    assert mcp["ports"] == ["127.0.0.1:8766:8766"]
    assert mcp["networks"] == ["hc-internal"]
    assert mcp["user"] == "10001:10001"
    assert mcp["read_only"] is True
    assert mcp["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert mcp["command"][:3] == ["python", "-m", "healthcurve.mcp_server"]
    assert "--container" in mcp["command"]
    assert "--allow-text" not in mcp["command"]
    assert mcp["environment"] == {
        "HC_ANALYST_DATABASE_URL": "${HC_ANALYST_DATABASE_URL:-}",
        "HC_MCP_ALLOW_TEXT": "${HC_MCP_ALLOW_TEXT:-false}",
        "HC_ANALYST_TEXT_DATABASE_URL": "${HC_ANALYST_TEXT_DATABASE_URL:-}",
    }


def test_rejects_public_or_lan_production_binding() -> None:
    config = _config(production=True)
    config["services"]["caddy"]["ports"][0]["host_ip"] = "192.168.1.5"
    assert "production caddy must bind a Tailscale IPv4" in validate(config, production=True)


def test_rejects_a_second_publisher_and_writable_certificates() -> None:
    config = _config(production=True)
    config["services"]["postgres"]["ports"] = [{"published": "5432"}]
    config["services"]["caddy"]["volumes"][1]["read_only"] = False
    errors = validate(config, production=True)
    assert "only caddy may publish ports" in errors
    assert "postgres must not publish ports" in errors
    assert "Tailscale certificates must be mounted read-only" in errors


def test_rejects_non_production_application_policy() -> None:
    config = deepcopy(_config(production=True))
    config["services"]["worker"]["environment"]["HC_ENVIRONMENT"] = "dev"
    errors = validate(config, production=True)
    assert "worker must run in the prod environment" in errors


def test_rejects_cleanup_worker_external_access_or_credential_expansion() -> None:
    config = deepcopy(_config(production=False))
    cleanup = config["services"]["cleanup-worker"]
    cleanup["networks"] = {"hc-internal": None}
    cleanup["environment"]["HC_TELEGRAM_BOT_TOKEN"] = "synthetic-placeholder"
    config["networks"]["hc-cleanup"]["internal"] = False
    config["services"]["postgres"]["networks"] = {"hc-internal": None}
    errors = validate(config, production=False)
    assert "cleanup-worker must use only hc-cleanup" in errors
    assert "cleanup-worker must not receive HC_TELEGRAM_BOT_TOKEN" in errors
    assert "hc-cleanup network must be internal-only" in errors
    assert "postgres must join hc-cleanup for cleanup-worker database access" in errors


def test_accepts_isolated_garmin_worker_and_rejects_secret_expansion() -> None:
    config = deepcopy(_config(production=False))
    config["services"]["garmin-worker"] = {
        "environment": {
            "HC_DATABASE_URL": "synthetic-placeholder",
            "HC_GARMIN_ENABLED": "true",
            "HC_GARMIN_TOKEN_STORE": "/run/secrets/garmin",
        },
        "networks": {"hc-garmin": None},
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "volumes": [{"target": "/run/secrets/garmin"}],
    }
    assert validate(config, production=False) == []

    config["services"]["garmin-worker"]["environment"]["HC_TELEGRAM_BOT_TOKEN"] = (
        "synthetic-placeholder"
    )
    config["services"]["garmin-worker"]["networks"] = {"hc-internal": None}
    config["services"]["garmin-worker"]["volumes"].append({"target": "/data/uploads"})
    errors = validate(config, production=False)
    assert "garmin-worker must use only hc-garmin" in errors
    assert "garmin-worker may mount only its token directory" in errors
    assert "garmin-worker must not receive HC_TELEGRAM_BOT_TOKEN" in errors


def test_backup_worker_credential_copy_mount_survives_container_restarts() -> None:
    """hc-6tsh: a tmpfs without an owner and mode comes back root-only on restart."""
    root = Path(__file__).resolve().parents[2]
    overlay = yaml.safe_load(
        (root / "deploy/google-drive-backup.compose.yml").read_text(encoding="utf-8")
    )
    worker = overlay["services"]["backup-worker"]
    target = worker["environment"]["HC_BACKUP_OFFSITE_CREDENTIAL_WRITABLE_DIR"]

    assert f"{target}:uid=10001,gid=10001,mode=0700" in worker["tmpfs"]
    assert all(volume["target"] != target for volume in worker["volumes"])
