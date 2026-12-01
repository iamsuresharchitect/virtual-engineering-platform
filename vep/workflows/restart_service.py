"""Workflow 3: restart a service that is down on a running sandbox server.

One write: SSM SendCommand with the sandbox-owned VEP-RestartService document.
The document itself only accepts allowlisted service names (allowedValues), the
executor role may run no other document, and this module re-checks the live
service state immediately before the write. A failed restart, or a service
that does not stay up, escalates; nothing is retried.
"""
from __future__ import annotations

import re
import time
from typing import Any

from ..aws.base import ReadBackend
from ..config import Settings
from .base import ExecContext, StepFailed, StepRecord, Workflow

SERVICE_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,80}$")
DOWN = ("stopped", "failed")


def _ssm_problem(reader: ReadBackend, instance_id: str) -> tuple[str | None, dict[str, Any] | None]:
    info = reader.ssm_instance_info(instance_id)
    if info is None:
        return "instance is not managed by SSM", None
    if info.get("PingStatus") != "Online":
        return f"SSM agent is {info.get('PingStatus')}, not Online", info
    return None, info


class RestartService(Workflow):
    id = "restart-sandbox-service"
    title = "Restart a stopped service on a sandbox server"
    operation = "RestartService"
    write_calls = ("ssm:SendCommand (document VEP-RestartService only)",)
    runbook_file = "runbook_service_restart.md"
    agent_brief = ("Workflow: a service is down on one in-scope, running sandbox server. Find the server, confirm the "
                   "SSM agent is online, read the service status, check the service is on the allowlist, and propose "
                   "one restart of that one service. If the service is already running, recommend no action. If the "
                   "server itself is stopped, escalate (that is the restore workflow).")
    plan_param_schema = {
        "service_name": {"type": "string", "description": "Exact service name as reported by get_service_status, e.g. W3SVC or nginx"},
    }

    def bind_parameters(self, agent_params, instance, settings: Settings, reader: ReadBackend | None = None):
        name = str(agent_params.get("service_name", "")).strip()
        if not SERVICE_RE.match(name):
            raise ValueError(f"'{name}' is not a valid service name")
        if name not in settings.allowed_services:
            raise ValueError(f"{name} is not on the allowlisted services")
        if instance["State"]["Name"] != "running":
            raise ValueError(f"instance is {instance['State']['Name']}; a service restart needs a running instance")
        if reader is None:
            raise ValueError("cannot verify the service without a read backend")
        problem, info = _ssm_problem(reader, instance["InstanceId"])
        if problem:
            raise ValueError(problem)
        status = reader.service_status(instance["InstanceId"], name)["status"]
        if status not in DOWN:
            raise ValueError(f"service {name} is {status}; only a stopped or failed service is restarted")
        return {"service_name": name, "platform": info["PlatformType"], "observed_status": status}

    def approval_conditions(self, parameters):
        return ["instance must still be running with the SSM agent Online",
                f"service {parameters['service_name']} must still be {' or '.join(DOWN)}",
                f"service {parameters['service_name']} must still be allowlisted"]

    def prechecks(self, parameters, instance, settings: Settings, reader: ReadBackend | None = None):
        if set(parameters) != {"service_name", "platform", "observed_status"}:
            return ["restart parameters are not the bound set"]
        name = parameters["service_name"]
        reasons = []
        if name not in settings.allowed_services:
            reasons.append(f"{name} is not an allowlisted service")
        if instance["State"]["Name"] != "running":
            reasons.append(f"instance is {instance['State']['Name']}, approval condition requires running")
            return reasons
        if reader is None:
            return reasons + ["no read backend to verify the service"]
        try:
            problem, info = _ssm_problem(reader, instance["InstanceId"])
            if problem:
                return reasons + [problem]
            if info.get("PlatformType") != parameters["platform"]:
                reasons.append(f"platform changed since approval (now {info.get('PlatformType')})")
            status = reader.service_status(instance["InstanceId"], name)["status"]
        except Exception as exc:  # noqa: BLE001 - any read failure blocks the write
            return reasons + [f"service status read failed: {type(exc).__name__}"]
        if status not in DOWN:
            reasons.append(f"service {name} is now {status}; approval condition requires stopped or failed")
        return reasons

    def execute(self, instance_id, parameters, ctx: ExecContext):
        name = parameters["service_name"]
        r = ctx.writer.restart_service(instance_id, name)
        ctx.steps.append(StepRecord("restart", "SendCommand:VEP-RestartService", r["request_id"],
                                    {"service_name": name, "status": r["status"]}))
        ctx.audit("write.executed", {"operation": "SendCommand", "document": ctx.settings.ssm_restart_document,
                                     "resource_id": instance_id, "service_name": name,
                                     "ssm_command_id": r["request_id"], "command_status": r["status"]})
        if r["status"] != "Success":
            raise StepFailed(f"restart command ended {r['status']}: {r.get('output', '')[:200]}")

    def postchecks(self, instance_id, parameters, ctx):
        name = parameters["service_name"]
        checks = self.status_postchecks(instance_id, ctx, "running")
        deadline = time.monotonic() + ctx.settings.postcheck_timeout_seconds
        status = "unknown"
        while True:
            try:
                status = ctx.reader.service_status(instance_id, name)["status"]
            except Exception as exc:  # noqa: BLE001
                status = f"unreadable ({type(exc).__name__})"
            if status == "running" or time.monotonic() >= deadline:
                break
            ctx.sleep(ctx.settings.postcheck_poll_seconds)
        # Re-read once more after a poll interval: a service that crashes straight back is not a success.
        if status == "running":
            ctx.sleep(ctx.settings.postcheck_poll_seconds)
            try:
                status = ctx.reader.service_status(instance_id, name)["status"]
            except Exception as exc:  # noqa: BLE001
                status = f"unreadable ({type(exc).__name__})"
        checks.insert(0, {"name": f"service {name} running", "observed": status, "passed": status == "running"})
        return checks


def find_service_name(text: str, allowed: tuple[str, ...]) -> str | None:
    lowered = " " + re.sub(r"[^a-z0-9_.@-]+", " ", text.lower()) + " "
    hits = [s for s in allowed if f" {s.lower()} " in lowered]
    return hits[0] if len(hits) == 1 else None
