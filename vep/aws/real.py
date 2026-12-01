"""Real AWS adapters for the sandbox account.

Two distinct identities:
  * Read session  - from VEP_AWS_READ_PROFILE / VEP_AWS_READ_ROLE_ARN (agent read role).
  * Write session - assumes VEP_AWS_WRITE_ROLE_ARN (executor role) and is created
    only by the policy gateway, immediately before a write.
No retries are configured on the write client: an ambiguous write must escalate.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import AmbiguousWriteOutcome


def _session(profile: str | None, role_arn: str | None, region: str, session_name: str):
    import boto3

    base = boto3.Session(profile_name=profile, region_name=region) if profile else boto3.Session(region_name=region)
    if not role_arn:
        return base
    creds = base.client("sts").assume_role(RoleArn=role_arn, RoleSessionName=session_name, DurationSeconds=900)["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        region_name=region,
    )


def _norm_instance(i: dict[str, Any]) -> dict[str, Any]:
    keep = ("InstanceId", "InstanceType", "State", "Tags", "StateTransitionReason", "StateReason", "LaunchTime",
            "Placement", "BlockDeviceMappings")
    out = {k: i.get(k) for k in keep}
    if isinstance(out.get("LaunchTime"), datetime):
        out["LaunchTime"] = out["LaunchTime"].isoformat()
    out["Placement"] = {"AvailabilityZone": (i.get("Placement") or {}).get("AvailabilityZone")}
    out["BlockDeviceMappings"] = [
        {"DeviceName": b.get("DeviceName"), "Ebs": {"VolumeId": (b.get("Ebs") or {}).get("VolumeId")}}
        for b in i.get("BlockDeviceMappings") or []
    ]
    return out


SERVICE_STATES = {"running", "stopped", "failed", "not-found"}
_TERMINAL = {"Success", "Failed", "Cancelled", "TimedOut", "Cancelling", "DeliveryTimedOut", "ExecutionTimedOut",
             "Undeliverable", "Terminated", "InvalidPlatform", "AccessDenied"}


def _wait_invocation(ssm, command_id: str, instance_id: str, timeout: float, poll: float = 2.0,
                     sleep=time.sleep) -> dict[str, Any] | None:
    """Poll an SSM command invocation until it finishes. Returns None if it did not finish in time."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
            if inv["Status"] in _TERMINAL or inv.get("StatusDetails") in _TERMINAL:
                return inv
        except ssm.exceptions.InvocationDoesNotExist:
            pass  # not registered yet
        if time.monotonic() >= deadline:
            return None
        sleep(poll)


class BotoRead:
    def __init__(self, region: str, profile: str | None = None, role_arn: str | None = None, session=None,
                 status_document: str = "VEP-GetServiceStatus", command_timeout: float = 60.0):
        self._region = region
        self.session = session or _session(profile, role_arn, region, "vep-agent-read")
        self.ec2 = self.session.client("ec2", region_name=region)
        self.cw = self.session.client("cloudwatch", region_name=region)
        self.ssm = self.session.client("ssm", region_name=region)
        self.status_document = status_document
        self.command_timeout = command_timeout

    def caller_account(self) -> str:
        return self.session.client("sts", region_name=self._region).get_caller_identity()["Account"]

    def region(self) -> str:
        return self._region

    def describe_instances(self, instance_ids=None, tag_filters=None):
        kwargs: dict[str, Any] = {}
        if instance_ids:
            kwargs["InstanceIds"] = instance_ids
        if tag_filters:
            kwargs["Filters"] = [{"Name": f"tag:{k}", "Values": [v]} for k, v in tag_filters.items()]
        out = []
        for page in self.ec2.get_paginator("describe_instances").paginate(**kwargs):
            for r in page["Reservations"]:
                out.extend(_norm_instance(i) for i in r["Instances"])
        return out

    def describe_instance_status(self, instance_ids):
        resp = self.ec2.describe_instance_status(InstanceIds=instance_ids, IncludeAllInstances=False)
        return [
            {
                "InstanceId": s["InstanceId"],
                "InstanceState": {"Name": s["InstanceState"]["Name"]},
                "SystemStatus": {"Status": s.get("SystemStatus", {}).get("Status")},
                "InstanceStatus": {"Status": s.get("InstanceStatus", {}).get("Status"),
                                   "Details": s.get("InstanceStatus", {}).get("Details", [])},
                "Events": [{"Code": e.get("Code"), "Description": e.get("Description")} for e in s.get("Events", [])],
            }
            for s in resp.get("InstanceStatuses", [])
        ]

    def describe_volumes(self, volume_ids):
        resp = self.ec2.describe_volumes(VolumeIds=volume_ids)
        return [
            {"VolumeId": v["VolumeId"], "State": v["State"], "Size": v["Size"],
             "Attachments": [a["InstanceId"] for a in v.get("Attachments", [])]}
            for v in resp["Volumes"]
        ]

    def cpu_utilization(self, instance_id, hours):
        end = datetime.now(timezone.utc)
        resp = self.cw.get_metric_statistics(
            Namespace="AWS/EC2", MetricName="CPUUtilization",
            Dimensions=[{"Name": "InstanceId", "Value": instance_id}],
            StartTime=end - timedelta(hours=hours), EndTime=end, Period=3600, Statistics=["Average"],
        )
        return sorted(
            ({"Timestamp": d["Timestamp"].isoformat(), "Average": round(d["Average"], 2)} for d in resp["Datapoints"]),
            key=lambda d: d["Timestamp"],
        )


    def ssm_instance_info(self, instance_id):
        resp = self.ssm.describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [instance_id]}])
        items = resp.get("InstanceInformationList", [])
        if not items:
            return None
        i = items[0]
        return {"InstanceId": i["InstanceId"], "PingStatus": i.get("PingStatus"), "PlatformType": i.get("PlatformType"),
                "AgentVersion": i.get("AgentVersion")}

    def service_status(self, instance_id, service_name):
        """Runs the sandbox-owned, read-only VEP-GetServiceStatus document (the read role may run no other)."""
        info = self.ssm_instance_info(instance_id)
        cmd = self.ssm.send_command(InstanceIds=[instance_id], DocumentName=self.status_document,
                                    Parameters={"ServiceName": [service_name]}, TimeoutSeconds=30,
                                    Comment="vep read-only service status")["Command"]["CommandId"]
        inv = _wait_invocation(self.ssm, cmd, instance_id, self.command_timeout)
        out = ((inv or {}).get("StandardOutputContent") or "").strip().lower()
        status = out.splitlines()[-1].strip() if out else ""
        return {"service": service_name, "status": status if status in SERVICE_STATES else "unknown",
                "platform": (info or {}).get("PlatformType"), "command_id": cmd}


class BotoWrite:
    def __init__(self, region: str, role_arn: str | None, profile: str | None = None, session=None,
                 restart_document: str = "VEP-RestartService", command_timeout: float = 120.0):
        from botocore.config import Config

        self._region = region
        self.session = session or _session(profile, role_arn, region, "vep-gateway-write")
        # No automatic retries for the write: never retry an ambiguous write blindly.
        no_retry = Config(retries={"max_attempts": 1, "mode": "standard"})
        self.ec2 = self.session.client("ec2", region_name=region, config=no_retry)
        self.ssm = self.session.client("ssm", region_name=region, config=no_retry)
        self.restart_document = restart_document
        self.command_timeout = command_timeout

    def caller_account(self) -> str:
        return self.session.client("sts", region_name=self._region).get_caller_identity()["Account"]

    def region(self) -> str:
        return self._region

    def start_instance(self, instance_id: str) -> dict[str, Any]:
        from botocore.exceptions import ClientError, ConnectionError as BotoConnErr, ReadTimeoutError

        try:
            resp = self.ec2.start_instances(InstanceIds=[instance_id])
        except ClientError:
            raise  # a definite refusal from AWS: nothing changed
        except (BotoConnErr, ReadTimeoutError) as exc:
            raise AmbiguousWriteOutcome(str(exc)) from exc
        change = resp["StartingInstances"][0]
        return {
            "request_id": resp["ResponseMetadata"].get("RequestId"),
            "previous_state": change["PreviousState"]["Name"],
            "current_state": change["CurrentState"]["Name"],
        }

    def stop_instance(self, instance_id: str) -> dict[str, Any]:
        resp = self._call(self.ec2.stop_instances, InstanceIds=[instance_id])
        change = resp["StoppingInstances"][0]
        return {"request_id": resp["ResponseMetadata"].get("RequestId"),
                "previous_state": change["PreviousState"]["Name"], "current_state": change["CurrentState"]["Name"]}

    def modify_instance_type(self, instance_id: str, instance_type: str) -> dict[str, Any]:
        resp = self._call(self.ec2.modify_instance_attribute, InstanceId=instance_id, InstanceType={"Value": instance_type})
        return {"request_id": resp["ResponseMetadata"].get("RequestId")}

    def restart_service(self, instance_id: str, service_name: str) -> dict[str, Any]:
        """Only the allowlisted VEP-RestartService document; its ServiceName parameter has allowedValues."""
        resp = self._call(self.ssm.send_command, InstanceIds=[instance_id], DocumentName=self.restart_document,
                          Parameters={"ServiceName": [service_name]}, TimeoutSeconds=60,
                          Comment="vep approved service restart")
        cmd = resp["Command"]["CommandId"]
        inv = _wait_invocation(self.ssm, cmd, instance_id, self.command_timeout)
        if inv is None:
            raise AmbiguousWriteOutcome(f"SSM command {cmd} did not finish within {self.command_timeout:.0f}s")
        return {"request_id": cmd, "status": inv["Status"],
                "output": ((inv.get("StandardOutputContent") or "") + (inv.get("StandardErrorContent") or ""))[:500]}

    @staticmethod
    def _call(fn, **kwargs):
        from botocore.exceptions import ConnectionError as BotoConnErr, ReadTimeoutError

        try:
            return fn(**kwargs)
        except (BotoConnErr, ReadTimeoutError) as exc:
            raise AmbiguousWriteOutcome(str(exc)) from exc
