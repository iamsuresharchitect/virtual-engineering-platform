"""AWS access is split into two narrow interfaces with distinct identities.

ReadBackend  - used by the agent's read adapters (agent read role).
WriteBackend - used only by the policy gateway's write adapter (executor role).
The agent orchestrator is never given a WriteBackend.
"""
from __future__ import annotations

from typing import Any, Protocol


class AmbiguousWriteOutcome(Exception):
    """The write may or may not have happened. Never retried; the task escalates."""


class ReadBackend(Protocol):
    def caller_account(self) -> str: ...
    def region(self) -> str: ...
    def describe_instances(self, instance_ids: list[str] | None = None, tag_filters: dict[str, str] | None = None) -> list[dict[str, Any]]: ...
    def describe_instance_status(self, instance_ids: list[str]) -> list[dict[str, Any]]: ...
    def describe_volumes(self, volume_ids: list[str]) -> list[dict[str, Any]]: ...
    def cpu_utilization(self, instance_id: str, hours: int) -> list[dict[str, Any]]: ...
    def ssm_instance_info(self, instance_id: str) -> dict[str, Any] | None:
        """SSM agent registration: {PingStatus, PlatformType, AgentVersion} or None if not managed."""
        ...
    def service_status(self, instance_id: str, service_name: str) -> dict[str, Any]:
        """Run the read-only status document. Returns {service, status, platform, command_id}.
        status is one of running | stopped | failed | not-found | unknown."""
        ...


class WriteBackend(Protocol):
    def caller_account(self) -> str: ...
    def region(self) -> str: ...
    def start_instance(self, instance_id: str) -> dict[str, Any]:
        """Returns {request_id, previous_state, current_state}. Raises AmbiguousWriteOutcome."""
        ...
    def stop_instance(self, instance_id: str) -> dict[str, Any]:
        """Returns {request_id, previous_state, current_state}. Raises AmbiguousWriteOutcome."""
        ...
    def modify_instance_type(self, instance_id: str, instance_type: str) -> dict[str, Any]:
        """Returns {request_id}. Raises AmbiguousWriteOutcome."""
        ...
    def restart_service(self, instance_id: str, service_name: str) -> dict[str, Any]:
        """Run the allowlisted restart document. Returns {request_id, status, output}. status is the SSM
        invocation status (Success, Failed, ...). Raises AmbiguousWriteOutcome if the outcome is unknown."""
        ...
