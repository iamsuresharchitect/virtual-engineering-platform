"""Task state model. The backend validates every transition; the LLM cannot set state."""
from __future__ import annotations

from .models import TaskState as S

ALLOWED: dict[S, set[S]] = {
    S.SUBMITTED: {S.INVESTIGATING},
    S.INVESTIGATING: {S.CLARIFICATION_NEEDED, S.PLAN_READY, S.NO_ACTION_NEEDED, S.ESCALATED, S.FAILED},
    S.CLARIFICATION_NEEDED: {S.INVESTIGATING},
    S.PLAN_READY: {S.AWAITING_APPROVAL, S.FAILED},
    S.AWAITING_APPROVAL: {S.APPROVED, S.REJECTED, S.EXPIRED},
    S.APPROVED: {S.EXECUTING, S.EXPIRED, S.ESCALATED},
    S.EXECUTING: {S.VALIDATING, S.ESCALATED, S.FAILED},
    S.VALIDATING: {S.COMPLETED, S.ESCALATED},
    S.REJECTED: set(),
    S.EXPIRED: set(),
    S.COMPLETED: set(),
    S.NO_ACTION_NEEDED: set(),
    S.FAILED: set(),
    S.ESCALATED: set(),
}


class IllegalTransition(Exception):
    pass


def check_transition(current: S, target: S) -> None:
    if target not in ALLOWED[current]:
        raise IllegalTransition(f"{current.value} -> {target.value} is not an allowed transition")
