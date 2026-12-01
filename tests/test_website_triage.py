"""PoC pilot: website down or slow. Health check, predefined services, one approved fix."""
from __future__ import annotations

import pytest

from vep.models import TaskState

from .conftest import make_platform, writes

TRIAGE = "website-triage"
BILLING = "i-0a1b2c3d4e5f60001"   # stopped, nginx predefined
REPORTING = "i-0a1b2c3d4e5f60002"  # running, healthy
API_GW = "i-0a1b2c3d4e5f60011"     # running t3.small, CPU 88%
WEB = "i-0a1b2c3d4e5f60012"        # running, W3SVC stopped


def triage(platform, text, **fields):
    t = platform.create_task("alice", {"request": text, "workflow": TRIAGE, **fields})
    return platform.investigate(t.id)


def run(platform, t, clock):
    platform.decide(t.id, "bob", True, clock())
    return platform.execute(t.id, "alice")


def ops(sandbox):
    return [w["op"] for w in writes(sandbox)]


def test_site_down_because_server_stopped_starts_it(platform, sandbox, clock):
    t = triage(platform, "The billing-api website is down for everyone")
    assert t.state == TaskState.AWAITING_APPROVAL, t.outcome
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.operation == "StartInstances" and plan.instance_id == BILLING
    assert plan.parameters == {"action": "start"}
    assert plan.runbook_version.startswith("RB-WEB-TRIAGE v1.0")
    r = run(platform, t, clock)
    assert r.state == TaskState.COMPLETED, platform.store.get_task(t.id).outcome
    assert ops(sandbox) == ["StartInstances"]
    assert {"name": "service nginx running", "observed": "running", "passed": True} in r.postchecks
    assert any("triage action start" in c for c in platform.store.approvals_for(t.id)[0].conditions)


def test_site_down_because_service_stopped_restarts_it(platform, sandbox, clock):
    t = triage(platform, "web-portal website is not loading")
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.operation == "RestartService"
    assert plan.parameters == {"action": "restart_service", "service_name": "W3SVC", "platform": "Windows",
                               "observed_status": "stopped"}
    r = run(platform, t, clock)
    assert r.state == TaskState.COMPLETED and ops(sandbox) == ["SendCommand:VEP-RestartService"]


def test_site_slow_because_overloaded_resizes_to_next_type(platform, sandbox, clock):
    t = triage(platform, "api-gateway site is very slow today")
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.operation == "ResizeInstance" and plan.parameters["target_instance_type"] == "t3.medium"
    assert plan.parameters["action"] == "resize"
    r = run(platform, t, clock)
    assert r.state == TaskState.COMPLETED, platform.store.get_task(t.id).outcome
    assert ops(sandbox) == ["StopInstances", "ModifyInstanceAttribute", "StartInstances"]
    assert sandbox.world["instances"][API_GW]["InstanceType"] == "t3.medium"


def test_healthy_server_escalates_with_health_summary(platform, sandbox):
    t = triage(platform, "reporting site is down")
    assert t.state == TaskState.ESCALATED and "looks healthy" in t.recommendation
    assert writes(sandbox) == []


@pytest.mark.parametrize("text, expect", [
    ("file-share site is not opening", "SSM"),
    ("legacy-crm website is down", "hold"),
    ("media-transcoder site is down", "volume"),
])
def test_triage_escalations(platform, sandbox, text, expect):
    t = triage(platform, text)
    assert t.state == TaskState.ESCALATED and expect in t.recommendation
    assert writes(sandbox) == []


def test_largest_type_overloaded_escalates(platform, sandbox):
    sandbox.world["instances"][API_GW]["InstanceType"] = "t3.large"
    t = triage(platform, "api-gateway site is slow")
    assert t.state == TaskState.ESCALATED and "largest allowlisted type" in t.recommendation


def test_crashing_service_escalates_after_one_restart(platform, sandbox, clock):
    t = triage(platform, "queue-worker site keeps failing")
    assert any("crash again" in r for r in platform.store.latest_plan(t.id)[0].risks)
    r = run(platform, t, clock)
    assert r.state == TaskState.ESCALATED and len(writes(sandbox)) == 1


def test_start_then_service_down_fails_postcheck(platform, sandbox, clock):
    sandbox.world["instances"][BILLING]["_services"]["nginx"] = "failed"
    t = triage(platform, "billing-api site is down")
    r = run(platform, t, clock)
    assert r.state == TaskState.ESCALATED
    assert "service nginx running" in platform.store.get_task(t.id).outcome


def test_ambiguous_site_asks(platform):
    t = triage(platform, "the inventory website is down")
    assert t.state == TaskState.CLARIFICATION_NEEDED


# ---------------------------------------------------------------- backend and gateway guards
def _inst(platform, iid):
    return platform.reader.describe_instances(instance_ids=[iid])[0]


def test_backend_rejects_restart_of_non_predefined_service(platform):
    from vep.workflows import get_workflow

    wf = get_workflow(TRIAGE)
    with pytest.raises(ValueError, match="predefined"):
        wf.bind_parameters({"action": "restart_service", "service_name": "Spooler", "target_instance_type": None},
                           _inst(platform, WEB), platform.settings, reader=platform.reader)


def test_backend_rejects_mixed_or_unknown_actions(platform):
    from vep.workflows import get_workflow

    wf = get_workflow(TRIAGE)
    inst = _inst(platform, API_GW)
    with pytest.raises(ValueError, match="must be null"):
        wf.bind_parameters({"action": "resize", "service_name": "nginx", "target_instance_type": "t3.medium"},
                           inst, platform.settings, reader=platform.reader)
    with pytest.raises(ValueError, match="not one of the triage actions"):
        wf.bind_parameters({"action": "terminate", "service_name": None, "target_instance_type": None},
                           inst, platform.settings, reader=platform.reader)
    with pytest.raises(ValueError, match="not on the allowlisted instance types"):
        wf.bind_parameters({"action": "resize", "service_name": None, "target_instance_type": "m5.24xlarge"},
                           inst, platform.settings, reader=platform.reader)


def test_tampered_action_after_approval_blocked(platform, sandbox, clock):
    t = triage(platform, "web-portal website is not loading")
    platform.decide(t.id, "bob", True, clock())
    plan = platform.store.latest_plan(t.id)[0]
    platform.store.save_plan(plan.model_copy(update={"parameters": {"action": "start"}}))
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("hash mismatch" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_service_recovered_before_execution_blocked(platform, sandbox, clock):
    t = triage(platform, "web-portal website is not loading")
    platform.decide(t.id, "bob", True, clock())
    sandbox.world["instances"][WEB]["_services"]["W3SVC"] = "running"
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("W3SVC is now running" in x for x in r.reasons)


def test_predefined_service_tag_removed_after_approval_blocked(platform, sandbox, clock):
    t = triage(platform, "web-portal website is not loading")
    platform.decide(t.id, "bob", True, clock())
    del sandbox.world["instances"][WEB]["Tags"]["vep-services"]
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("no longer a predefined service" in x for x in r.reasons)


def test_triage_disabled_rejected(tmp_path, users, sandbox, clock):
    from vep.service import IntakeRejected

    p = make_platform(tmp_path, users, sandbox, clock, enabled_workflows=("restore-stopped-sandbox-server",))
    with pytest.raises(IntakeRejected):
        p.create_task("alice", {"request": "site down", "workflow": TRIAGE})


def test_health_tool_reports_everything_in_one_call(platform):
    import json

    from vep.agent.tools import ToolBox
    from vep.workflows import get_workflow

    tb = ToolBox(settings=platform.settings, reader=platform.reader, workflow=get_workflow(TRIAGE))
    text, err = tb.call("check_server_health", {"instance_id": WEB})
    h = json.loads(text)
    assert not err and h["state"] == "running" and h["ssm"]["ping_status"] == "Online"
    assert h["predefined_services"] == [{"service_name": "W3SVC", "allowlisted_for_restart": True, "status": "stopped"}]
    assert h["status_checks"]["instance_status"] == "ok"


def test_triage_submit_plan_schema_is_strict_friendly():
    from vep.agent.tools import tool_schemas
    from vep.workflows import get_workflow

    submit = {s["name"]: s for s in tool_schemas(get_workflow(TRIAGE))}["submit_plan"]["input_schema"]
    assert submit["properties"]["action"]["enum"] == ["start", "restart_service", "resize"]
    assert set(submit["required"]) >= {"action", "service_name", "target_instance_type"}
