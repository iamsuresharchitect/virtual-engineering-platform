"""Wire a Platform from Settings."""
from __future__ import annotations

import os
from typing import Any

from .config import Settings
from .identity import UserDirectory
from .service import Platform
from .store import Store

_SIMULATED: dict[str, Any] = {}


def make_backends(settings: Settings):
    if settings.aws_mode == "simulated":
        from .aws.simulated import SimulatedSandbox

        sb = _SIMULATED.setdefault(str(settings.data_dir.resolve()), SimulatedSandbox(account=settings.sandbox_account_id,
                                                                                      region=settings.region))
        return sb.reader(), sb.writer
    from .aws.real import BotoRead, BotoWrite

    if not settings.aws_write_role_arn:
        raise ValueError("aws mode needs VEP_AWS_WRITE_ROLE_ARN: the executor role only the gateway assumes")
    reader = BotoRead(settings.region, profile=settings.aws_read_profile, role_arn=settings.aws_read_role_arn,
                      status_document=settings.ssm_status_document)
    # Created lazily, per write, only by the gateway.
    return reader, lambda: BotoWrite(settings.region, role_arn=settings.aws_write_role_arn, profile=settings.aws_read_profile,
                                     restart_document=settings.ssm_restart_document)


def make_brain(settings: Settings):
    choice = settings.brain
    if choice == "auto":
        has_creds = any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"))
        choice = "claude" if has_creds else "heuristic"
    if choice == "claude":
        from .agent.claude_brain import ClaudeBrain
        from .knowledge import load_knowledge

        return ClaudeBrain(load_knowledge(), model=settings.model, max_turns=settings.agent_max_turns,
                           fallbacks=os.environ.get("VEP_MODEL_FALLBACKS", "1") != "0")
    if choice == "heuristic":
        from .agent.heuristic_brain import HeuristicBrain

        return HeuristicBrain()
    raise ValueError("brain must be claude, heuristic or auto")


def build_platform(settings: Settings, **kwargs) -> Platform:
    reader, writer_factory = make_backends(settings)
    return Platform(
        settings=settings,
        store=Store(settings.db_path),
        users=UserDirectory(settings.users_file),
        reader=reader,
        writer_factory=writer_factory,
        brain=kwargs.pop("brain", None) or make_brain(settings),
        **kwargs,
    )
