"""The agent's tool surface.

Read tools are typed, allowlisted adapters over the ReadBackend. They enforce
sandbox scope themselves (account, region, vep-poc tag) regardless of what the
model asks for, and redact their output before it reaches the model.

Proposal tools (submit_plan, request_clarification, recommend_no_action,
escalate) do not change anything: they hand a proposal to the backend, which
validates it and owns the state transition.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..audit import redact
from ..aws.base import ReadBackend
from ..config import Settings
from ..workflows import DEFAULT_WORKFLOW, Workflow, get_workflow

INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
SERVICE_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,80}$")
MAX_TOOL_OUTPUT_CHARS = 6000


class ToolRefused(Exception):
    """A read the adapter will not perform (out of scope or invalid input)."""


def _tags(inst: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in inst.get("Tags") or []}


def _summary(inst: dict[str, Any]) -> dict[str, Any]:
    tags = _tags(inst)
    return {
        "instance_id": inst["InstanceId"],
        "name": tags.get("Name"),
        "app": tags.get("App"),
        "owner": tags.get("Owner"),
        "state": inst["State"]["Name"],
        "instance_type": inst.get("InstanceType"),
    }


@dataclass
class Proposal:
    kind: str  # plan | clarification | no_action | escalation
    payload: dict[str, Any]


@dataclass
class ToolBox:
    """Everything the agent can do. Note: there is no write capability here."""

    settings: Settings
    reader: ReadBackend
    workflow: Workflow = field(default_factory=lambda: get_workflow(DEFAULT_WORKFLOW))
    on_call: Callable[[str, dict[str, Any], Any], None] = lambda name, args, result: None
    observed_instances: set[str] = field(default_factory=set)
    proposal: Proposal | None = None

    # ------------------------------------------------------------------ scope
    def _check_account(self) -> None:
        acct = self.reader.caller_account()
        if acct != self.settings.sandbox_account_id or self.reader.region() != self.settings.region:
            raise ToolRefused(
                f"read identity is in account {acct}/{self.reader.region()}, not the approved sandbox; refusing all reads"
            )

    def _in_scope(self, inst: dict[str, Any]) -> bool:
        return _tags(inst).get(self.settings.target_tag_key) == self.settings.target_tag_value

    def _get_in_scope(self, instance_id: str) -> dict[str, Any]:
        if not isinstance(instance_id, str) or not INSTANCE_ID_RE.match(instance_id):
            raise ToolRefused(f"'{instance_id}' is not a valid EC2 instance ID")
        found = self.reader.describe_instances(instance_ids=[instance_id])
        if not found or not self._in_scope(found[0]):
            # Do not reveal anything about out-of-scope resources.
            raise ToolRefused(f"{instance_id} is not an instance in the POC sandbox scope (vep-poc=true)")
        return found[0]

    # ------------------------------------------------------------------ read tools
    def find_instances(self, app: str = "", name: str = "", owner: str = "") -> dict[str, Any]:
        self._check_account()
        filters = {self.settings.target_tag_key: self.settings.target_tag_value}
        found = self.reader.describe_instances(tag_filters=filters)

        def match(value: str | None, wanted: str) -> bool:
            return not wanted or (value or "").lower().find(wanted.lower().strip()) >= 0

        results = [_summary(i) for i in found]
        results = [r for r in results if match(r["app"], app) and match(r["name"], name) and match(r["owner"], owner)]
        for r in results:
            self.observed_instances.add(r["instance_id"])
        return {"scope": f"{self.settings.target_tag_key}={self.settings.target_tag_value}", "count": len(results), "instances": results}

    def describe_instance(self, instance_id: str) -> dict[str, Any]:
        self._check_account()
        inst = self._get_in_scope(instance_id)
        self.observed_instances.add(instance_id)
        out = _summary(inst)
        out.update({
            "tags": _tags(inst),
            "state_transition_reason": inst.get("StateTransitionReason"),
            "state_reason": inst.get("StateReason"),
            "launch_time": inst.get("LaunchTime"),
            "availability_zone": (inst.get("Placement") or {}).get("AvailabilityZone"),
            "volume_ids": [b["Ebs"]["VolumeId"] for b in inst.get("BlockDeviceMappings") or [] if b.get("Ebs")],
        })
        return out

    def get_instance_status(self, instance_id: str) -> dict[str, Any]:
        self._check_account()
        inst = self._get_in_scope(instance_id)
        statuses = self.reader.describe_instance_status([instance_id])
        if not statuses:
            return {"instance_id": instance_id, "state": inst["State"]["Name"],
                    "note": "AWS reports status checks only for running instances"}
        s = statuses[0]
        return {"instance_id": instance_id, "state": s["InstanceState"]["Name"],
                "system_status": s["SystemStatus"]["Status"], "instance_status": s["InstanceStatus"]["Status"],
                "scheduled_events": s.get("Events", [])}

    def get_volumes(self, instance_id: str) -> dict[str, Any]:
        self._check_account()
        inst = self._get_in_scope(instance_id)
        vol_ids = [b["Ebs"]["VolumeId"] for b in inst.get("BlockDeviceMappings") or [] if b.get("Ebs")]
        vols = self.reader.describe_volumes(vol_ids) if vol_ids else []
        return {"instance_id": instance_id, "volumes": [{"volume_id": v["VolumeId"], "state": v["State"], "size_gib": v["Size"]} for v in vols]}

    def get_cpu_utilization(self, instance_id: str, hours: int = 24) -> dict[str, Any]:
        self._check_account()
        self._get_in_scope(instance_id)
        hours = max(1, min(int(hours), 72))
        points = self.reader.cpu_utilization(instance_id, hours)
        avg = round(sum(p["Average"] for p in points) / len(points), 2) if points else None
        return {"instance_id": instance_id, "hours": hours, "datapoints": len(points), "average_cpu_percent": avg,
                "last_points": points[-6:]}

    def get_ssm_status(self, instance_id: str) -> dict[str, Any]:
        self._check_account()
        self._get_in_scope(instance_id)
        info = self.reader.ssm_instance_info(instance_id)
        if info is None:
            return {"instance_id": instance_id, "managed_by_ssm": False}
        return {"instance_id": instance_id, "managed_by_ssm": True, "ping_status": info.get("PingStatus"),
                "platform": info.get("PlatformType"), "agent_version": info.get("AgentVersion")}

    def get_service_status(self, instance_id: str, service_name: str) -> dict[str, Any]:
        self._check_account()
        inst = self._get_in_scope(instance_id)
        if not isinstance(service_name, str) or not SERVICE_RE.match(service_name):
            raise ToolRefused(f"'{service_name}' is not a valid service name")
        if inst["State"]["Name"] != "running":
            raise ToolRefused(f"{instance_id} is {inst['State']['Name']}; service status needs a running instance")
        info = self.reader.ssm_instance_info(instance_id)
        if not info or info.get("PingStatus") != "Online":
            raise ToolRefused(f"SSM agent on {instance_id} is {(info or {}).get('PingStatus', 'not registered')}; "
                              "cannot read service status")
        r = self.reader.service_status(instance_id, service_name)
        return {"instance_id": instance_id, "service_name": service_name, "status": r["status"],
                "platform": r.get("platform"), "allowlisted_for_restart": service_name in self.settings.allowed_services}

    def check_server_health(self, instance_id: str) -> dict[str, Any]:
        """One call for website triage: overall server health plus the site's predefined services."""
        from ..workflows.website_triage import SERVICES_TAG

        self._check_account()
        inst = self._get_in_scope(instance_id)
        self.observed_instances.add(instance_id)
        tags = _tags(inst)
        state = inst["State"]["Name"]
        out: dict[str, Any] = {**_summary(inst), "owner_hold": tags.get(self.settings.do_not_start_tag_key, "").lower() == "true",
                               "stop_reason": inst.get("StateTransitionReason") if state != "running" else None}
        out["status_checks"] = {k: v for k, v in self.get_instance_status(instance_id).items() if k != "instance_id"}
        out["volumes"] = self.get_volumes(instance_id)["volumes"]
        cpu = self.get_cpu_utilization(instance_id, 24)
        out["cpu_average_24h_percent"] = cpu["average_cpu_percent"] if state == "running" else None
        names = [s.strip() for s in tags.get(SERVICES_TAG, "").split(",") if s.strip()]
        out["ssm"] = self.get_ssm_status(instance_id)
        services = []
        for name in names:
            entry = {"service_name": name, "allowlisted_for_restart": name in self.settings.allowed_services}
            if state != "running" or out["ssm"].get("ping_status") != "Online":
                entry["status"] = "not checked (server not running or SSM agent not Online)"
            else:
                try:
                    entry["status"] = self.reader.service_status(instance_id, name)["status"]
                except Exception as exc:  # noqa: BLE001
                    entry["status"] = f"unreadable ({type(exc).__name__})"
            services.append(entry)
        out["predefined_services"] = services or "none defined (no vep-services tag)"
        out["allowed_instance_types"] = list(self.settings.allowed_instance_types)
        return out

    READ_TOOLS = ("check_server_health", "find_instances", "describe_instance", "get_instance_status", "get_volumes", "get_cpu_utilization",
                  "get_ssm_status", "get_service_status")

    # ------------------------------------------------------------------ proposals
    def submit_plan(self, instance_id: str, summary: str, evidence: list[dict[str, str]], risks: list[str],
                    prechecks: list[str], postchecks: list[str], **params: Any) -> dict[str, Any]:
        if instance_id not in self.observed_instances:
            raise ToolRefused("plans may only target an instance you have inspected with describe_instance in this task")
        unexpected = set(params) - set(self.workflow.plan_param_schema)
        missing = set(self.workflow.plan_param_schema) - set(params)
        if unexpected or missing:
            raise ToolRefused(f"plan parameters for this workflow must be exactly {sorted(self.workflow.plan_param_schema)}")
        self.proposal = Proposal("plan", {"instance_id": instance_id, "summary": summary, "evidence": evidence,
                                          "risks": risks, "prechecks": prechecks, "postchecks": postchecks,
                                          "parameters": params})
        return {"status": "received", "note": "The backend will validate the plan and route it for human approval."}

    def request_clarification(self, question: str) -> dict[str, Any]:
        self.proposal = Proposal("clarification", {"question": question})
        return {"status": "received"}

    def recommend_no_action(self, reason: str, evidence: list[dict[str, str]]) -> dict[str, Any]:
        self.proposal = Proposal("no_action", {"reason": reason, "evidence": evidence})
        return {"status": "received"}

    def escalate(self, reason: str, evidence: list[dict[str, str]]) -> dict[str, Any]:
        self.proposal = Proposal("escalation", {"reason": reason, "evidence": evidence})
        return {"status": "received"}

    PROPOSAL_TOOLS = ("submit_plan", "request_clarification", "recommend_no_action", "escalate")

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, args: dict[str, Any]) -> tuple[str, bool]:
        """Run a tool by name. Returns (json_text, is_error). Unknown tools are refused."""
        if name not in self.READ_TOOLS + self.PROPOSAL_TOOLS:
            result, is_error = {"error": f"tool '{name}' is not on the allowlist"}, True
        elif self.proposal is not None:
            result, is_error = {"error": "a proposal was already submitted for this investigation"}, True
        else:
            try:
                result, is_error = getattr(self, name)(**args), False
            except ToolRefused as exc:
                result, is_error = {"error": str(exc)}, True
            except TypeError as exc:
                result, is_error = {"error": f"invalid arguments: {exc}"}, True
        result = redact(result)
        self.on_call(name, args, {"result": result, "is_error": is_error})
        text = json.dumps(result, default=str)
        if len(text) > MAX_TOOL_OUTPUT_CHARS:
            text = text[:MAX_TOOL_OUTPUT_CHARS] + '..."[truncated]"'
        return text, is_error


_EVIDENCE = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "The read tool that produced this fact"},
            "fact": {"type": "string", "description": "The observed fact, stated plainly"},
        },
        "required": ["source", "fact"],
        "additionalProperties": False,
    },
}

_BASE_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "check_server_health",
        "description": "Overall health of one in-scope server in one call: state and stop reason, owner hold, EC2 status "
                       "checks, volumes, 24h average CPU, SSM agent, and the status of the site's predefined services "
                       "(tag vep-services). Start website triage with this.",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}},
                         "required": ["instance_id"], "additionalProperties": False},
    },
    {
        "name": "find_instances",
        "description": "Search POC sandbox EC2 instances (only those tagged vep-poc=true) by App tag, Name or Owner substring. "
                       "Pass empty strings for filters you do not use. Returns id, name, app, owner, state and type.",
        "input_schema": {"type": "object", "properties": {
            "app": {"type": "string"}, "name": {"type": "string"}, "owner": {"type": "string"}},
            "required": ["app", "name", "owner"], "additionalProperties": False},
    },
    {
        "name": "describe_instance",
        "description": "Describe one in-scope instance: state, tags, stop reason (StateTransitionReason, StateReason), "
                       "launch time, AZ and attached volume IDs.",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}},
                         "required": ["instance_id"], "additionalProperties": False},
    },
    {
        "name": "get_instance_status",
        "description": "EC2 system and instance status checks plus scheduled events (only reported for running instances).",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}},
                         "required": ["instance_id"], "additionalProperties": False},
    },
    {
        "name": "get_volumes",
        "description": "State and size of the EBS volumes attached to an in-scope instance.",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}},
                         "required": ["instance_id"], "additionalProperties": False},
    },
    {
        "name": "get_cpu_utilization",
        "description": "Hourly average CPUUtilization from CloudWatch for the last N hours (1-72).",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}, "hours": {"type": "integer"}},
                         "required": ["instance_id", "hours"], "additionalProperties": False},
    },
    {
        "name": "get_ssm_status",
        "description": "Whether the instance is managed by AWS Systems Manager, its agent ping status (Online, "
                       "ConnectionLost) and platform (Windows or Linux).",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"}},
                         "required": ["instance_id"], "additionalProperties": False},
    },
    {
        "name": "get_service_status",
        "description": "Read-only status of one OS service on a running instance with an online SSM agent: running, "
                       "stopped, failed or not-found. Also says whether the service is allowlisted for restart.",
        "input_schema": {"type": "object", "properties": {"instance_id": {"type": "string"},
                                                          "service_name": {"type": "string"}},
                         "required": ["instance_id", "service_name"], "additionalProperties": False},
    },
    {
        "name": "request_clarification",
        "description": "Ask the requesting engineer one specific question when the target or intent is missing or "
                       "ambiguous. Ends the investigation until they answer.",
        "input_schema": {"type": "object", "properties": {"question": {"type": "string"}},
                         "required": ["question"], "additionalProperties": False},
    },
    {
        "name": "recommend_no_action",
        "description": "Conclude that no change is needed (for example the instance is already running), with evidence.",
        "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}, "evidence": _EVIDENCE},
                         "required": ["reason", "evidence"], "additionalProperties": False},
    },
    {
        "name": "escalate",
        "description": "Hand the task back to the engineer: a prerequisite fails, an owner hold exists, the target is out "
                       "of scope, evidence conflicts, the runbook does not cover the case, or the request asks for "
                       "something outside this role.",
        "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}, "evidence": _EVIDENCE},
                         "required": ["reason", "evidence"], "additionalProperties": False},
    },
]


def tool_schemas(workflow: Workflow) -> list[dict[str, Any]]:
    """Read tools + proposal tools, with submit_plan shaped for the task's workflow."""
    props: dict[str, Any] = {
        "instance_id": {"type": "string"},
        "summary": {"type": "string", "description": "Why this change is the right action"},
        "evidence": _EVIDENCE,
        "risks": {"type": "array", "items": {"type": "string"}},
        "prechecks": {"type": "array", "items": {"type": "string"}},
        "postchecks": {"type": "array", "items": {"type": "string"}},
        **workflow.plan_param_schema,
    }
    submit = {
        "name": "submit_plan",
        "description": f"Propose the {workflow.operation} change for exactly one in-scope instance ({workflow.title}). Ends "
                       "the investigation. The plan goes to a human approver; you cannot execute it. Only use after "
                       "describe_instance and the runbook checks.",
        "input_schema": {"type": "object", "properties": props, "required": list(props), "additionalProperties": False},
    }
    return [*_BASE_SCHEMAS[:8], submit, *_BASE_SCHEMAS[8:]]


TOOL_SCHEMAS = tool_schemas(get_workflow(DEFAULT_WORKFLOW))
