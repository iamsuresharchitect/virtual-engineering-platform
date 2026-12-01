"""PoC pilot: website down or slow triage.

A user reports a website problem. The agent checks the overall health of the
server behind the site (EC2 state, status checks, volumes, CPU, SSM agent) and
the status of the site's predefined services (instance tag `vep-services`),
then proposes ONE corrective action from a closed set:

  start           - the server is stopped          (delegates to RestoreStoppedServer)
  restart_service - a predefined service is down   (delegates to RestartService)
  resize          - the server is overloaded       (delegates to ResizeInstance)

Whatever the action, the approval binds it and the plan's operation names the
real write (StartInstances, RestartService, ResizeInstance). The policy gateway
runs the chosen action's own prechecks, write sequence and postchecks. The
triage layer adds no new write path.
"""
from __future__ import annotations

from typing import Any

from ..aws.base import ReadBackend
from ..config import Settings
from .base import ExecContext, Workflow, tags_of
from .resize_instance import ResizeInstance
from .restart_service import RestartService
from .restore_server import RestoreStoppedServer

SERVICES_TAG = "vep-services"

ACTIONS: dict[str, Workflow] = {
    "start": RestoreStoppedServer(),
    "restart_service": RestartService(),
    "resize": ResizeInstance(),
}
# Which agent parameter each action needs (the others must be null).
ACTION_PARAM = {"start": None, "restart_service": "service_name", "resize": "target_instance_type"}


def predefined_services(instance: dict[str, Any]) -> list[str]:
    raw = tags_of(instance).get(SERVICES_TAG, "")
    return [s.strip() for s in raw.split(",") if s.strip()]


class WebsiteTriage(Workflow):
    id = "website-triage"
    title = "Website down or slow: triage and fix"
    operation = "WebsiteTriageFix"
    write_calls = tuple(c for wf in ACTIONS.values() for c in wf.write_calls)
    runbook_file = "runbook_website_triage.md"
    agent_brief = ("Workflow: a user reported that a website is down or slow. Find the server behind the site, check "
                   "its overall health with check_server_health (state, status checks, volumes, CPU, SSM agent and the "
                   "site's predefined services), then choose at most ONE corrective action: start a stopped server, "
                   "restart one predefined service that is down, or resize an overloaded server to the next "
                   "allowlisted type. If the server looks healthy, or the fault is outside these actions, escalate "
                   "with what you found.")
    plan_param_schema = {
        "action": {"type": "string", "enum": list(ACTIONS), "description": "The one corrective action"},
        "service_name": {"type": ["string", "null"], "description": "For restart_service: the predefined service to restart; otherwise null"},
        "target_instance_type": {"type": ["string", "null"], "description": "For resize: the allowlisted type to change to; otherwise null"},
    }

    @staticmethod
    def _action(parameters: dict[str, Any]) -> tuple[str, Workflow, dict[str, Any]]:
        action = parameters.get("action")
        if action not in ACTIONS:
            raise ValueError(f"unknown triage action '{action}'")
        inner = {k: v for k, v in parameters.items() if k != "action"}
        return action, ACTIONS[action], inner

    def operation_for(self, parameters: dict[str, Any]) -> str:
        return ACTIONS[parameters["action"]].operation

    def bind_parameters(self, agent_params, instance, settings: Settings, reader: ReadBackend | None = None):
        action = agent_params.get("action")
        if action not in ACTIONS:
            raise ValueError(f"'{action}' is not one of the triage actions {sorted(ACTIONS)}")
        needed = ACTION_PARAM[action]
        for key in ("service_name", "target_instance_type"):
            if key != needed and agent_params.get(key) not in (None, ""):
                raise ValueError(f"{key} must be null for action {action}")
        if needed and not agent_params.get(needed):
            raise ValueError(f"action {action} needs {needed}")
        if action == "resize" and instance["State"]["Name"] != "running":
            raise ValueError("triage resizes only a running, overloaded server")
        if action == "restart_service" and agent_params["service_name"] not in predefined_services(instance):
            raise ValueError(f"{agent_params['service_name']} is not one of this site's predefined services "
                             f"({', '.join(predefined_services(instance)) or 'none tagged'})")
        inner = ACTIONS[action].bind_parameters({needed: agent_params[needed]} if needed else {}, instance, settings,
                                                reader=reader)
        return {"action": action, **inner}

    def approval_conditions(self, parameters):
        action, wf, inner = self._action(parameters)
        return [f"triage action {action}", *wf.approval_conditions(inner)]

    def prechecks(self, parameters, instance, settings: Settings, reader: ReadBackend | None = None):
        try:
            action, wf, inner = self._action(parameters)
        except ValueError as exc:
            return [str(exc)]
        reasons = wf.prechecks(inner, instance, settings, reader=reader)
        if action == "restart_service" and inner.get("service_name") not in predefined_services(instance):
            reasons.append(f"{inner.get('service_name')} is no longer a predefined service for this site")
        return reasons

    def execute(self, instance_id, parameters, ctx: ExecContext):
        _, wf, inner = self._action(parameters)
        wf.execute(instance_id, inner, ctx)

    def postchecks(self, instance_id, parameters, ctx):
        action, wf, inner = self._action(parameters)
        checks = wf.postchecks(instance_id, inner, ctx)
        if action != "restart_service":
            # After a start or resize, the site's predefined services must be up too.
            inst = ctx.reader.describe_instances(instance_ids=[instance_id])
            services = predefined_services(inst[0]) if inst else []
            if services and checks and all(c["passed"] for c in checks):
                for name in services:
                    try:
                        status = ctx.reader.service_status(instance_id, name)["status"]
                    except Exception as exc:  # noqa: BLE001
                        status = f"unreadable ({type(exc).__name__})"
                    checks.append({"name": f"service {name} running", "observed": status, "passed": status == "running"})
        return checks
