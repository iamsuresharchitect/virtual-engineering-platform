"""Workflow registry."""
from __future__ import annotations

from .base import ExecContext, StepFailed, StepRecord, Workflow
from .resize_instance import ResizeInstance
from .restart_service import RestartService
from .restore_server import RestoreStoppedServer
from .website_triage import WebsiteTriage

REGISTRY: dict[str, Workflow] = {w.id: w for w in (WebsiteTriage(), RestoreStoppedServer(), ResizeInstance(), RestartService())}
DEFAULT_WORKFLOW = RestoreStoppedServer.id


class UnknownWorkflow(Exception):
    pass


def get_workflow(workflow_id: str) -> Workflow:
    try:
        return REGISTRY[workflow_id]
    except KeyError:
        raise UnknownWorkflow(f"unknown workflow '{workflow_id}'") from None


__all__ = ["REGISTRY", "DEFAULT_WORKFLOW", "get_workflow", "UnknownWorkflow", "Workflow", "ExecContext", "StepFailed", "StepRecord"]
