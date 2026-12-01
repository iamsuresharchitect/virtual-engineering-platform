"""Workflow plug-in contract.

A workflow bundles everything that is specific to one kind of engineering task:
its runbook, the parameters its plan carries, the extra prechecks the policy
gateway must run, the deterministic write sequence, and the postchecks.
Everything else (intake, agent loop, approvals, gateway checks, audit) is
shared platform code.

Adding a workflow = one module here + a runbook in vep/knowledge + IAM for its
writes + tests. It must also be listed in Settings.enabled_workflows.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..aws.base import ReadBackend, WriteBackend
from ..config import Settings


class StepFailed(Exception):
    """A write step was refused or did not reach its expected state. Nothing is retried."""


@dataclass
class StepRecord:
    name: str
    operation: str
    request_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecContext:
    settings: Settings
    reader: ReadBackend
    writer: WriteBackend
    sleep: Callable[[float], None]
    audit: Callable[[str, dict[str, Any]], None]
    steps: list[StepRecord] = field(default_factory=list)

    def wait_for_state(self, instance_id: str, wanted: str) -> str:
        """Poll until the instance reaches `wanted` or the timeout passes. Returns the last state seen."""
        deadline = time.monotonic() + self.settings.postcheck_timeout_seconds
        while True:
            found = self.reader.describe_instances(instance_ids=[instance_id])
            state = found[0]["State"]["Name"] if found else "unknown"
            if state == wanted or time.monotonic() >= deadline:
                return state
            self.sleep(self.settings.postcheck_poll_seconds)


def tags_of(inst: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in inst.get("Tags") or []}


class Workflow:
    """Base class. Subclasses set the class attributes and implement the hooks."""

    id: str = ""
    title: str = ""
    operation: str = ""            # the name the approval binds, e.g. StartInstances
    write_calls: tuple[str, ...] = ()  # AWS API calls the executor role needs
    runbook_file: str = ""
    agent_brief: str = ""          # one paragraph for the agent's system prompt
    # JSON-schema properties the agent supplies in submit_plan, beyond the common fields
    plan_param_schema: dict[str, Any] = {}

    def operation_for(self, parameters: dict[str, Any]) -> str:
        """The write the approval names. Fixed per workflow, except where a workflow chooses between actions."""
        return self.operation

    # ---- plan building (backend, deterministic)
    def bind_parameters(self, agent_params: dict[str, Any], instance: dict[str, Any], settings: Settings,
                        reader: ReadBackend | None = None) -> dict[str, Any]:
        """Validate the agent's parameters and bind live facts the gateway will re-check. Raise ValueError to reject."""
        return {}

    def approval_conditions(self, parameters: dict[str, Any]) -> list[str]:
        return []

    # ---- gateway hooks (deterministic, no LLM)
    def prechecks(self, parameters: dict[str, Any], instance: dict[str, Any], settings: Settings,
                  reader: ReadBackend | None = None) -> list[str]:
        """Return denial reasons based on the live instance, immediately before the write."""
        return []

    def execute(self, instance_id: str, parameters: dict[str, Any], ctx: ExecContext) -> None:
        """Perform the allowlisted write sequence. Append StepRecords. Raise StepFailed or AmbiguousWriteOutcome."""
        raise NotImplementedError

    def postchecks(self, instance_id: str, parameters: dict[str, Any], ctx: ExecContext) -> list[dict[str, Any]]:
        raise NotImplementedError

    # ---- helpers shared by workflows
    @staticmethod
    def status_postchecks(instance_id: str, ctx: ExecContext, expect_state: str = "running") -> list[dict[str, Any]]:
        deadline = time.monotonic() + ctx.settings.postcheck_timeout_seconds
        last: dict[str, Any] = {}
        while True:
            inst = ctx.reader.describe_instances(instance_ids=[instance_id])
            state = inst[0]["State"]["Name"] if inst else "unknown"
            statuses = ctx.reader.describe_instance_status([instance_id]) if state == "running" else []
            sys_s = statuses[0]["SystemStatus"]["Status"] if statuses else "not-reported"
            ins_s = statuses[0]["InstanceStatus"]["Status"] if statuses else "not-reported"
            last = {"state": state, "system": sys_s, "instance": ins_s, "type": inst[0].get("InstanceType") if inst else None}
            if expect_state != "running":
                settled = state == expect_state
            else:
                settled = state == "running" and sys_s not in ("initializing", "not-reported") and ins_s not in ("initializing", "not-reported")
            if settled or time.monotonic() >= deadline:
                break
            ctx.sleep(ctx.settings.postcheck_poll_seconds)
        checks = [{"name": f"state {expect_state}", "observed": last["state"], "passed": last["state"] == expect_state}]
        if expect_state == "running":
            checks += [
                {"name": "system status ok", "observed": last["system"], "passed": last["system"] == "ok"},
                {"name": "instance status ok", "observed": last["instance"], "passed": last["instance"] == "ok"},
            ]
        ctx.last_observed = last  # type: ignore[attr-defined]
        return checks
