"""Console smoke test: sign in, submit, approve as a different user, execute, view audit."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient

from vep.web.app import create_app


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, user, pw):
    r = client.post("/login", data={"username": user, "password": pw}, follow_redirects=True)
    assert r.status_code == 200 and "Sign out" in r.text
    return r


def test_console_end_to_end(platform):
    app = create_app(platform)
    alice, bob = TestClient(app), TestClient(app)
    assert alice.get("/", follow_redirects=False).status_code == 303
    assert "Invalid" in alice.post("/login", data={"username": "alice", "password": "nope"}, follow_redirects=True).text

    page = login(alice, "alice", "pw-alice")
    r = alice.post("/tasks", data={"csrf": csrf(page.text), "request_text": "billing-api is down, please restore",
                                   "instance_id": "", "app_tag": "", "urgency": "normal"}, follow_redirects=True)
    assert r.status_code == 200
    task_id = re.search(r"/tasks/(T-\d+)", str(r.url)).group(1)
    page = alice.get(f"/tasks/{task_id}")
    assert "Awaiting Approval" in page.text and "StartInstances" in page.text
    assert "Approve StartInstances" not in page.text and "Approve ResizeInstance" not in page.text  # requester cannot approve

    # CSRF is enforced
    assert alice.post(f"/tasks/{task_id}/execute", data={"csrf": "bad"}).status_code == 403

    login(bob, "bob", "pw-bob")
    page = bob.get(f"/tasks/{task_id}")
    plan_hash = re.search(r'name="plan_hash" value="([0-9a-f]{64})"', page.text).group(1)
    r = bob.post(f"/tasks/{task_id}/decision", data={"csrf": csrf(page.text), "decision": "approve", "comment": "ok",
                                                      "plan_hash": plan_hash}, follow_redirects=True)
    assert "Decision recorded" in r.text and "Run approved change" in r.text

    page = alice.get(f"/tasks/{task_id}")
    r = alice.post(f"/tasks/{task_id}/execute", data={"csrf": csrf(page.text)}, follow_redirects=True)
    assert "StartInstances executed" in r.text and "Completed" in r.text
    assert "Hash chain intact" in alice.get("/audit").text
    assert "i-0a1b2c3d4e5f60001" in alice.get("/admin").text


def test_stale_plan_hash_rejected(platform):
    app = create_app(platform)
    t = platform.investigate(platform.create_task("alice", {"request": "billing-api restore"}).id)
    bob = TestClient(app)
    login(bob, "bob", "pw-bob")
    page = bob.get(f"/tasks/{t.id}")
    r = bob.post(f"/tasks/{t.id}/decision", data={"csrf": csrf(page.text), "decision": "approve", "plan_hash": "0" * 64},
                 follow_redirects=True)
    assert "plan changed" in r.text
