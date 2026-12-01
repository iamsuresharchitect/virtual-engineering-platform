"""Workflow 2: resize a sandbox instance (stop, modify type, start) under the same governance."""
from __future__ import annotations

import pytest

from vep.models import TaskState
from vep.service import IntakeRejected

from .conftest import make_platform, writes

RESIZE = "resize-sandbox-instance"
API_GW = "i-0a1b2c3d4e5f60011"      # api-gateway-01, running t3.small, busy
REPORTS = "i-0a1b2c3d4e5f60010"     # report-builder-01, running t3.large, idle


def resize(platform, text, **fields):
    t = platform.create_task("alice", {"request": text, "workflow": RESIZE, **fields})
    return platform.investigate(t.id)


def ops(sandbox):
    return [w["op"] for w in writes(sandbox)]


def test_running_resize_stops_modifies_starts_and_validates(platform, sandbox, clock):
    t = resize(platform, "api-gateway is maxing out CPU, please move it to t3.medium")
    assert t.state == TaskState.AWAITING_APPROVAL
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.operation == "ResizeInstance" and plan.instance_id == API_GW
    assert plan.parameters == {"target_instance_type": "t3.medium", "current_instance_type": "t3.small", "initial_state": "running"}
    assert plan.runbook_version.startswith("RB-EC2-RESIZE v1.0")
    assert any("Downtime" in r for r in plan.risks)
    approval = None
    platform.decide(t.id, "bob", True, clock())
    approval = platform.store.approvals_for(t.id)[0]
    assert any("t3.small" in c for c in approval.conditions)
    result = platform.execute(t.id, "alice")
    assert result.state == TaskState.COMPLETED, platform.store.get_task(t.id).outcome
    assert ops(sandbox) == ["StopInstances", "ModifyInstanceAttribute", "StartInstances"]
    assert sandbox.world["instances"][API_GW]["InstanceType"] == "t3.medium"
    assert sandbox.world["instances"][API_GW]["State"] == "running"
    executed = [e for e in platform.store.audit_events(t.id) if e.kind == "write.executed"]
    assert [e.detail["operation"] for e in executed] == ["StopInstances", "ModifyInstanceAttribute", "StartInstances"]


def test_stopped_instance_is_resized_and_left_stopped(platform, sandbox, clock):
    t = resize(platform, "resize inventory-01 to t3.small")
    assert t.state == TaskState.AWAITING_APPROVAL
    platform.decide(t.id, "bob", True, clock())
    assert platform.execute(t.id, "alice").state == TaskState.COMPLETED
    assert ops(sandbox) == ["ModifyInstanceAttribute"]
    inst = sandbox.world["instances"]["i-0a1b2c3d4e5f60003"]
    assert inst["State"] == "stopped" and inst["InstanceType"] == "t3.small"


def test_missing_target_type_asks(platform, sandbox):
    t = resize(platform, "report-builder is too big, can you resize it?")
    assert t.state == TaskState.CLARIFICATION_NEEDED and "t3.micro" in t.clarification_question
    t = platform.answer_clarification(t.id, "alice", "make it t3.small")
    assert t.state == TaskState.AWAITING_APPROVAL
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.instance_id == REPORTS and plan.parameters["target_instance_type"] == "t3.small"


def test_type_not_on_allowlist_escalates(platform, sandbox):
    t = resize(platform, "resize api-gateway to m5.24xlarge")
    assert t.state == TaskState.ESCALATED and "allowlist" in t.recommendation
    assert writes(sandbox) == []


def test_same_type_no_action(platform):
    t = resize(platform, "resize api-gateway to t3.small")
    assert t.state == TaskState.NO_ACTION_NEEDED


def test_utilisation_changes_the_risks(platform):
    busy_down = resize(platform, "shrink api-gateway to t3.micro")
    idle_up = resize(platform, "report-builder needs more power, t3.large is not enough... actually make it t3.large")
    assert any("overloaded" in r for r in platform.store.latest_plan(busy_down.id)[0].risks)
    assert idle_up.state == TaskState.NO_ACTION_NEEDED  # already t3.large


def test_owner_hold_blocks_resize(platform, sandbox):
    t = resize(platform, "resize legacy-crm to t3.medium")
    assert t.state == TaskState.ESCALATED and writes(sandbox) == []


def test_type_changed_after_approval_is_blocked(platform, sandbox, clock):
    t = resize(platform, "api-gateway to t3.medium please")
    platform.decide(t.id, "bob", True, clock())
    sandbox.world["instances"][API_GW]["InstanceType"] = "t3.large"  # someone changed it meanwhile
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("type changed since approval" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_allowlist_shrunk_after_approval_is_blocked(tmp_path, users, sandbox, clock):
    p = make_platform(tmp_path, users, sandbox, clock)
    t = p.investigate(p.create_task("alice", {"request": "api-gateway to t3.medium", "workflow": RESIZE}).id)
    p.decide(t.id, "bob", True, clock())
    p2 = make_platform(tmp_path, users, sandbox, clock, allowed_instance_types=("t3.micro", "t3.small"))
    r = p2.execute(t.id, "alice")
    assert not r.executed and any("not an allowlisted instance type" in x for x in r.reasons)


def test_tampered_parameters_after_approval_blocked(platform, sandbox, clock):
    t = resize(platform, "api-gateway to t3.medium please")
    platform.decide(t.id, "bob", True, clock())
    plan = platform.store.latest_plan(t.id)[0]
    platform.store.save_plan(plan.model_copy(update={"parameters": {**plan.parameters, "target_instance_type": "t3.large"}}))
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("hash mismatch" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_stop_never_completes_escalates_without_modify(platform, sandbox, clock):
    sandbox.world["instances"][API_GW]["_stop_behavior"] = "stuck"
    t = resize(platform, "api-gateway to t3.medium please")
    platform.decide(t.id, "bob", True, clock())
    r = platform.execute(t.id, "alice")
    assert r.state == TaskState.ESCALATED
    assert ops(sandbox) == ["StopInstances"]
    assert "Completed steps: StopInstances" in platform.store.get_task(t.id).outcome


def test_ambiguous_stop_escalates_without_retry(platform, sandbox, clock):
    sandbox.world["instances"][API_GW]["_stop_behavior"] = "ambiguous"
    t = resize(platform, "api-gateway to t3.medium please")
    platform.decide(t.id, "bob", True, clock())
    assert platform.execute(t.id, "alice").state == TaskState.ESCALATED
    assert ops(sandbox) == ["StopInstances"]


def test_disabled_workflow_rejected_at_intake(tmp_path, users, sandbox, clock):
    p = make_platform(tmp_path, users, sandbox, clock, enabled_workflows=("restore-stopped-sandbox-server",))
    with pytest.raises(IntakeRejected):
        p.create_task("alice", {"request": "api-gateway to t3.medium", "workflow": RESIZE})


def test_agent_cannot_submit_resize_params_on_restore_task(platform):
    from vep.agent.tools import ToolBox

    tb = ToolBox(settings=platform.settings, reader=platform.reader)  # default: restore workflow
    tb.call("describe_instance", {"instance_id": "i-0a1b2c3d4e5f60001"})
    text, is_error = tb.call("submit_plan", {"instance_id": "i-0a1b2c3d4e5f60001", "summary": "x",
                                             "evidence": [{"source": "s", "fact": "f"}], "risks": [], "prechecks": [],
                                             "postchecks": [], "target_instance_type": "t3.large"})
    assert is_error and "parameters" in text
