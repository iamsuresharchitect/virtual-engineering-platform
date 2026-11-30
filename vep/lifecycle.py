"""Single place where task state changes, validated and audited."""
from __future__ import annotations

from typing import Any

from .models import Task, TaskState
from .state_machine import check_transition
from .store import Store


def transition(store: Store, task: Task, target: TaskState, actor: str, detail: dict[str, Any] | None = None) -> Task:
    check_transition(task.state, target)
    previous = task.state
    task.state = target
    task.updated_at = store.clock()
    task.version += 1
    store.save_task(task)
    store.audit(actor, "task.transition", {"from": previous.value, "to": target.value, **(detail or {})}, task_id=task.id)
    return task
