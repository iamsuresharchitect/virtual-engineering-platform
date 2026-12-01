"""Run the real boto3 adapters against moto's mocked EC2 (no AWS account needed)."""
from __future__ import annotations

import boto3
import pytest

moto = pytest.importorskip("moto")


@pytest.fixture
def aws(monkeypatch):
    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        ec2 = boto3.client("ec2", region_name="us-east-1")
        ami = ec2.describe_images()["Images"][0]["ImageId"]

        def make(tags):
            iid = ec2.run_instances(ImageId=ami, MinCount=1, MaxCount=1, InstanceType="t3.micro",
                                    TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}])["Instances"][0]["InstanceId"]
            ec2.stop_instances(InstanceIds=[iid])
            return iid

        yield {"poc": make({"vep-poc": "true", "App": "billing-api", "Name": "billing-api-01"}),
               "prod": make({"App": "payments-core", "Name": "payments-core-01"})}


def test_boto_read_and_write_end_to_end(aws, tmp_path, users, clock):
    from vep.agent.heuristic_brain import HeuristicBrain
    from vep.aws.real import BotoRead, BotoWrite
    from vep.config import load_settings
    from vep.models import TaskState
    from vep.service import Platform
    from vep.store import Store

    reader = BotoRead("us-east-1")
    account = reader.caller_account()
    settings = load_settings(config_file=tmp_path / "none.json", data_dir=tmp_path / "d", users_file=tmp_path / "users.json",
                             sandbox_account_id=account, aws_mode="aws", postcheck_timeout_seconds=0.0, postcheck_poll_seconds=0.0)
    p = Platform(settings=settings, store=Store(settings.db_path), users=users, reader=reader,
                 writer_factory=lambda: BotoWrite("us-east-1", role_arn=None), brain=HeuristicBrain(), clock=clock,
                 sleep=lambda s: None)
    t = p.investigate(p.create_task("alice", {"request": "restore billing-api"}).id)
    assert t.state == TaskState.AWAITING_APPROVAL
    assert p.store.latest_plan(t.id)[0].instance_id == aws["poc"]
    p.decide(t.id, "bob", True, clock())
    result = p.execute(t.id, "alice")
    assert result.executed and result.request_id
    state = boto3.client("ec2", region_name="us-east-1").describe_instances(InstanceIds=[aws["poc"]])
    assert state["Reservations"][0]["Instances"][0]["State"]["Name"] in ("pending", "running")
    # untagged instance is invisible to the agent
    t2 = p.investigate(p.create_task("alice", {"request": f"start {aws['prod']}"}).id)
    assert t2.state == TaskState.ESCALATED


def test_boto_resize_end_to_end(aws, tmp_path, users, clock):
    from vep.agent.heuristic_brain import HeuristicBrain
    from vep.aws.real import BotoRead, BotoWrite
    from vep.config import load_settings
    from vep.models import TaskState
    from vep.service import Platform
    from vep.store import Store

    ec2 = boto3.client("ec2", region_name="us-east-1")
    ec2.start_instances(InstanceIds=[aws["poc"]])
    reader = BotoRead("us-east-1")
    settings = load_settings(config_file=tmp_path / "none.json", data_dir=tmp_path / "d", users_file=tmp_path / "users.json",
                             sandbox_account_id=reader.caller_account(), aws_mode="aws", postcheck_timeout_seconds=0.0,
                             postcheck_poll_seconds=0.0)
    p = Platform(settings=settings, store=Store(settings.db_path), users=users, reader=reader,
                 writer_factory=lambda: BotoWrite("us-east-1", role_arn=None), brain=HeuristicBrain(), clock=clock,
                 sleep=lambda s: None)
    t = p.investigate(p.create_task("alice", {"request": "resize billing-api to t3.medium",
                                              "workflow": "resize-sandbox-instance"}).id)
    assert t.state == TaskState.AWAITING_APPROVAL, t.outcome
    p.decide(t.id, "bob", True, clock())
    result = p.execute(t.id, "alice")
    assert result.executed, p.store.get_task(t.id).outcome
    inst = ec2.describe_instances(InstanceIds=[aws["poc"]])["Reservations"][0]["Instances"][0]
    assert inst["InstanceType"] == "t3.medium"
