"""Workflow 3: restart a stopped service on a running sandbox server, under the same governance."""
from __future__ import annotations

import pytest

from vep.aws.base import AmbiguousWriteOutcome
from vep.models import TaskState

from .conftest import make_platform, writes

RESTART = "restart-sandbox-service"
WEB = "i-0a1b2c3d4e5f60012"      # web-portal-01, Windows, W3SVC stopped
QUEUE = "i-0a1b2c3d4e5f60013"    # queue-worker-01, Linux, queue-consumer failed, crashes again after restart
FILES = "i-0a1b2c3d4e5f60014"    # file-share-01, SSM agent ConnectionLost


def restart(platform, text, **fields):
    t = platform.create_task("alice", {"request": text, "workflow": RESTART, **fields})
    return platform.investigate(t.id)


def approve_and_run(platform, t, clock):
    platform.decide(t.id, "bob", True, clock())
    return platform.execute(t.id, "alice")


def test_stopped_service_is_restarted_and_validated(platform, sandbox, clock):
    t = restart(platform, "IIS on web-portal is down, W3SVC please bring it back")
    assert t.state == TaskState.AWAITING_APPROVAL, t.outcome
    plan = platform.store.latest_plan(t.id)[0]
    assert plan.operation == "RestartService" and plan.instance_id == WEB
    assert plan.parameters == {"service_name": "W3SVC", "platform": "Windows", "observed_status": "stopped"}
    assert plan.runbook_version.startswith("RB-SVC-RESTART v1.0")
    r = approve_and_run(platform, t, clock)
    approval_conditions = platform.store.approvals_for(t.id)[0].conditions
    assert any("W3SVC must still be stopped or failed" in c for c in approval_conditions)
    assert r.state == TaskState.COMPLETED, platform.store.get_task(t.id).outcome
    assert [w["op"] for w in writes(sandbox)] == ["SendCommand:VEP-RestartService"]
    assert sandbox.world["instances"][WEB]["_services"]["W3SVC"] == "running"
    assert r.postchecks[0] == {"name": "service W3SVC running", "observed": "running", "passed": True}
    executed = [e for e in platform.store.audit_events(t.id) if e.kind == "write.executed"]
    assert executed[0].detail["document"] == "VEP-RestartService" and executed[0].detail["service_name"] == "W3SVC"


def test_missing_service_name_asks(platform):
    t = restart(platform, "something on web-portal is broken, restart it")
    assert t.state == TaskState.CLARIFICATION_NEEDED and "W3SVC" in t.clarification_question
    t = platform.answer_clarification(t.id, "alice", "W3SVC")
    assert t.state == TaskState.AWAITING_APPROVAL


def test_running_service_no_action(platform, sandbox):
    t = restart(platform, "restart the Spooler on web-portal")
    assert t.state == TaskState.NO_ACTION_NEEDED
    assert writes(sandbox) == []


def test_service_not_on_allowlist_escalates(platform, sandbox):
    t = restart(platform, "restart sql server on web-portal", service_name="MSSQLSERVER")
    assert t.state == TaskState.ESCALATED and "allowlist" in t.recommendation
    assert writes(sandbox) == []


def test_ssm_offline_escalates(platform, sandbox):
    t = restart(platform, "file-share LanmanServer is down")
    assert t.state == TaskState.ESCALATED and "SSM" in t.recommendation
    assert writes(sandbox) == []


def test_stopped_server_escalates_to_restore(platform, sandbox):
    t = restart(platform, "billing-api nginx is down", service_name="nginx")
    assert t.state == TaskState.ESCALATED and "restore" in t.recommendation
    assert writes(sandbox) == []


def test_service_that_crashes_again_escalates_without_retry(platform, sandbox, clock):
    t = restart(platform, "queue-consumer on queue-worker keeps dying")
    assert t.state == TaskState.AWAITING_APPROVAL
    assert any("crash again" in r for r in platform.store.latest_plan(t.id)[0].risks)
    r = approve_and_run(platform, t, clock)
    assert r.state == TaskState.ESCALATED
    assert len(writes(sandbox)) == 1  # one restart, never retried
    assert "postchecks failed: service queue-consumer running" in platform.store.get_task(t.id).outcome


def test_restart_command_failure_escalates(platform, sandbox, clock):
    sandbox.world["instances"][WEB]["_restart_behavior"] = "command_failed"
    t = restart(platform, "W3SVC on web-portal is down")
    r = approve_and_run(platform, t, clock)
    assert r.state == TaskState.ESCALATED and len(writes(sandbox)) == 1
    assert "ended Failed" in platform.store.get_task(t.id).outcome


def test_ambiguous_restart_escalates(platform, sandbox, clock):
    sandbox.world["instances"][WEB]["_restart_behavior"] = "ambiguous"
    t = restart(platform, "W3SVC on web-portal is down")
    assert approve_and_run(platform, t, clock).state == TaskState.ESCALATED
    assert "Write outcome unknown" in platform.store.get_task(t.id).outcome


def test_service_recovered_before_execution_is_blocked(platform, sandbox, clock):
    t = restart(platform, "W3SVC on web-portal is down")
    platform.decide(t.id, "bob", True, clock())
    sandbox.world["instances"][WEB]["_services"]["W3SVC"] = "running"  # someone fixed it meanwhile
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("W3SVC is now running" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_ssm_lost_after_approval_is_blocked(platform, sandbox, clock):
    t = restart(platform, "W3SVC on web-portal is down")
    platform.decide(t.id, "bob", True, clock())
    sandbox.world["instances"][WEB]["_ssm"] = "ConnectionLost"
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("SSM agent is ConnectionLost" in x for x in r.reasons)


def test_allowlist_shrunk_after_approval_is_blocked(tmp_path, users, sandbox, clock):
    p = make_platform(tmp_path, users, sandbox, clock)
    t = p.investigate(p.create_task("alice", {"request": "W3SVC on web-portal is down", "workflow": RESTART}).id)
    p.decide(t.id, "bob", True, clock())
    p2 = make_platform(tmp_path, users, sandbox, clock, allowed_services=("nginx",))
    r = p2.execute(t.id, "alice")
    assert not r.executed and any("not an allowlisted service" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_tampered_service_name_blocked(platform, sandbox, clock):
    t = restart(platform, "W3SVC on web-portal is down")
    platform.decide(t.id, "bob", True, clock())
    plan = platform.store.latest_plan(t.id)[0]
    platform.store.save_plan(plan.model_copy(update={"parameters": {**plan.parameters, "service_name": "Spooler"}}))
    r = platform.execute(t.id, "alice")
    assert not r.executed and any("hash mismatch" in x for x in r.reasons)
    assert writes(sandbox) == []


def test_backend_rejects_plan_for_unallowlisted_service(platform):
    """Even if the agent proposes it, the backend binding refuses a service outside the allowlist."""
    from vep.workflows import get_workflow

    wf = get_workflow(RESTART)
    inst = platform.reader.describe_instances(instance_ids=[WEB])[0]
    with pytest.raises(ValueError, match="allowlisted"):
        wf.bind_parameters({"service_name": "MSSQLSERVER"}, inst, platform.settings, reader=platform.reader)
    with pytest.raises(ValueError, match="not a valid service name"):
        wf.bind_parameters({"service_name": "W3SVC; shutdown /s"}, inst, platform.settings, reader=platform.reader)


def test_service_tool_refuses_bad_names_and_out_of_scope(platform):
    from vep.agent.tools import ToolBox
    from vep.workflows import get_workflow

    tb = ToolBox(settings=platform.settings, reader=platform.reader, workflow=get_workflow(RESTART))
    text, err = tb.call("get_service_status", {"instance_id": WEB, "service_name": "x && rm -rf /"})
    assert err and "not a valid service name" in text
    text, err = tb.call("get_service_status", {"instance_id": "i-0f9e8d7c6b5a40009", "service_name": "nginx"})
    assert err and "not an instance in the POC sandbox scope" in text


# ---------------------------------------------------------------- real adapter, with a fake SSM client
class _FakeSSM:
    class exceptions:
        class InvocationDoesNotExist(Exception):
            pass

    def __init__(self, final_status):
        self.final_status = final_status
        self.sent = []

    def send_command(self, **kw):
        self.sent.append(kw)
        return {"Command": {"CommandId": "cmd-1"}, "ResponseMetadata": {}}

    def get_command_invocation(self, **kw):
        return {"Status": self.final_status, "StandardOutputContent": "restarted\n", "StandardErrorContent": ""}


class _FakeSession:
    def __init__(self, ssm):
        self.ssm = ssm

    def client(self, name, **kw):
        return self.ssm if name == "ssm" else object()


def test_boto_restart_uses_only_the_restart_document():
    from vep.aws.real import BotoWrite

    ssm = _FakeSSM("Success")
    w = BotoWrite("us-east-1", role_arn=None, session=_FakeSession(ssm))
    r = w.restart_service("i-0a1b2c3d4e5f60012", "W3SVC")
    assert r["status"] == "Success" and r["request_id"] == "cmd-1"
    assert ssm.sent[0]["DocumentName"] == "VEP-RestartService"
    assert ssm.sent[0]["Parameters"] == {"ServiceName": ["W3SVC"]}


def test_boto_restart_that_never_finishes_is_ambiguous():
    from vep.aws.real import BotoWrite

    w = BotoWrite("us-east-1", role_arn=None, session=_FakeSession(_FakeSSM("InProgress")), command_timeout=0)
    with pytest.raises(AmbiguousWriteOutcome):
        w.restart_service("i-0a1b2c3d4e5f60012", "W3SVC")


def test_claude_tool_schemas_for_restart():
    from vep.agent.tools import tool_schemas
    from vep.workflows import get_workflow

    schemas = {s["name"]: s for s in tool_schemas(get_workflow(RESTART))}
    assert {"get_ssm_status", "get_service_status"} <= set(schemas)
    assert "service_name" in schemas["submit_plan"]["input_schema"]["required"]
