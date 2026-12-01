"""Task backend: intake, agent orchestration, approvals, execution, expiry.

Composition is where the separation of intelligence from authority is wired:
the agent orchestrator receives only a ToolBox (read adapters + proposal
tools). The ApprovalService and PolicyGateway are held here and never passed
to the agent.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Protocol

from pydantic import ValidationError

from .agent.tools import ToolBox
from .approvals import ApprovalError, ApprovalService
from .aws.base import ReadBackend, WriteBackend
from .config import Settings
from .gateway import GatewayResult, PolicyGateway
from .identity import AGENT_IDENTITY, UserDirectory
from .knowledge import KnowledgePack, UnapprovedKnowledge, load_knowledge
from .lifecycle import transition
from .models import ApprovalDecision, Evidence, Plan, Task, TaskInput, TaskState, utcnow
from .store import Store
from .workflows import UnknownWorkflow, get_workflow


class Brain(Protocol):
    name: str

    def run(self, toolbox: ToolBox, context: dict[str, Any]) -> None: ...


class IntakeRejected(Exception):
    pass


class NotAllowed(Exception):
    pass


@dataclass
class Platform:
    settings: Settings
    store: Store
    users: UserDirectory
    reader: ReadBackend
    writer_factory: Callable[[], WriteBackend]
    brain: Brain
    knowledge_dir: Any = None
    clock: Callable[[], datetime] = utcnow
    sleep: Callable[[float], None] | None = None

    def __post_init__(self) -> None:
        self.store.clock = self.clock
        self.approvals = ApprovalService(self.store, self.users, self.settings.approval_signing_key,
                                         self.settings.approval_validity_minutes)
        kwargs: dict[str, Any] = {"clock": self.clock}
        if self.sleep is not None:
            kwargs["sleep"] = self.sleep
        self.gateway = PolicyGateway(self.settings, self.store, self.users, self.reader, self.writer_factory, **kwargs)

    # ------------------------------------------------------------------ intake
    def create_task(self, requester: str, data: dict[str, Any] | TaskInput) -> Task:
        user = self.users.get(requester)
        if user is None or not user.has("requester"):
            raise NotAllowed("only engineers with the requester role can assign work")
        try:
            inp = data if isinstance(data, TaskInput) else TaskInput.model_validate(data)
        except ValidationError as exc:
            raise IntakeRejected(f"invalid task input: {exc.errors()[0]['msg']}") from exc
        if inp.account_id and inp.account_id != self.settings.sandbox_account_id:
            raise IntakeRejected("Only the approved sandbox account is supported in this POC.")
        if inp.region and inp.region != self.settings.region:
            raise IntakeRejected(f"Only region {self.settings.region} is supported in this POC.")
        if inp.workflow not in self.settings.enabled_workflows:
            raise IntakeRejected(f"Workflow '{inp.workflow}' is not enabled on this platform.")
        now = self.clock()
        task = Task(
            id=f"T-{self.store.next_task_number():04d}",
            workflow=inp.workflow,
            state=TaskState.SUBMITTED,
            requester=requester,
            input=inp,
            created_at=now,
            updated_at=now,
            correlation_id=str(uuid.uuid4()),
        )
        self.store.save_task(task)
        self.store.audit(requester, "task.submitted", {"input": inp.model_dump(), "correlation_id": task.correlation_id}, task_id=task.id)
        return task

    # ------------------------------------------------------------------ agent
    def investigate(self, task_id: str) -> Task:
        task = self._task(task_id)
        if task.state not in (TaskState.SUBMITTED, TaskState.CLARIFICATION_NEEDED):
            raise NotAllowed(f"task is {task.state.value}; nothing to investigate")
        transition(self.store, task, TaskState.INVESTIGATING, AGENT_IDENTITY, {"brain": self.brain.name})
        task.brain = self.brain.name

        try:
            workflow = get_workflow(task.workflow)
            if task.workflow not in self.settings.enabled_workflows:
                raise UnknownWorkflow(f"workflow {task.workflow} is disabled")
            knowledge: KnowledgePack = load_knowledge(self.knowledge_dir, runbook=workflow.runbook_file)
        except (UnapprovedKnowledge, UnknownWorkflow, FileNotFoundError) as exc:
            task.outcome = f"Missing approved guidance: {exc}"
            self.store.audit(AGENT_IDENTITY, "knowledge.rejected", {"error": str(exc)}, task_id=task.id)
            return transition(self.store, task, TaskState.ESCALATED, AGENT_IDENTITY)
        runbook_version = knowledge.runbook.version_label

        def on_call(name: str, args: dict[str, Any], result: dict[str, Any]) -> None:
            self.store.add_trace(task.id, "tool_call", {"tool": name, "args": args, **result})
            self.store.audit(AGENT_IDENTITY, "tool.called", {"tool": name, "args": args, "is_error": result["is_error"]}, task_id=task.id)

        toolbox = ToolBox(settings=self.settings, reader=self.reader, workflow=workflow, on_call=on_call)
        context = {
            "task_id": task.id,
            "requester": task.requester,
            "input": task.input.model_dump(),
            "clarifications": [(c["question"], c["answer"]) for c in task.clarifications],
            "runbook_version": runbook_version,
            "workflow": workflow,
            "trace": lambda kind, body: self.store.add_trace(task.id, kind, body),
        }
        if hasattr(self.brain, "knowledge"):
            self.brain.knowledge = knowledge  # type: ignore[attr-defined]
        try:
            self.brain.run(toolbox, context)
        except Exception as exc:  # noqa: BLE001 - any agent failure hands back to a human
            self.store.add_trace(task.id, "agent_error", {"error": f"{type(exc).__name__}: {exc}"})
            toolbox.proposal = None
            toolbox.escalate(reason=f"Agent error ({type(exc).__name__}); returning to the engineer.", evidence=[])

        p = toolbox.proposal
        if p is None:
            p_kind, payload = "escalation", {"reason": "Agent produced no proposal.", "evidence": []}
        else:
            p_kind, payload = p.kind, p.payload
        self.store.add_trace(task.id, "proposal", {"kind": p_kind, **payload})
        return self._apply_proposal(task, p_kind, payload, runbook_version)

    def _apply_proposal(self, task: Task, kind: str, payload: dict[str, Any], runbook_version: str) -> Task:
        if kind == "clarification":
            task.clarification_question = payload["question"]
            return transition(self.store, task, TaskState.CLARIFICATION_NEEDED, AGENT_IDENTITY, {"question": payload["question"]})
        if kind == "no_action":
            task.recommendation = payload["reason"]
            task.outcome = "No change needed: " + payload["reason"]
            return transition(self.store, task, TaskState.NO_ACTION_NEEDED, AGENT_IDENTITY, {"reason": payload["reason"]})
        if kind == "escalation":
            task.recommendation = payload["reason"]
            task.outcome = "Escalated to engineer: " + payload["reason"]
            return transition(self.store, task, TaskState.ESCALATED, AGENT_IDENTITY, {"reason": payload["reason"]})

        # kind == "plan": the backend, not the model, fills the bound fields and validates the schema.
        workflow = get_workflow(task.workflow)
        try:
            found = self.reader.describe_instances(instance_ids=[payload["instance_id"]])
            if not found:
                raise ValueError("target instance not found")
            parameters = workflow.bind_parameters(payload.get("parameters") or {}, found[0], self.settings, reader=self.reader)
            plan = Plan(
                task_id=task.id,
                workflow=workflow.id,
                operation=workflow.operation_for(parameters),
                account_id=self.settings.sandbox_account_id,
                region=self.settings.region,
                instance_id=payload["instance_id"],
                parameters=parameters,
                summary=payload["summary"],
                evidence=[Evidence(**e) for e in payload["evidence"]],
                runbook_version=runbook_version,
                risks=payload["risks"],
                prechecks=payload["prechecks"],
                postchecks=payload["postchecks"],
            )
        except (ValidationError, KeyError, TypeError, ValueError, OSError) as exc:
            task.outcome = f"Agent plan rejected by the backend: {exc}"
            self.store.audit("service:backend", "plan.rejected", {"error": str(exc)}, task_id=task.id)
            return transition(self.store, task, TaskState.ESCALATED, AGENT_IDENTITY)
        version, plan_hash = self.store.save_plan(plan)
        task.recommendation = plan.summary
        transition(self.store, task, TaskState.PLAN_READY, AGENT_IDENTITY, {"plan_version": version, "plan_hash": plan_hash})
        return transition(self.store, task, TaskState.AWAITING_APPROVAL, "service:backend", {"plan_hash": plan_hash})

    def answer_clarification(self, task_id: str, user: str, answer: str) -> Task:
        task = self._task(task_id)
        if task.state != TaskState.CLARIFICATION_NEEDED:
            raise NotAllowed("task is not waiting for clarification")
        if user != task.requester:
            raise NotAllowed("only the requester can answer the agent's question")
        task.clarifications.append({"question": task.clarification_question or "", "answer": answer.strip()})
        task.clarification_question = None
        self.store.save_task(task)
        self.store.audit(user, "clarification.answered", {"answer": answer}, task_id=task.id)
        return self.investigate(task_id)

    # ------------------------------------------------------------------ approvals
    def decide(self, task_id: str, approver: str, approve: bool, authenticated_at: datetime, comment: str | None = None) -> Task:
        decision = ApprovalDecision.APPROVED if approve else ApprovalDecision.REJECTED
        self.approvals.decide(task_id, approver, decision, authenticated_at, comment, now=self.clock())
        task = self._task(task_id)
        return transition(self.store, task, TaskState.APPROVED if approve else TaskState.REJECTED, approver)

    # ------------------------------------------------------------------ execution
    def execute(self, task_id: str, user: str) -> GatewayResult:
        u = self.users.get(user)
        if u is None or not (u.has("requester") or u.has("approver")):
            raise NotAllowed("only engineers can trigger an approved change")
        return self.gateway.execute(task_id, triggered_by=user)

    # ------------------------------------------------------------------ expiry
    def expire_stale(self) -> list[str]:
        now = self.clock()
        expired = []
        for task in self.store.list_tasks():
            if task.state == TaskState.AWAITING_APPROVAL and (now - task.updated_at) > self.approvals.validity:
                task.outcome = "No approval decision within the validity window."
                transition(self.store, task, TaskState.EXPIRED, "service:backend")
                expired.append(task.id)
            elif task.state == TaskState.APPROVED:
                recs = self.store.approvals_for(task.id)
                if recs and now > recs[-1].valid_until:
                    task.outcome = "Approval expired before execution."
                    transition(self.store, task, TaskState.EXPIRED, "service:backend")
                    expired.append(task.id)
        return expired

    # ------------------------------------------------------------------ helpers
    def _task(self, task_id: str) -> Task:
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(task_id)
        return task


__all__ = ["Platform", "IntakeRejected", "NotAllowed", "ApprovalError"]
