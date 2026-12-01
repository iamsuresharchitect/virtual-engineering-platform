"""Workflow 2: resize a sandbox instance (stop, modify instance type, start).

Three writes executed as one approved sequence. If the instance was running it
is stopped, resized and started again (downtime). If it was stopped it is
resized and left stopped. Any failed or ambiguous step stops the sequence and
escalates; there is no automatic rollback.
"""
from __future__ import annotations

import re
from ..config import Settings
from .base import ExecContext, StepFailed, StepRecord, Workflow

TYPE_RE = re.compile(r"^[a-z][a-z0-9]*\.[a-z0-9]+$")


class ResizeInstance(Workflow):
    id = "resize-sandbox-instance"
    title = "Resize a sandbox instance"
    operation = "ResizeInstance"
    write_calls = ("ec2:StopInstances", "ec2:ModifyInstanceAttribute", "ec2:StartInstances")
    runbook_file = "runbook_ec2_resize.md"
    agent_brief = ("Workflow: resize one in-scope sandbox instance to another instance type. Confirm the target type "
                   "with the requester if it is missing, check it is on the allowlist and different from the current "
                   "type, look at utilisation to judge whether the change makes sense, and state the downtime risk.")
    plan_param_schema = {
        "target_instance_type": {"type": "string", "description": "The instance type to change to, e.g. t3.medium"},
    }

    def bind_parameters(self, agent_params, instance, settings: Settings, reader=None):
        target = str(agent_params.get("target_instance_type", "")).strip()
        if not TYPE_RE.match(target):
            raise ValueError(f"'{target}' is not a valid instance type")
        if target not in settings.allowed_instance_types:
            raise ValueError(f"{target} is not on the allowlisted instance types")
        current = instance.get("InstanceType")
        if target == current:
            raise ValueError(f"instance is already {current}")
        state = instance["State"]["Name"]
        if state not in ("running", "stopped"):
            raise ValueError(f"instance is {state}; resize needs running or stopped")
        # Live facts bound into the approval and re-checked by the gateway.
        return {"target_instance_type": target, "current_instance_type": current, "initial_state": state}

    def approval_conditions(self, parameters):
        return [f"instance type must still be {parameters['current_instance_type']}",
                f"instance must still be {parameters['initial_state']}",
                f"target type {parameters['target_instance_type']} must still be allowlisted"]

    def prechecks(self, parameters, instance, settings: Settings, reader=None):
        reasons = []
        if set(parameters) != {"target_instance_type", "current_instance_type", "initial_state"}:
            return ["resize parameters are not the bound set"]
        if parameters["target_instance_type"] not in settings.allowed_instance_types:
            reasons.append(f"{parameters['target_instance_type']} is not an allowlisted instance type")
        if instance.get("InstanceType") != parameters["current_instance_type"]:
            reasons.append(f"instance type changed since approval (now {instance.get('InstanceType')})")
        if instance["State"]["Name"] != parameters["initial_state"]:
            reasons.append(f"instance is {instance['State']['Name']}, approval condition requires {parameters['initial_state']}")
        return reasons

    def execute(self, instance_id, parameters, ctx: ExecContext):
        target = parameters["target_instance_type"]
        was_running = parameters["initial_state"] == "running"

        if was_running:
            r = ctx.writer.stop_instance(instance_id)
            ctx.steps.append(StepRecord("stop", "StopInstances", r["request_id"], {"current_state": r["current_state"]}))
            ctx.audit("write.executed", {"step": "1/3 stop", "operation": "StopInstances", "resource_id": instance_id,
                                         "aws_request_id": r["request_id"]})
            state = ctx.wait_for_state(instance_id, "stopped")
            if state != "stopped":
                raise StepFailed(f"instance did not reach stopped (last seen {state}); resize not attempted")

        r = ctx.writer.modify_instance_type(instance_id, target)
        ctx.steps.append(StepRecord("modify", "ModifyInstanceAttribute", r["request_id"], {"instance_type": target}))
        ctx.audit("write.executed", {"step": "2/3 modify" if was_running else "1/1 modify", "operation": "ModifyInstanceAttribute",
                                     "resource_id": instance_id, "instance_type": target, "aws_request_id": r["request_id"]})

        if was_running:
            r = ctx.writer.start_instance(instance_id)
            ctx.steps.append(StepRecord("start", "StartInstances", r["request_id"], {"current_state": r["current_state"]}))
            ctx.audit("write.executed", {"step": "3/3 start", "operation": "StartInstances", "resource_id": instance_id,
                                         "aws_request_id": r["request_id"]})

    def postchecks(self, instance_id, parameters, ctx):
        expect = parameters["initial_state"]
        checks = self.status_postchecks(instance_id, ctx, expect)
        observed_type = ctx.last_observed.get("type")  # type: ignore[attr-defined]
        checks.insert(0, {"name": f"instance type {parameters['target_instance_type']}", "observed": observed_type,
                          "passed": observed_type == parameters["target_instance_type"]})
        return checks


def find_instance_type(text: str) -> str | None:
    m = re.search(r"\b([a-z][a-z0-9]{1,5}\.(?:nano|micro|small|medium|large|xlarge|\d+xlarge))\b", text.lower())
    return m.group(1) if m else None

