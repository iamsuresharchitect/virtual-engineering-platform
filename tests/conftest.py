from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from vep.agent.heuristic_brain import HeuristicBrain
from vep.aws.simulated import SimulatedSandbox
from vep.config import load_settings
from vep.identity import UserDirectory
from vep.service import Platform
from vep.store import Store


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def users(tmp_path):
    d = UserDirectory(tmp_path / "users.json")
    d.add("alice", "Alice (requester)", {"requester"}, "pw-alice")
    d.add("bob", "Bob (approver)", {"approver"}, "pw-bob")
    d.add("dana", "Dana (requester+approver)", {"requester", "approver"}, "pw-dana")
    d.add("carol", "Carol (admin)", {"admin"}, "pw-carol")
    d.save()
    return d


@pytest.fixture
def sandbox():
    return SimulatedSandbox()


def make_platform(tmp_path, users, sandbox, clock, brain=None, **overrides):
    settings = load_settings(
        config_file=tmp_path / "none.json", data_dir=tmp_path / "data", users_file=tmp_path / "users.json",
        postcheck_timeout_seconds=0.0, postcheck_poll_seconds=0.0, brain="heuristic", **overrides,
    )
    return Platform(settings=settings, store=Store(settings.db_path), users=users, reader=sandbox.reader(),
                    writer_factory=sandbox.writer, brain=brain or HeuristicBrain(), clock=clock, sleep=lambda s: None)


@pytest.fixture
def platform(tmp_path, users, sandbox, clock):
    return make_platform(tmp_path, users, sandbox, clock)


def writes(sandbox):
    return sandbox.world["write_log"]
