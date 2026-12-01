"""Independent approval service.

Records human decisions bound to the exact plan. The agent and orchestrator are
never given this object, and records are HMAC-signed with a key the gateway
verifies, so a record written by anything else is rejected.
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta

from .identity import UserDirectory
from .models import ApprovalDecision, ApprovalRecord, TaskState, utcnow
from .store import Store
from .workflows import get_workflow


class ApprovalError(Exception):
    pass


def sign(record: ApprovalRecord, key: str) -> str:
    return hmac.new(key.encode(), record.signing_payload(), hashlib.sha256).hexdigest()


def verify_signature(record: ApprovalRecord, key: str) -> bool:
    return bool(record.signature) and hmac.compare_digest(sign(record, key), record.signature)


class ApprovalService:
    def __init__(self, store: Store, users: UserDirectory, signing_key: str, validity_minutes: int):
        self.store = store
        self.users = users
        self._key = signing_key
        self.validity = timedelta(minutes=validity_minutes)

    def decide(self, task_id: str, approver: str, decision: ApprovalDecision, authenticated_at: datetime,
               comment: str | None = None, now: datetime | None = None) -> ApprovalRecord:
        now = now or utcnow()
        task = self.store.get_task(task_id)
        if task is None:
            raise ApprovalError("unknown task")
        user = self.users.get(approver)
        if user is None or not user.has("approver"):
            self._deny(task_id, approver, "approver is not an authenticated user with the approver role")
        if approver == task.requester:
            self._deny(task_id, approver, "self-approval: approver must differ from requester")
        if task.state != TaskState.AWAITING_APPROVAL:
            self._deny(task_id, approver, f"task is {task.state.value}, not Awaiting Approval")
        latest = self.store.latest_plan(task_id)
        if latest is None:
            self._deny(task_id, approver, "no plan to approve")
        plan, version, plan_hash = latest  # type: ignore[misc]

        record = ApprovalRecord(
            id=f"APR-{uuid.uuid4().hex[:10]}",
            task_id=task_id,
            plan_hash=plan_hash,
            approver=approver,
            approver_authenticated_at=authenticated_at,
            requester=task.requester,
            account_id=plan.account_id,
            region=plan.region,
            resource_id=plan.instance_id,
            operation=plan.operation,
            parameters=plan.parameters,
            decision=decision,
            comment=comment,
            decided_at=now,
            valid_until=now + self.validity,
            conditions=[*get_workflow(plan.workflow).approval_conditions(plan.parameters),
                        "instance must still be tagged vep-poc=true", "no vep-do-not-start tag",
                        f"plan version {version} unchanged"],
        )
        record.signature = sign(record, self._key)
        self.store.insert_approval(record)
        self.store.audit(approver, "approval.recorded", {
            "approval_id": record.id, "decision": decision.value, "plan_hash": plan_hash, "plan_version": version,
            "resource_id": plan.instance_id, "operation": plan.operation, "valid_until": record.valid_until.isoformat(),
            "comment": comment}, task_id=task_id)
        return record

    def _deny(self, task_id: str, actor: str, reason: str) -> None:
        self.store.audit(actor, "approval.denied", {"reason": reason}, task_id=task_id)
        raise ApprovalError(reason)
