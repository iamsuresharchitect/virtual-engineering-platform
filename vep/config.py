"""Platform configuration.

Everything that bounds what the platform may touch (account, region, target tag,
allowlisted operation) lives here and in IAM, never in prompts or runbooks.
"""
from __future__ import annotations

import json
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    # Sandbox boundary
    sandbox_account_id: str = "111122223333"
    region: str = "us-east-1"
    target_tag_key: str = "vep-poc"
    target_tag_value: str = "true"
    do_not_start_tag_key: str = "vep-do-not-start"

    # Workflows the platform will accept. Each one is a module in vep/workflows.
    # The PoC pilot is website-triage; the other three are its building blocks, also usable on their own.
    enabled_workflows: tuple[str, ...] = ("website-triage", "restore-stopped-sandbox-server", "resize-sandbox-instance",
                                          "restart-sandbox-service")
    # Instance types the resize workflow may change to (gateway and IAM both enforce this)
    allowed_instance_types: tuple[str, ...] = ("t3.micro", "t3.small", "t3.medium", "t3.large")
    # Services the restart workflow may restart (gateway and the VEP-RestartService SSM document both enforce this)
    allowed_services: tuple[str, ...] = ("W3SVC", "Spooler", "LanmanServer", "nginx", "queue-consumer", "report-worker")
    # SSM documents owned by the sandbox account (see infra/ssm)
    ssm_status_document: str = "VEP-GetServiceStatus"
    ssm_restart_document: str = "VEP-RestartService"

    # AWS access: "simulated" (built-in fake sandbox) or "aws" (real sandbox account)
    aws_mode: str = "simulated"
    aws_read_profile: str | None = None
    aws_read_role_arn: str | None = None
    aws_write_role_arn: str | None = None

    # Agent reasoning: "claude", "heuristic" or "auto" (claude when credentials exist)
    brain: str = "auto"
    model: str = "claude-opus-5-5"
    agent_max_turns: int = 12

    # Governance
    approval_validity_minutes: int = 60
    approval_signing_key: str = field(default="", repr=False)
    postcheck_timeout_seconds: float = 300.0
    postcheck_poll_seconds: float = 10.0

    # Storage
    data_dir: Path = Path("./data")
    users_file: Path = Path("./config/users.json")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "vep.sqlite3"


def _signing_key(data_dir: Path) -> str:
    env = os.environ.get("VEP_APPROVAL_SIGNING_KEY")
    if env:
        return env
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file = data_dir / "approval_signing.key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)
    return key_file.read_text().strip()


def load_settings(config_file: str | os.PathLike | None = None, **overrides) -> Settings:
    """Load settings from an optional JSON file, then VEP_* env vars, then overrides."""
    values: dict = {}
    path = Path(config_file or os.environ.get("VEP_CONFIG", "config/settings.json"))
    if path.exists():
        values.update(json.loads(path.read_text()))
    env_map = {
        "VEP_SANDBOX_ACCOUNT_ID": "sandbox_account_id",
        "VEP_REGION": "region",
        "VEP_AWS_MODE": "aws_mode",
        "VEP_AWS_READ_PROFILE": "aws_read_profile",
        "VEP_AWS_READ_ROLE_ARN": "aws_read_role_arn",
        "VEP_AWS_WRITE_ROLE_ARN": "aws_write_role_arn",
        "VEP_BRAIN": "brain",
        "VEP_MODEL": "model",
        "VEP_DATA_DIR": "data_dir",
        "VEP_USERS_FILE": "users_file",
        "VEP_APPROVAL_VALIDITY_MINUTES": "approval_validity_minutes",
        "VEP_ENABLED_WORKFLOWS": "enabled_workflows",
        "VEP_ALLOWED_INSTANCE_TYPES": "allowed_instance_types",
        "VEP_ALLOWED_SERVICES": "allowed_services",
    }
    for env, key in env_map.items():
        if os.environ.get(env):
            values[key] = os.environ[env]
    values.update(overrides)
    for key in ("data_dir", "users_file"):
        if key in values:
            values[key] = Path(values[key])
    if "approval_validity_minutes" in values:
        values["approval_validity_minutes"] = int(values["approval_validity_minutes"])
    for key in ("enabled_workflows", "allowed_instance_types", "allowed_services"):
        if key in values and isinstance(values[key], (list, str)):
            v = values[key]
            values[key] = tuple(v.split(",") if isinstance(v, str) else v)
    data_dir = values.get("data_dir", Settings.data_dir)
    if not values.get("approval_signing_key"):
        values["approval_signing_key"] = _signing_key(Path(data_dir))
    s = Settings(**values)
    if s.aws_mode not in ("simulated", "aws"):
        raise ValueError("aws_mode must be 'simulated' or 'aws'")
    from .workflows import REGISTRY

    unknown = set(s.enabled_workflows) - set(REGISTRY)
    if unknown:
        raise ValueError(f"unknown workflows in enabled_workflows: {sorted(unknown)}")
    return s
