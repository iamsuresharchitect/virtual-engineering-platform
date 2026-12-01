"""Engineer console: manual intake, queue, plan review, approvals, execution history, audit.

Run with `vep serve`. Authentication uses the POC user directory (stand-in for SSO).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..approvals import ApprovalError
from ..identity import User
from ..models import TaskState
from ..service import IntakeRejected, NotAllowed, Platform

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
COOKIE = "vep_session"
SESSION_HOURS = 8


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def create_app(platform: Platform) -> FastAPI:
    app = FastAPI(title="Virtual Engineering Platform", docs_url=None, redoc_url=None)
    secret = hashlib.sha256(("console:" + platform.settings.approval_signing_key).encode()).digest()
    investigate_lock = threading.Lock()

    # ---------------------------------------------------------------- session helpers
    def make_cookie(username: str) -> str:
        body = _b64(json.dumps({"u": username, "t": datetime.now(timezone.utc).isoformat()}).encode())
        return body + "." + _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())

    def session(request: Request) -> tuple[User, datetime] | None:
        raw = request.cookies.get(COOKIE, "")
        if "." not in raw:
            return None
        body, sig = raw.rsplit(".", 1)
        if not hmac.compare_digest(_b64(hmac.new(secret, body.encode(), hashlib.sha256).digest()), sig):
            return None
        data = json.loads(_unb64(body))
        at = datetime.fromisoformat(data["t"])
        if (datetime.now(timezone.utc) - at).total_seconds() > SESSION_HOURS * 3600:
            return None
        user = platform.users.get(data["u"])
        return (user, at) if user else None

    def csrf_token(request: Request) -> str:
        return _b64(hmac.new(secret, ("csrf:" + request.cookies.get(COOKIE, "")).encode(), hashlib.sha256).digest())[:32]

    def require(request: Request, csrf: str | None = None) -> tuple[User, datetime]:
        s = session(request)
        if s is None:
            raise HTTPException(status_code=303, headers={"Location": "/login"})
        if csrf is not None and not hmac.compare_digest(csrf, csrf_token(request)):
            raise HTTPException(status_code=403, detail="CSRF check failed")
        return s

    def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        s = session(request)
        from ..workflows import REGISTRY

        ctx.update(workflows=[REGISTRY[w] for w in platform.settings.enabled_workflows], registry=REGISTRY,
                   request=request, user=s[0] if s else None, csrf=csrf_token(request), settings=platform.settings,
                   kill_switch=platform.gateway.kill_switch_on(), brain=platform.brain.name, TaskState=TaskState)
        return TEMPLATES.TemplateResponse(request, name, ctx)

    def back(task_id: str, msg: str = "", error: str = "") -> RedirectResponse:
        q = f"?msg={msg}" if msg else (f"?error={error}" if error else "")
        return RedirectResponse(f"/tasks/{task_id}{q}", status_code=303)

    def run_investigation(task_id: str, answer: tuple[str, str] | None = None) -> None:
        with investigate_lock:  # sequential, low-volume processing
            try:
                if answer:
                    platform.answer_clarification(task_id, answer[0], answer[1])
                else:
                    platform.investigate(task_id)
            except Exception as exc:  # noqa: BLE001
                platform.store.add_trace(task_id, "agent_error", {"error": f"{type(exc).__name__}: {exc}"})

    # ---------------------------------------------------------------- auth
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, error: str = ""):
        return render(request, "login.html", error=error)

    @app.post("/login")
    def login(username: str = Form(...), password: str = Form(...)):
        user = platform.users.authenticate(username, password)
        if not user:
            return RedirectResponse("/login?error=Invalid+credentials", status_code=303)
        platform.store.audit(user.username, "user.login", {})
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, make_cookie(user.username), httponly=True, samesite="strict", max_age=SESSION_HOURS * 3600)
        return resp

    @app.post("/logout")
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # ---------------------------------------------------------------- queue & intake
    @app.get("/", response_class=HTMLResponse)
    def queue(request: Request, error: str = ""):
        require(request)
        platform.expire_stale()
        return render(request, "queue.html", tasks=platform.store.list_tasks(), error=error)

    @app.post("/tasks")
    def create(request: Request, background: BackgroundTasks, csrf: str = Form(...), request_text: str = Form(...),
               instance_id: str = Form(""), app_tag: str = Form(""), urgency: str = Form("normal"),
               workflow: str = Form("restore-stopped-sandbox-server"), target_instance_type: str = Form(""),
               service_name: str = Form("")):
        user, _ = require(request, csrf)
        try:
            task = platform.create_task(user.username, {
                "request": request_text, "instance_id": instance_id.strip() or None, "app_tag": app_tag.strip() or None,
                "urgency": urgency, "workflow": workflow, "target_instance_type": target_instance_type.strip() or None,
                "service_name": service_name.strip() or None,
                "account_id": platform.settings.sandbox_account_id, "region": platform.settings.region})
        except (IntakeRejected, NotAllowed) as exc:
            return RedirectResponse(f"/?error={exc}", status_code=303)
        background.add_task(run_investigation, task.id)
        return back(task.id)

    @app.get("/tasks/{task_id}", response_class=HTMLResponse)
    def detail(request: Request, task_id: str, msg: str = "", error: str = ""):
        require(request)
        platform.expire_stale()
        task = platform.store.get_task(task_id)
        if not task:
            raise HTTPException(404)
        latest = platform.store.latest_plan(task_id)
        return render(request, "task.html", task=task, plan=latest[0] if latest else None,
                      plan_version=latest[1] if latest else None, plan_hash=latest[2] if latest else None,
                      approvals=platform.store.approvals_for(task_id), traces=platform.store.traces_for(task_id),
                      events=platform.store.audit_events(task_id), msg=msg, error=error)

    @app.get("/api/tasks/{task_id}")
    def detail_json(request: Request, task_id: str):
        require(request)
        task = platform.store.get_task(task_id)
        if not task:
            raise HTTPException(404)
        return JSONResponse({"task": task.model_dump(mode="json"), "state": task.state.value})

    @app.post("/tasks/{task_id}/clarify")
    def clarify(request: Request, background: BackgroundTasks, task_id: str, csrf: str = Form(...), answer: str = Form(...)):
        user, _ = require(request, csrf)
        task = platform.store.get_task(task_id)
        if not task or task.state != TaskState.CLARIFICATION_NEEDED or task.requester != user.username:
            return back(task_id, error="Only the requester can answer while the agent is waiting")
        background.add_task(run_investigation, task_id, (user.username, answer))
        return back(task_id, msg="Answer sent; the agent is re-investigating")

    @app.post("/tasks/{task_id}/decision")
    def decision(request: Request, task_id: str, csrf: str = Form(...), decision: str = Form(...),
                 comment: str = Form(""), plan_hash: str = Form(...)):
        user, authed_at = require(request, csrf)
        latest = platform.store.latest_plan(task_id)
        if not latest or latest[2] != plan_hash:
            return back(task_id, error="The plan changed while you were reviewing it; review the new version")
        try:
            platform.decide(task_id, user.username, decision == "approve", authed_at, comment or None)
        except (ApprovalError, NotAllowed) as exc:
            return back(task_id, error=str(exc))
        return back(task_id, msg=f"Decision recorded: {decision}")

    @app.post("/tasks/{task_id}/execute")
    def execute(request: Request, task_id: str, csrf: str = Form(...)):
        user, _ = require(request, csrf)
        try:
            result = platform.execute(task_id, user.username)
        except NotAllowed as exc:
            return back(task_id, error=str(exc))
        if result.executed:
            return back(task_id, msg=f"StartInstances executed (request {result.request_id}); final state {result.state.value}")
        return back(task_id, error="Blocked by policy gateway: " + "; ".join(result.reasons))

    # ---------------------------------------------------------------- audit & admin
    @app.get("/audit", response_class=HTMLResponse)
    def audit(request: Request):
        require(request)
        ok, msg = platform.store.verify_audit_chain()
        return render(request, "audit.html", events=list(reversed(platform.store.audit_events())), chain_ok=ok, chain_msg=msg)

    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request, msg: str = ""):
        user, _ = require(request)
        instances = []
        try:
            instances = platform.reader.describe_instances(
                tag_filters={platform.settings.target_tag_key: platform.settings.target_tag_value})
        except Exception as exc:  # noqa: BLE001
            msg = msg or f"Could not read sandbox: {type(exc).__name__}"
        return render(request, "admin.html", instances=instances, msg=msg, users=platform.users.all())

    @app.post("/admin/killswitch")
    def killswitch(request: Request, csrf: str = Form(...), state: str = Form(...)):
        user, _ = require(request, csrf)
        try:
            platform.gateway.set_kill_switch(state == "on", user.username)
        except PermissionError as exc:
            return RedirectResponse(f"/admin?msg={exc}", status_code=303)
        return RedirectResponse(f"/admin?msg=Kill+switch+{state}", status_code=303)

    @app.post("/admin/reset-sandbox")
    def reset_sandbox(request: Request, csrf: str = Form(...)):
        user, _ = require(request, csrf)
        if not user.has("admin") or platform.settings.aws_mode != "simulated":
            return RedirectResponse("/admin?msg=Only+admins+can+reset+the+simulated+sandbox", status_code=303)
        from ..aws.simulated import default_world

        platform.reader.sb.world.clear()  # type: ignore[attr-defined]
        platform.reader.sb.world.update(default_world())  # type: ignore[attr-defined]
        platform.store.audit(user.username, "sandbox.reset", {"mode": "simulated"})
        return RedirectResponse("/admin?msg=Simulated+sandbox+reset", status_code=303)

    return app
