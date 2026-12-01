"""Core domain types: tasks, plans, approvals and audit events.

The backend owns these records. The agent can only *propose* content (a plan,
a clarification question, a recommendation); it never writes state directly.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TaskState(str, Enum):
    SUBMITTED = "Submitted"
    INVESTIGATING = "Investigating"
    CLARIFICATION_NEEDED = "Clarification Needed"
    PLAN_READY = "Plan Ready"
    AWAITING_APPROVAL = "Awaiting Approval"
    APPROVED = "Approved"
    REJECTED = "Rejected"
    EXPIRED = "Expired"
    EXECUTING = "Executing"
    VALIDATING = "Validating"
    COMPLETED = "Completed"
    NO_ACTION_NEEDED = "No Action Needed"
    FAILED = "Failed"
    ESCALATED = "Escalated"


TERMINAL_STATES = {
    TaskState.REJECTED,
    TaskState.EXPIRED,
    TaskState.COMPLETED,
    TaskState.NO_ACTION_NEEDED,
    TaskState.FAILED,
    TaskState.ESCALATED,
}


class TaskInput(BaseModel):
    """What an engineer types into the console intake form."""

    model_config = ConfigDict(extra="forbid")

    request: str = Field(min_length=3, max_length=4000)
    workflow: str = "restore-stopped-sandbox-server"
    target_instance_type: str | None = None
    service_name: str | None = None
    account_id: str | None = None
    region: str | None = None
    app_tag: str | None = None
    instance_id: str | None = None
    urgency: Literal["low", "normal", "high"] = "normal"


class Task(BaseModel):
    id: str
    workflow: str
    state: TaskState
    requester: str
    input: TaskInput
    created_at: datetime
    updated_at: datetime
    correlation_id: str
    version: int = 1
    clarification_question: str | None = None
    clarifications: list[dict[str, str]] = Field(default_factory=list)
    brain: str | None = None
    recommendation: str | None = None
    outcome: str | None = None


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: str = Field(description="Read tool that produced the fact, e.g. describe_instances")
    fact: str


class Plan(BaseModel):
    """The structured plan the agent submits. Schema-validated and hashed by the backend."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    workflow: str
    operation: str
    account_id: str
    region: str
    instance_id: str = Field(pattern=r"^i-[0-9a-f]{8,17}$")
    parameters: dict[str, Any] = Field(default_factory=dict)
    summary: str
    evidence: list[Evidence] = Field(min_length=1)
    runbook_version: str
    risks: list[str] = Field(default_factory=list)
    prechecks: list[str] = Field(default_factory=list)
    postchecks: list[str] = Field(default_factory=list)

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    def plan_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()


class ApprovalDecision(str, Enum):
    APPROVED = "Approved"
    REJECTED = "Rejected"


class ApprovalRecord(BaseModel):
    """Every field the strategic design says must be bound into an approval."""

    id: str
    task_id: str
    plan_hash: str
    approver: str
    approver_authenticated_at: datetime
    requester: str
    account_id: str
    region: str
    resource_id: str
    operation: str
    parameters: dict[str, Any]
    decision: ApprovalDecision
    comment: str | None = None
    decided_at: datetime
    valid_until: datetime
    conditions: list[str]
    signature: str = ""

    def signing_payload(self) -> bytes:
        data = self.model_dump(mode="json", exclude={"signature"})
        return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


class AuditEvent(BaseModel):
    seq: int
    at: datetime
    task_id: str | None
    actor: str
    kind: str
    detail: dict[str, Any]
    prev_hash: str
    hash: str
