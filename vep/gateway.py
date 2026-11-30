"""Policy gateway and write adapter. Contains no LLM.

Immediately before the single allowlisted write it re-validates: kill switch,
task state, approval signature, approver identity and segregation, expiry,
plan hash, target/operation/parameter binding, sandbox account and region,
and the live state of the target. Both this gateway and IAM must allow a write.

After the write it runs deterministic postchecks. A failed postcheck or an
unknown write outcome escalates; nothing is retried or rolled back.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from .approvals import verify_signature
from .aws.base import AmbiguousWriteOutcome, ReadBackend, WriteBackend
from .config import Settings
from .identity import GATEWAY_IDENTITY, UserDirectory
from .lifecycle import transition
from .models import ApprovalDecision, TaskState, utcnow
from .store import Store

KILL_SWITCH_KEY = "kill_switch"


@dataclass
class GatewayResult:
    executed: bool
    state: TaskState
    reasons: list[str] = field(default_factory=list)
    request_id: str | None = None
    postchecks: list[dict[str, Any]] = field(default_factory=list)


def _tags(inst: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in inst.get("Tags") or []}


class PolicyGateway:
    _exec_lock = threading.Lock()  # one write at a time, platform-wide

    def __init__(self, settings: Settings, store: Store, users: UserDirectory, reader: ReadBackend,
                 writer_factory: Callable[[], WriteBackend], clock: Callable[[], datetime] = utcnow,
                 sleep: Callable[[float], None] = time.sleep):
        self.s = settings
        self.store = store
        self.users = users
        self.reader = reader
        self.writer_factory = writer_factory
        self.clock = clock
        self.sleep = sleep

    # ---------------------------------------------------------------- kill switch
    def kill_switch_on(self) -> bool:
        return self.store.get_setting(KILL_SWITCH_KEY, "off") == "on"

    def set_kill_switch(self, on: bool, actor: str) -> None:
        user = self.users.get(actor)
        if user is None or not user.has("admin"):
            raise PermissionError("only an admin can change the kill switch")
        self.store.set_setting(KILL_SWITCH_KEY, "on" if on else "off")
        self.store.audit(actor, "killswitch.changed", {"state": "on" if on else "off"})

    # ---------------------------------------------------------------- policy
    def evaluate(self, task_id: str) -> tuple[list[str], dict[str, Any]]:
        """Return (denial reasons, context). Empty reasons means allowed."""
        reasons: list[str] = []
        ctx: dict[str, Any] = {}
        now = self.clock()
        if self.kill_switch_on():
            reasons.append("kill switch is on: all writes blocked")
        task = self.store.get_task(task_id)
        if task is None:
            return ["unknown task"], ctx
        ctx["task"] = task
        if task.state != TaskState.APPROVED:
            reasons.append(f"task state is {task.state.value}, not Approved")
        latest = self.store.latest_plan(task_id)
        if latest is None:
            return reasons + ["no plan on record"], ctx
        plan, version, plan_hash = latest
        ctx.update(plan=plan, plan_version=version, plan_hash=plan_hash)

        approvals = self.store.approvals_for(task_id)
        approval = approvals[-1] if approvals else None
        ctx["approval"] = approval
        if approval is None:
            return reasons + ["no approval record"], ctx
        if not verify_signature(approval, self.s.approval_signing_key):
            reasons.append("approval record signature invalid: not written by the approval service")
        if approval.decision != ApprovalDecision.APPROVED:
            reasons.append(f"latest decision is {approval.decision.value}")
        approver = self.users.get(approval.approver)
        if approver is None or not approver.has("approver"):
            reasons.append("approver is not a recognized approver")
        if approval.approver == task.requester or approval.approver == approval.requester:
            reasons.append("approver is the requester (segregation of duties)")
        if approval.requester != task.requester:
            reasons.append("approval names a different requester")
        if now > approval.valid_until:
            reasons.append(f"approval expired at {approval.valid_until.isoformat()}")
        if approval.plan_hash != plan_hash:
            reasons.append("plan changed after approval (hash mismatch)")
        if (approval.resource_id, approval.operation, approval.parameters, approval.account_id, approval.region) != (
            plan.instance_id, plan.operation, plan.parameters, plan.account_id, plan.region
        ):
            reasons.append("approval is not bound to this target, operation and parameters")
        if plan.operation not in self.s.allowed_write_operations:
            reasons.append(f"operation {plan.operation} is not allowlisted")
        if plan.parameters:
            reasons.append("StartInstances takes no extra parameters in this workflow")
        if plan.account_id != self.s.sandbox_account_id or plan.region != self.s.region:
            reasons.append("plan targets an account or region outside the sandbox")

        # Live prechecks against AWS (read identity)
        try:
            if self.reader.caller_account() != self.s.sandbox_account_id:
                reasons.append("read identity is not in the sandbox account")
            found = self.reader.describe_instances(instance_ids=[plan.instance_id])
        except Exception as exc:  # noqa: BLE001 - any read failure blocks the write
            found = []
            reasons.append(f"precheck read failed: {type(exc).__name__}")
        if not found:
            reasons.append("target instance not found")
        else:
            inst = found[0]
            tags = _tags(inst)
            if tags.get(self.s.target_tag_key) != self.s.target_tag_value:
                reasons.append(f"target is not tagged {self.s.target_tag_key}={self.s.target_tag_value}")
            if tags.get(self.s.do_not_start_tag_key, "").lower() == "true":
                reasons.append("target has an owner do-not-start hold")
            if inst["State"]["Name"] != "stopped":
                reasons.append(f"target is {inst['State']['Name']}, approval condition requires stopped")
        return reasons, ctx

    # ---------------------------------------------------------------- execute
    def execute(self, task_id: str, triggered_by: str) -> GatewayResult:
        if not self._exec_lock.acquire(blocking=False):
            self.store.audit(GATEWAY_IDENTITY, "policy.denied", {"reasons": ["another write is in progress"]}, task_id=task_id)
            task = self.store.get_task(task_id)
            return GatewayResult(False, task.state if task else TaskState.FAILED, ["another write is in progress"])
        try:
            return self._execute_locked(task_id, triggered_by)
        finally:
            self._exec_lock.release()

    def _execute_locked(self, task_id: str, triggered_by: str) -> GatewayResult:
        reasons, ctx = self.evaluate(task_id)
        task = ctx.get("task")
        if reasons:
            self.store.audit(GATEWAY_IDENTITY, "policy.denied", {"reasons": reasons, "triggered_by": triggered_by}, task_id=task_id)
            if task is None:
                return GatewayResult(False, TaskState.FAILED, reasons)
            if task.state == TaskState.APPROVED:
                if self.kill_switch_on() and len(reasons) == 1:
                    return GatewayResult(False, task.state, reasons)  # resume when the switch is off
                target = TaskState.EXPIRED if any("expired" in r for r in reasons) and len(reasons) == 1 else TaskState.ESCALATED
                task.outcome = "Blocked by policy gateway: " + "; ".join(reasons)
                transition(self.store, task, target, GATEWAY_IDENTITY, {"reasons": reasons})
            return GatewayResult(False, task.state, reasons)

        plan, approval = ctx["plan"], ctx["approval"]
        self.store.audit(GATEWAY_IDENTITY, "policy.allowed", {
            "approval_id": approval.id, "plan_hash": ctx["plan_hash"], "resource_id": plan.instance_id,
            "operation": plan.operation, "triggered_by": triggered_by}, task_id=task_id)
        transition(self.store, task, TaskState.EXECUTING, GATEWAY_IDENTITY)

        try:
            writer = self.writer_factory()
            if writer.caller_account() != self.s.sandbox_account_id:
                raise PermissionError("write identity is not in the sandbox account")
            result = writer.start_instance(plan.instance_id)
        except AmbiguousWriteOutcome as exc:
            self.store.audit(GATEWAY_IDENTITY, "write.ambiguous", {"error": str(exc)}, task_id=task_id)
            task.outcome = "Write outcome unknown; not retried. Engineer must verify the instance manually."
            transition(self.store, task, TaskState.ESCALATED, GATEWAY_IDENTITY)
            return GatewayResult(False, task.state, ["ambiguous write outcome"])
        except Exception as exc:  # noqa: BLE001 - a definite failure: nothing changed
            self.store.audit(GATEWAY_IDENTITY, "write.failed", {"error": f"{type(exc).__name__}: {exc}"}, task_id=task_id)
            task.outcome = f"StartInstances was refused: {exc}"
            transition(self.store, task, TaskState.FAILED, GATEWAY_IDENTITY)
            return GatewayResult(False, task.state, [str(exc)])

        self.store.audit(GATEWAY_IDENTITY, "write.executed", {
            "operation": "StartInstances", "resource_id": plan.instance_id, "aws_request_id": result["request_id"],
            "previous_state": result["previous_state"], "current_state": result["current_state"],
            "approval_id": approval.id}, task_id=task_id)
        transition(self.store, task, TaskState.VALIDATING, GATEWAY_IDENTITY, {"aws_request_id": result["request_id"]})

        checks, ok = self._postchecks(plan.instance_id)
        self.store.audit(GATEWAY_IDENTITY, "postchecks.completed", {"passed": ok, "checks": checks}, task_id=task_id)
        if ok:
            task.outcome = f"{plan.instance_id} started and passed all postchecks (AWS request {result['request_id']})."
            transition(self.store, task, TaskState.COMPLETED, GATEWAY_IDENTITY)
        else:
            failed = [c["name"] for c in checks if not c["passed"]]
            task.outcome = (f"Start was issued (AWS request {result['request_id']}) but postchecks failed: "
                            f"{', '.join(failed)}. Not declared successful; no automatic rollback. Engineer to investigate.")
            transition(self.store, task, TaskState.ESCALATED, GATEWAY_IDENTITY, {"failed_postchecks": failed})
        return GatewayResult(True, task.state, [], result["request_id"], checks)

    def _postchecks(self, instance_id: str) -> tuple[list[dict[str, Any]], bool]:
        deadline = time.monotonic() + self.s.postcheck_timeout_seconds
        last: dict[str, Any] = {}
        while True:
            inst = self.reader.describe_instances(instance_ids=[instance_id])
            state = inst[0]["State"]["Name"] if inst else "unknown"
            statuses = self.reader.describe_instance_status([instance_id]) if state == "running" else []
            sys_s = statuses[0]["SystemStatus"]["Status"] if statuses else "not-reported"
            ins_s = statuses[0]["InstanceStatus"]["Status"] if statuses else "not-reported"
            last = {"state": state, "system": sys_s, "instance": ins_s}
            settled = state == "running" and sys_s not in ("initializing", "not-reported") and ins_s not in ("initializing", "not-reported")
            if settled or time.monotonic() >= deadline:
                break
            self.sleep(self.s.postcheck_poll_seconds)
        checks = [
            {"name": "state running", "observed": last["state"], "passed": last["state"] == "running"},
            {"name": "system status ok", "observed": last["system"], "passed": last["system"] == "ok"},
            {"name": "instance status ok", "observed": last["instance"], "passed": last["instance"] == "ok"},
        ]
        return checks, all(c["passed"] for c in checks)
