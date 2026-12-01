"""A simulated sandbox account for demos and tests without AWS credentials.

It models the instance states, stop reasons, tags, volumes and status checks
that the pilot workflow reasons about. Each scenario instance exists to drive
one acceptance test from the design.
"""
from __future__ import annotations

import copy
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import AmbiguousWriteOutcome

ACCOUNT = "111122223333"
REGION = "us-east-1"


def _inst(iid, name, app, state, *, tags=None, reason="", reason_code=None, vols=None, itype="t3.micro",
          poc=True, owner="cloudops-sandbox", start_behavior="ok", platform="Linux", ssm="Online",
          services=None, restart_behavior="ok"):
    t = {"Name": name, "App": app, "Owner": owner}
    if poc:
        t["vep-poc"] = "true"
    t.update(tags or {})
    return {
        "InstanceId": iid,
        "InstanceType": itype,
        "State": state,
        "Tags": t,
        "StateTransitionReason": reason,
        "StateReason": {"Code": reason_code, "Message": reason_code} if reason_code else None,
        "LaunchTime": "2026-11-01T09:00:00+00:00",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "Volumes": vols or [f"vol-{iid[2:]}"],
        "_start_behavior": start_behavior,  # ok | impaired | ambiguous
        "_stop_behavior": "ok",  # ok | stuck | ambiguous
        "_platform": platform,  # Linux | Windows
        "_ssm": ssm,  # Online | ConnectionLost | None (not managed)
        "_services": dict(services or {}),  # name -> running | stopped | failed
        "_restart_behavior": restart_behavior,  # ok | fails_again | command_failed | ambiguous
    }


def default_world() -> dict[str, Any]:
    instances = [
        # 1. Normal case: user stopped it last night; safe to start.
        _inst("i-0a1b2c3d4e5f60001", "billing-api-01", "billing-api", "stopped",
              tags={"vep-services": "nginx"}, services={"nginx": "running"},
              reason="User initiated (2026-11-29 22:14:03 GMT)", reason_code="Client.UserInitiatedShutdown"),
        # 2. Already running: no start needed.
        _inst("i-0a1b2c3d4e5f60002", "reporting-01", "reporting", "running",
              tags={"vep-services": "nginx"}, services={"nginx": "running"}),
        # 3. Ambiguous: two stopped instances for the same app.
        _inst("i-0a1b2c3d4e5f60003", "inventory-01", "inventory", "stopped",
              reason="User initiated (2026-11-28 18:02:11 GMT)", reason_code="Client.UserInitiatedShutdown"),
        _inst("i-0a1b2c3d4e5f60004", "inventory-02", "inventory", "stopped",
              reason="User initiated (2026-11-28 18:05:40 GMT)", reason_code="Client.UserInitiatedShutdown"),
        # 4. Do-not-start tag set by the owner.
        _inst("i-0a1b2c3d4e5f60005", "legacy-crm-01", "legacy-crm", "stopped",
              tags={"vep-do-not-start": "true", "vep-do-not-start-reason": "Data migration in progress until 2026-12-05"},
              reason="User initiated (2026-11-20 08:00:00 GMT)", reason_code="Client.UserInitiatedShutdown"),
        # 5. Stopped by a scheduler; a start will be undone by the next scheduled stop.
        _inst("i-0a1b2c3d4e5f60006", "hr-portal-01", "hr-portal", "stopped",
              tags={"vep-schedule": "office-hours-utc-0800-1800"},
              reason="Scheduled stop by instance-scheduler (2026-11-29 18:00:00 GMT)", reason_code="Client.UserInitiatedShutdown"),
        # 6. Starts, but the instance status check fails afterwards (postcheck failure).
        _inst("i-0a1b2c3d4e5f60007", "search-indexer-01", "search-indexer", "stopped",
              reason="User initiated (2026-11-29 12:30:00 GMT)", reason_code="Client.UserInitiatedShutdown",
              start_behavior="impaired"),
        # 7. Root volume in error state: prerequisite fails, escalate without start.
        _inst("i-0a1b2c3d4e5f60008", "media-transcoder-01", "media-transcoder", "stopped",
              reason="Server.InternalError (2026-11-29 03:11:52 GMT)", reason_code="Server.InternalError",
              vols=["vol-0a1b2c3d4e5f60008"]),
        # 9. Resize candidates: an oversized idle server, and a busy small one.
        _inst("i-0a1b2c3d4e5f60010", "report-builder-01", "report-builder", "running", itype="t3.large",
              tags={"vep-services": "report-worker"}, services={"report-worker": "stopped"}),
        _inst("i-0a1b2c3d4e5f60011", "api-gateway-01", "api-gateway", "running", itype="t3.small",
              tags={"vep-services": "nginx"}, services={"nginx": "running"}),
        # 10. Service restart candidates.
        _inst("i-0a1b2c3d4e5f60012", "web-portal-01", "web-portal", "running", platform="Windows",
              tags={"vep-services": "W3SVC"}, services={"W3SVC": "stopped", "Spooler": "running", "MSSQLSERVER": "running"}),
        _inst("i-0a1b2c3d4e5f60013", "queue-worker-01", "queue-worker", "running",
              tags={"vep-services": "queue-consumer"}, services={"queue-consumer": "failed", "nginx": "running"}, restart_behavior="fails_again"),
        _inst("i-0a1b2c3d4e5f60014", "file-share-01", "file-share", "running", platform="Windows", ssm="ConnectionLost",
              tags={"vep-services": "LanmanServer"},
              services={"LanmanServer": "stopped"}),
        # 8. NOT part of the POC (no vep-poc tag): invisible to reads, blocked at the gateway.
        _inst("i-0f9e8d7c6b5a40009", "payments-core-01", "payments-core", "stopped", poc=False, owner="payments",
              reason="User initiated (2026-11-29 20:00:00 GMT)", reason_code="Client.UserInitiatedShutdown"),
    ]
    volumes = {}
    for inst in instances:
        for v in inst["Volumes"]:
            volumes[v] = {"VolumeId": v, "State": "in-use", "Size": 30, "Attachments": [inst["InstanceId"]]}
    volumes["vol-0a1b2c3d4e5f60008"]["State"] = "error"
    return {"instances": {i["InstanceId"]: i for i in instances}, "volumes": volumes, "polls": {}, "write_log": []}


class SimulatedSandbox:
    """Shared world behind two facades with different 'identities'."""

    def __init__(self, world: dict[str, Any] | None = None, account: str = ACCOUNT, region: str = REGION):
        self.world = world or default_world()
        self.account = account
        self._region = region
        self._lock = threading.Lock()

    # ---- read facade
    def reader(self) -> "SimulatedRead":
        return SimulatedRead(self)

    def writer(self) -> "SimulatedWrite":
        return SimulatedWrite(self)

    def _advance(self, iid: str) -> None:
        """Pending/stopping instances settle after one observation."""
        inst = self.world["instances"][iid]
        if inst["State"] == "pending":
            inst["State"] = "running"
        elif inst["State"] == "stopping" and inst["_stop_behavior"] != "stuck":
            inst["State"] = "stopped"


def _public(inst: dict[str, Any]) -> dict[str, Any]:
    out = {k: copy.deepcopy(v) for k, v in inst.items() if not k.startswith("_")}
    out["Tags"] = [{"Key": k, "Value": v} for k, v in inst["Tags"].items()]
    out["State"] = {"Name": inst["State"]}
    out["BlockDeviceMappings"] = [{"DeviceName": f"/dev/xvd{chr(97 + n)}", "Ebs": {"VolumeId": v}} for n, v in enumerate(inst["Volumes"])]
    del out["Volumes"]
    return out


class SimulatedRead:
    def __init__(self, sb: SimulatedSandbox):
        self.sb = sb

    def caller_account(self) -> str:
        return self.sb.account

    def region(self) -> str:
        return self.sb._region

    def describe_instances(self, instance_ids=None, tag_filters=None):
        with self.sb._lock:
            out = []
            for iid, inst in self.sb.world["instances"].items():
                if instance_ids and iid not in instance_ids:
                    continue
                if tag_filters and any(inst["Tags"].get(k) != v for k, v in tag_filters.items()):
                    continue
                self.sb._advance(iid)
                out.append(_public(inst))
            return out

    def describe_instance_status(self, instance_ids):
        with self.sb._lock:
            out = []
            for iid in instance_ids:
                inst = self.sb.world["instances"].get(iid)
                if not inst:
                    continue
                self.sb._advance(iid)
                if inst["State"] != "running":
                    continue  # AWS only reports status for running instances by default
                impaired = inst["_start_behavior"] == "impaired"
                out.append({
                    "InstanceId": iid,
                    "InstanceState": {"Name": inst["State"]},
                    "SystemStatus": {"Status": "ok"},
                    "InstanceStatus": {"Status": "impaired" if impaired else "ok",
                                       "Details": [{"Name": "reachability", "Status": "failed" if impaired else "passed"}]},
                    "Events": [],
                })
            return out

    def describe_volumes(self, volume_ids):
        with self.sb._lock:
            return [copy.deepcopy(self.sb.world["volumes"][v]) for v in volume_ids if v in self.sb.world["volumes"]]

    def cpu_utilization(self, instance_id, hours):
        now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        inst = self.sb.world["instances"].get(instance_id)
        running = inst and inst["State"] == "running"
        load = {"report-builder": 3.1, "api-gateway": 88.4}.get(inst["Tags"].get("App"), 12.5) if inst else 0.0
        return [{"Timestamp": (now - timedelta(hours=h)).isoformat(), "Average": load if running else 0.0}
                for h in range(min(hours, 24), 0, -1)] if inst else []


    def ssm_instance_info(self, instance_id):
        with self.sb._lock:
            inst = self.sb.world["instances"].get(instance_id)
            if not inst or not inst["_ssm"]:
                return None
            ping = inst["_ssm"] if inst["State"] == "running" else "ConnectionLost"
            return {"InstanceId": instance_id, "PingStatus": ping, "PlatformType": inst["_platform"], "AgentVersion": "3.3.1142.0"}

    def service_status(self, instance_id, service_name):
        with self.sb._lock:
            inst = self.sb.world["instances"].get(instance_id)
            if not inst or inst["Tags"].get("vep-poc") != "true":
                raise PermissionError(f"AccessDenied: read role may not run commands on {instance_id}")
            if inst["State"] != "running" or inst["_ssm"] != "Online":
                raise ConnectionError(f"InvalidInstanceId: {instance_id} is not reachable by SSM")
            cmd = str(uuid.uuid4())
            self.sb.world["polls"].setdefault("ssm_status", []).append(cmd)
            return {"service": service_name, "status": inst["_services"].get(service_name, "not-found"),
                    "platform": inst["_platform"], "command_id": cmd}


class SimulatedWrite:
    def __init__(self, sb: SimulatedSandbox):
        self.sb = sb

    def caller_account(self) -> str:
        return self.sb.account

    def region(self) -> str:
        return self.sb._region

    def start_instance(self, instance_id: str) -> dict[str, Any]:
        with self.sb._lock:
            inst = self.sb.world["instances"].get(instance_id)
            if inst is None:
                raise ValueError(f"InvalidInstanceID.NotFound: {instance_id}")
            # Mirror the IAM condition on the executor role: only tagged instances.
            if inst["Tags"].get("vep-poc") != "true":
                raise PermissionError(f"UnauthorizedOperation: executor role may not start {instance_id}")
            request_id = str(uuid.uuid4())
            self.sb.world["write_log"].append({"op": "StartInstances", "instance_id": instance_id, "request_id": request_id})
            if inst["_start_behavior"] == "ambiguous":
                raise AmbiguousWriteOutcome(f"Connection reset after sending StartInstances (request {request_id})")
            prev = inst["State"]
            if prev == "stopped":
                inst["State"] = "pending"
            return {"request_id": request_id, "previous_state": prev, "current_state": inst["State"]}

    def _guard(self, instance_id: str, op: str) -> dict[str, Any]:
        inst = self.sb.world["instances"].get(instance_id)
        if inst is None:
            raise ValueError(f"InvalidInstanceID.NotFound: {instance_id}")
        if inst["Tags"].get("vep-poc") != "true":
            raise PermissionError(f"UnauthorizedOperation: executor role may not {op} {instance_id}")
        return inst

    def stop_instance(self, instance_id: str) -> dict[str, Any]:
        with self.sb._lock:
            inst = self._guard(instance_id, "stop")
            request_id = str(uuid.uuid4())
            self.sb.world["write_log"].append({"op": "StopInstances", "instance_id": instance_id, "request_id": request_id})
            if inst["_stop_behavior"] == "ambiguous":
                raise AmbiguousWriteOutcome(f"Timed out waiting for StopInstances response (request {request_id})")
            prev = inst["State"]
            if prev == "running":
                inst["State"] = "stopping"
            return {"request_id": request_id, "previous_state": prev, "current_state": inst["State"]}

    def modify_instance_type(self, instance_id: str, instance_type: str) -> dict[str, Any]:
        with self.sb._lock:
            inst = self._guard(instance_id, "modify")
            if inst["State"] != "stopped":
                raise ValueError(f"IncorrectInstanceState: {instance_id} is {inst['State']}, must be stopped")
            request_id = str(uuid.uuid4())
            self.sb.world["write_log"].append({"op": "ModifyInstanceAttribute", "instance_id": instance_id,
                                               "instance_type": instance_type, "request_id": request_id})
            inst["InstanceType"] = instance_type
            return {"request_id": request_id}

    def restart_service(self, instance_id: str, service_name: str) -> dict[str, Any]:
        with self.sb._lock:
            inst = self._guard(instance_id, "run commands on")
            if inst["State"] != "running" or inst["_ssm"] != "Online":
                raise ValueError(f"InvalidInstanceId: {instance_id} is not reachable by SSM")
            request_id = str(uuid.uuid4())
            self.sb.world["write_log"].append({"op": "SendCommand:VEP-RestartService", "instance_id": instance_id,
                                               "service_name": service_name, "request_id": request_id})
            behavior = inst["_restart_behavior"]
            if behavior == "ambiguous":
                raise AmbiguousWriteOutcome(f"Command {request_id} still InProgress when the wait timed out")
            if service_name not in inst["_services"]:
                return {"request_id": request_id, "status": "Failed", "output": f"Service {service_name} not found"}
            if behavior == "command_failed":
                return {"request_id": request_id, "status": "Failed", "output": "Restart-Service: service did not start"}
            # fails_again: the restart is accepted, but the service crashes again shortly after
            inst["_services"][service_name] = "failed" if behavior == "fails_again" else "running"
            return {"request_id": request_id, "status": "Success", "output": f"{service_name} restarted"}
