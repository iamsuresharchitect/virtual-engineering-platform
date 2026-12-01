"""Workflow 1: restore a stopped sandbox server (EC2 StartInstances)."""
from __future__ import annotations

from typing import Any

from ..config import Settings
from .base import ExecContext, StepRecord, Workflow


class RestoreStoppedServer(Workflow):
    id = "restore-stopped-sandbox-server"
    title = "Restore a stopped sandbox server"
    operation = "StartInstances"
    write_calls = ("ec2:StartInstances",)
    runbook_file = "runbook_ec2_start.md"
    agent_brief = ("Workflow: restore a stopped sandbox server. If the right action is to start one stopped, in-scope "
                   "instance, submit a plan for it; otherwise ask, recommend no action, or escalate.")
    plan_param_schema: dict[str, Any] = {}

    def bind_parameters(self, agent_params, instance, settings, reader=None):
        if instance["State"]["Name"] != "stopped":
            raise ValueError(f"instance is {instance['State']['Name']}; this workflow only starts stopped instances")
        return {}

    def approval_conditions(self, parameters):
        return ["instance must still be in stopped state"]

    def prechecks(self, parameters, instance, settings: Settings, reader=None):
        reasons = []
        if parameters:
            reasons.append("StartInstances takes no extra parameters in this workflow")
        if instance["State"]["Name"] != "stopped":
            reasons.append(f"target is {instance['State']['Name']}, approval condition requires stopped")
        return reasons

    def execute(self, instance_id, parameters, ctx: ExecContext):
        result = ctx.writer.start_instance(instance_id)
        ctx.steps.append(StepRecord("start", "StartInstances", result["request_id"],
                                    {"previous_state": result["previous_state"], "current_state": result["current_state"]}))
        ctx.audit("write.executed", {"operation": "StartInstances", "resource_id": instance_id,
                                     "aws_request_id": result["request_id"], "previous_state": result["previous_state"],
                                     "current_state": result["current_state"]})

    def postchecks(self, instance_id, parameters, ctx):
        return self.status_postchecks(instance_id, ctx, "running")

