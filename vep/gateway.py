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
from .workflows import REGISTRY, ExecContext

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
        workflow = REGISTRY.get(plan.workflow)
        ctx["workflow"] = workflow
        if workflow is None or plan.workflow not in self.s.enabled_workflows:
            return reasons + [f"workflow {plan.workflow} is not enabled"], ctx
        if plan.workflow != task.workflow:
            reasons.append("plan workflow does not match the task's workflow")
        try:
            expected_op = workflow.operation_for(plan.parameters)
        except (KeyError, TypeError, ValueError):
            expected_op = None
        if plan.operation != expected_op:
            reasons.append(f"operation {plan.operation} is not the allowlisted operation for {workflow.id}")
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
            reasons.extend(workflow.prechecks(plan.parameters, inst, self.s, reader=self.reader))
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

        plan, approval, workflow = ctx["plan"], ctx["approval"], ctx["workflow"]
        self.store.audit(GATEWAY_IDENTITY, "policy.allowed", {
            "approval_id": approval.id, "plan_hash": ctx["plan_hash"], "resource_id": plan.instance_id,
            "operation": plan.operation, "parameters": plan.parameters, "triggered_by": triggered_by}, task_id=task_id)
        transition(self.store, task, TaskState.EXECUTING, GATEWAY_IDENTITY)

        exec_ctx: ExecContext | None = None
        try:
            writer = self.writer_factory()
            if writer.caller_account() != self.s.sandbox_account_id:
                raise PermissionError("write identity is not in the sandbox account")
            exec_ctx = ExecContext(settings=self.s, reader=self.reader, writer=writer, sleep=self.sleep,
                                   audit=lambda kind, detail: self.store.audit(
                                       GATEWAY_IDENTITY, kind, {**detail, "approval_id": approval.id}, task_id=task_id))
            workflow.execute(plan.instance_id, plan.parameters, exec_ctx)
        except AmbiguousWriteOutcome as exc:
            done = self._steps_text(exec_ctx)
            self.store.audit(GATEWAY_IDENTITY, "write.ambiguous", {"error": str(exc), "completed_steps": done}, task_id=task_id)
            task.outcome = (f"Write outcome unknown; not retried. Completed steps before it: {done or 'none'}. "
                            "Engineer must verify the instance manually.")
            transition(self.store, task, TaskState.ESCALATED, GATEWAY_IDENTITY)
            return GatewayResult(False, task.state, ["ambiguous write outcome"])
        except Exception as exc:  # noqa: BLE001 - a definite failure; stop the sequence
            done = self._steps_text(exec_ctx)
            self.store.audit(GATEWAY_IDENTITY, "write.failed",
                             {"error": f"{type(exc).__name__}: {exc}", "completed_steps": done}, task_id=task_id)
            if exec_ctx and exec_ctx.steps:
                task.outcome = (f"{plan.operation} stopped part-way: {exc}. Completed steps: {done}. "
                                "No automatic rollback; engineer to decide the next action.")
                transition(self.store, task, TaskState.ESCALATED, GATEWAY_IDENTITY)
                return GatewayResult(True, task.state, [str(exc)], exec_ctx.steps[-1].request_id)
            task.outcome = f"{plan.operation} was refused: {exc}"
            transition(self.store, task, TaskState.FAILED, GATEWAY_IDENTITY)
            return GatewayResult(False, task.state, [str(exc)])

        request_ids = [s.request_id for s in exec_ctx.steps]
        transition(self.store, task, TaskState.VALIDATING, GATEWAY_IDENTITY, {"aws_request_ids": request_ids})
        checks = workflow.postchecks(plan.instance_id, plan.parameters, exec_ctx)
        ok = all(c["passed"] for c in checks)
        self.store.audit(GATEWAY_IDENTITY, "postchecks.completed", {"passed": ok, "checks": checks}, task_id=task_id)
        ids = ", ".join(r for r in request_ids if r)
        if ok:
            task.outcome = f"{plan.operation} on {plan.instance_id} completed and passed all postchecks (AWS requests {ids})."
            transition(self.store, task, TaskState.COMPLETED, GATEWAY_IDENTITY)
        else:
            failed = [c["name"] for c in checks if not c["passed"]]
            task.outcome = (f"{plan.operation} was issued (AWS requests {ids}) but postchecks failed: "
                            f"{', '.join(failed)}. Not declared successful; no automatic rollback. Engineer to investigate.")
            transition(self.store, task, TaskState.ESCALATED, GATEWAY_IDENTITY, {"failed_postchecks": failed})
        return GatewayResult(True, task.state, [], request_ids[-1] if request_ids else None, checks)

    @staticmethod
    def _steps_text(exec_ctx: ExecContext | None) -> str:
        if not exec_ctx:
            return ""
        return "; ".join(f"{s.operation} ({s.request_id})" for s in exec_ctx.steps)
