"""Offline reasoning engine for demos, CI and environments without model access.

It follows the runbook's decision tree using the same tool surface and the same
proposal path as the Claude brain, so every governance control is exercised
identically. It is NOT the agentic intelligence the POC is evaluating: it
cannot interpret free-form requests beyond simple matching. Use the Claude
brain for the reasoning scenarios in WP4.
"""
from __future__ import annotations

import re
from typing import Any

from ..workflows.resize_instance import find_instance_type
from ..workflows.restart_service import find_service_name
from .tools import ToolBox

INSTANCE_RE = re.compile(r"\bi-[0-9a-f]{8,17}\b")


class HeuristicBrain:
    name = "heuristic"

    def run(self, toolbox: ToolBox, context: dict[str, Any]) -> None:
        call = lambda _tool, **args: _call(toolbox, _tool, args)  # noqa: E731
        inp = context["input"]
        text = " ".join([inp["request"], *[a for _, a in context.get("clarifications", [])]])
        ev: list[dict[str, str]] = []
        workflow_id = toolbox.workflow.id
        target = self._resolve_target(call, inp, text, ev)
        if target is None:
            return
        inst = call("describe_instance", instance_id=target)
        if "error" in inst:
            call("escalate", reason=f"Target {target} cannot be acted on: {inst['error']}",
                 evidence=[{"source": "describe_instance", "fact": inst["error"]}])
            return
        if workflow_id == "website-triage":
            self._triage(call, toolbox, target, ev)
        elif workflow_id == "resize-sandbox-instance":
            self._resize(call, toolbox, inp, text, target, inst, ev)
        elif workflow_id == "restart-sandbox-service":
            self._restart(call, toolbox, inp, text, target, inst, ev)
        else:
            self._restore(call, target, inst, ev)

    @staticmethod
    def _resolve_target(call, inp: dict[str, Any], text: str, ev: list[dict[str, str]]) -> str | None:
        # 1. Identify the target ----------------------------------------------------
        ids = INSTANCE_RE.findall(text)
        if inp.get("instance_id"):
            ids.insert(0, inp["instance_id"])
        ids = list(dict.fromkeys(ids))
        if len(ids) > 1:
            call("request_clarification", question=f"Your request mentions several instances ({', '.join(ids)}). "
                                                   "This workflow changes one server per task. Which one do you mean?")
            return None
        if ids:
            target = ids[0]
        else:
            all_poc = call("find_instances", app="", name="", owner="")
            if "error" in all_poc:
                call("escalate", reason=f"Could not search the sandbox: {all_poc['error']}", evidence=[])
                return None
            wanted = (inp.get("app_tag") or "").lower()
            norm = " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "

            def mentioned(value: str | None) -> bool:
                v = re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()
                return bool(v) and f" {v} " in norm

            by_name = [i for i in all_poc["instances"] if not wanted and mentioned(i["name"])]
            matches = by_name or [i for i in all_poc["instances"]
                                  if (wanted and wanted == (i["app"] or "").lower())
                                  or (not wanted and mentioned(i["app"]))]
            if not matches:
                call("request_clarification", question="I could not match your request to a sandbox server. Which instance "
                                                       "ID, Name or App tag do you mean?")
                return None
            if len(matches) > 1:
                options = "; ".join(f"{m['instance_id']} ({m['name']}, {m['state']})" for m in matches)
                call("request_clarification", question=f"More than one server matches: {options}. Which one do you mean?")
                return None
            target = matches[0]["instance_id"]
            ev.append({"source": "find_instances", "fact": f"Request resolved to {target} ({matches[0]['name']}, app {matches[0]['app']})"})
        return target

    @staticmethod
    def _restore(call, target: str, inst: dict[str, Any], ev: list[dict[str, str]]) -> None:
        # 2. Current state ----------------------------------------------------------
        state = inst["state"]
        ev.append({"source": "describe_instance", "fact": f"{target} ({inst['name']}) is {state}"})
        if state == "running":
            cpu = call("get_cpu_utilization", instance_id=target, hours=6)
            status = call("get_instance_status", instance_id=target)
            ev.append({"source": "get_instance_status", "fact": f"system {status.get('system_status')}, instance {status.get('instance_status')}"})
            ev.append({"source": "get_cpu_utilization", "fact": f"average CPU {cpu.get('average_cpu_percent')}% over 6h"})
            call("recommend_no_action", reason=f"{inst['name']} ({target}) is already running, so no start is needed (runbook 2.1).", evidence=ev)
            return
        if state == "pending":
            call("recommend_no_action", reason="A start is already in progress (runbook 2.2).", evidence=ev)
            return
        if state in ("stopping", "shutting-down"):
            call("request_clarification", question=f"{target} is currently {state}. Shall I re-check once it has stopped? (runbook 2.3)")
            return
        if state != "stopped":
            call("escalate", reason=f"{target} is {state} and cannot be started (runbook 2.4).", evidence=ev)
            return

        # 3. Why it stopped ---------------------------------------------------------
        risks: list[str] = []
        reason = inst.get("state_transition_reason") or ""
        code = (inst.get("state_reason") or {}).get("Code") or ""
        ev.append({"source": "describe_instance", "fact": f"Stop reason: {reason or 'unknown'} ({code or 'no code'})"})
        tags = inst.get("tags", {})
        if tags.get("vep-do-not-start", "").lower() == "true":
            ev.append({"source": "describe_instance", "fact": f"Owner hold tag vep-do-not-start=true: {tags.get('vep-do-not-start-reason', 'no reason given')}"})
            call("escalate", reason="The owner has placed a do-not-start hold on this server (runbook 4.1). Confirm with the owner before any start.", evidence=ev)
            return
        if "vep-schedule" in tags or "scheduled" in reason.lower():
            risks.append(f"Stopped by a scheduler (schedule {tags.get('vep-schedule', 'unknown')}); it may be stopped again at the next scheduled stop (runbook 3.3).")
        if code.startswith("Server.") or "server." in reason.lower():
            risks.append("Previous stop was caused by a host-side failure; watch both status checks closely (runbook 3.4).")

        # 4. Prerequisites ----------------------------------------------------------
        vols = call("get_volumes", instance_id=target)
        bad = [v for v in vols.get("volumes", []) if v["state"] not in ("in-use", "available")]
        ev.append({"source": "get_volumes", "fact": ", ".join(f"{v['volume_id']} {v['state']}" for v in vols.get("volumes", [])) or "no volumes found"})
        if bad or not vols.get("volumes"):
            call("escalate", reason="An attached EBS volume is not healthy, so a start would likely fail (runbook 4.2).", evidence=ev)
            return
        if code.startswith("Server."):
            cpu = call("get_cpu_utilization", instance_id=target, hours=24)
            ev.append({"source": "get_cpu_utilization", "fact": f"{cpu.get('datapoints')} datapoints in last 24h, average {cpu.get('average_cpu_percent')}%"})

        # 5. Plan ------------------------------------------------------------------
        call(
            "submit_plan",
            instance_id=target,
            summary=f"Start {inst['name']} ({target}, {inst['instance_type']}): it is stopped, in scope, has no owner hold "
                    f"and its volumes are healthy.",
            evidence=ev,
            risks=risks or ["Low: user-initiated stop, healthy volumes."],
            prechecks=["Instance still stopped", "Still tagged vep-poc=true", "No vep-do-not-start tag"],
            postchecks=["State running", "System status ok", "Instance status ok within 5 minutes"],
        )


    @staticmethod
    def _resize(call, toolbox: ToolBox, inp: dict[str, Any], text: str, target: str, inst: dict[str, Any],
                ev: list[dict[str, str]]) -> None:
        settings = toolbox.settings
        wanted = (inp.get("target_instance_type") or find_instance_type(text) or "").lower()
        state, current = inst["state"], inst["instance_type"]
        ev.append({"source": "describe_instance", "fact": f"{target} ({inst['name']}) is {state}, type {current}"})
        if not wanted:
            call("request_clarification", question=f"{inst['name']} is currently {current}. Which instance type should it "
                                                   f"become? Allowed: {', '.join(settings.allowed_instance_types)}. (runbook 2.1)")
            return
        if wanted not in settings.allowed_instance_types:
            call("escalate", reason=f"{wanted} is not on the sandbox allowlist ({', '.join(settings.allowed_instance_types)}) "
                                    "(runbook 2.2).", evidence=ev)
            return
        if wanted == current:
            call("recommend_no_action", reason=f"{inst['name']} is already {current}; no resize needed (runbook 2.3).", evidence=ev)
            return
        if state not in ("running", "stopped"):
            call("request_clarification", question=f"{target} is {state}. Shall I re-check once it is running or stopped? (runbook 3.1)")
            return
        tags = inst.get("tags", {})
        if tags.get("vep-do-not-start", "").lower() == "true":
            ev.append({"source": "describe_instance", "fact": "Owner hold tag vep-do-not-start=true"})
            call("escalate", reason="The owner has placed a hold on this server (runbook 3.2). Confirm with the owner first.", evidence=ev)
            return
        vols = call("get_volumes", instance_id=target)
        bad = [v for v in vols.get("volumes", []) if v["state"] not in ("in-use", "available")]
        ev.append({"source": "get_volumes", "fact": ", ".join(f"{v['volume_id']} {v['state']}" for v in vols.get("volumes", [])) or "no volumes found"})
        if bad or not vols.get("volumes"):
            call("escalate", reason="An attached EBS volume is not healthy; a stop/start could fail (runbook 3.3).", evidence=ev)
            return
        risks: list[str] = []
        if state == "running":
            cpu = call("get_cpu_utilization", instance_id=target, hours=24)
            avg = cpu.get("average_cpu_percent")
            ev.append({"source": "get_cpu_utilization", "fact": f"average CPU {avg}% over 24h"})
            risks.append("Downtime: the instance is running and will be stopped, resized and started (runbook 4.1).")
            order = list(settings.allowed_instance_types)
            smaller = current in order and order.index(wanted) < order.index(current)
            if avg is not None and smaller and avg > 60:
                risks.append(f"Downsizing while CPU averages {avg}%; the smaller type may be overloaded (runbook 4.2).")
            if avg is not None and not smaller and avg < 10:
                risks.append(f"Upsizing while CPU averages only {avg}%; confirm the reason with the requester (runbook 4.2).")
        else:
            risks.append("Instance is stopped; it will be resized and left stopped (runbook 4.1).")
        call(
            "submit_plan",
            instance_id=target,
            summary=f"Resize {inst['name']} ({target}) from {current} to {wanted}.",
            evidence=ev,
            risks=risks,
            prechecks=[f"Instance type still {current}", f"Instance still {state}", "Still tagged vep-poc=true", "No hold tag"],
            postchecks=[f"Instance type {wanted}", f"State {state}"] + (["System and instance status ok"] if state == "running" else []),
            target_instance_type=wanted,
        )

    @staticmethod
    def _restart(call, toolbox: ToolBox, inp: dict[str, Any], text: str, target: str, inst: dict[str, Any],
                 ev: list[dict[str, str]]) -> None:
        settings = toolbox.settings
        name = (inp.get("service_name") or find_service_name(text, settings.allowed_services) or "").strip()
        state = inst["state"]
        ev.append({"source": "describe_instance", "fact": f"{target} ({inst['name']}) is {state}"})
        if state != "running":
            call("escalate", reason=f"{inst['name']} is {state}: the server itself is down, not just a service. "
                                    "Raise a restore task instead (runbook 3.1).", evidence=ev)
            return
        if inst.get("tags", {}).get("vep-do-not-start", "").lower() == "true":
            call("escalate", reason="The owner has placed a hold on this server (runbook 3.2).", evidence=ev)
            return
        ssm = call("get_ssm_status", instance_id=target)
        if not ssm.get("managed_by_ssm") or ssm.get("ping_status") != "Online":
            ev.append({"source": "get_ssm_status", "fact": f"SSM agent: {ssm.get('ping_status', 'not managed')}"})
            call("escalate", reason=f"The SSM agent on {inst['name']} is not Online, so the platform cannot check or "
                                    "restart services there (runbook 3.3). An engineer needs to look at the server.", evidence=ev)
            return
        ev.append({"source": "get_ssm_status", "fact": f"SSM agent Online, platform {ssm.get('platform')}"})
        status = call("get_instance_status", instance_id=target)
        ev.append({"source": "get_instance_status", "fact": f"system {status.get('system_status')}, instance {status.get('instance_status')}"})
        if status.get("instance_status") == "impaired" or status.get("system_status") == "impaired":
            call("escalate", reason="EC2 status checks are impaired; this needs an engineer, not a service restart (runbook 3.4).", evidence=ev)
            return
        if not name:
            call("request_clarification", question=f"Which service on {inst['name']} is down? Please give the exact service "
                                                   f"name. Allowlisted for restart: {', '.join(settings.allowed_services)}. (runbook 2.1)")
            return
        svc = call("get_service_status", instance_id=target, service_name=name)
        if "error" in svc:
            call("escalate", reason=f"Could not read the status of {name}: {svc['error']}", evidence=ev)
            return
        ev.append({"source": "get_service_status", "fact": f"service {name} is {svc['status']}"})
        if not svc.get("allowlisted_for_restart"):
            call("escalate", reason=f"{name} is not on the restart allowlist ({', '.join(settings.allowed_services)}) "
                                    "(runbook 2.2).", evidence=ev)
            return
        if svc["status"] == "running":
            call("recommend_no_action", reason=f"{name} is already running on {inst['name']} (runbook 4.2).", evidence=ev)
            return
        if svc["status"] not in ("stopped", "failed"):
            call("escalate", reason=f"{name} is {svc['status']} on {inst['name']}; check the name or the install (runbook 4.3).", evidence=ev)
            return
        risks = ["A restart briefly interrupts anything that depends on this service (runbook 5.4)."]
        if svc["status"] == "failed":
            risks.append("The service crashed (failed state); it may crash again after the restart (runbook 4.4).")
        call(
            "submit_plan",
            instance_id=target,
            summary=f"Restart {name} on {inst['name']} ({target}, {ssm.get('platform')}): the service is {svc['status']}, "
                    "the server is running and reachable by SSM.",
            evidence=ev,
            risks=risks,
            prechecks=["Instance still running", "SSM agent Online", f"{name} still stopped or failed", "Service allowlisted", "No hold tag"],
            postchecks=[f"{name} running and still running one poll later", "Instance status checks ok"],
            service_name=name,
        )

    @staticmethod
    def _triage(call, toolbox: ToolBox, target: str, ev: list[dict[str, str]]) -> None:
        settings = toolbox.settings
        h = call("check_server_health", instance_id=target)
        if "error" in h:
            call("escalate", reason=f"Could not check {target}: {h['error']}", evidence=ev)
            return
        name, state = h["name"], h["state"]
        sc = h.get("status_checks", {})
        svcs = h["predefined_services"] if isinstance(h["predefined_services"], list) else []
        ev.append({"source": "check_server_health", "fact": f"{name} ({target}) is {state}, type {h['instance_type']}"})

        def plan(action, summary, risks, prechecks, postchecks, service_name=None, target_type=None):
            call("submit_plan", instance_id=target, summary=summary, evidence=ev, risks=risks, prechecks=prechecks,
                 postchecks=postchecks, action=action, service_name=service_name, target_instance_type=target_type)

        if h["owner_hold"]:
            ev.append({"source": "check_server_health", "fact": "Owner hold tag vep-do-not-start=true"})
            call("escalate", reason=f"The owner has placed a hold on {name} (runbook 2.2). Confirm with the owner first.", evidence=ev)
            return
        bad_vols = [v for v in h["volumes"] if v["state"] not in ("in-use", "available")]
        if bad_vols or not h["volumes"]:
            ev.append({"source": "check_server_health", "fact": ", ".join(f"{v['volume_id']} {v['state']}" for v in h["volumes"]) or "no volumes"})
            call("escalate", reason=f"An attached EBS volume on {name} is not healthy (runbook 2.3).", evidence=ev)
            return
        # 3.1 stopped server
        if state == "stopped":
            ev.append({"source": "check_server_health", "fact": f"Stop reason: {h.get('stop_reason') or 'unknown'}"})
            risks = []
            reason = (h.get("stop_reason") or "").lower()
            if "scheduled" in reason:
                risks.append("Stopped by a scheduler; it may be stopped again at the next scheduled stop (RB-EC2-START 3.3).")
            if "server." in reason:
                risks.append("Previous stop was a host-side failure; watch status checks closely (RB-EC2-START 3.4).")
            plan("start", f"The site is down because {name} is stopped. Start it.",
                 risks or ["Low: user-initiated stop, healthy volumes."],
                 ["Instance still stopped", "Still tagged vep-poc=true", "No hold tag"],
                 ["State running", "Status checks ok", "Predefined services running"])
            return
        if state != "running":
            call("request_clarification", question=f"{name} is {state}. Shall I re-check in a few minutes? (runbook 3.2)")
            return
        ev.append({"source": "check_server_health", "fact": f"status checks: system {sc.get('system_status')}, instance {sc.get('instance_status')}"})
        if "impaired" in (sc.get("system_status"), sc.get("instance_status")):
            call("escalate", reason=f"{name} is running but its status checks are impaired; an engineer needs to look (runbook 3.3).", evidence=ev)
            return
        ssm = h["ssm"]
        if ssm.get("ping_status") != "Online":
            ev.append({"source": "check_server_health", "fact": f"SSM agent: {ssm.get('ping_status', 'not managed')}"})
            call("escalate", reason=f"The SSM agent on {name} is not Online, so its services cannot be checked or "
                                    "restarted (runbook 3.4).", evidence=ev)
            return
        for s in svcs:
            ev.append({"source": "check_server_health", "fact": f"service {s['service_name']} is {s['status']}"})
        down = [s for s in svcs if s["status"] in ("stopped", "failed")]
        if down:
            first = down[0]
            if not first["allowlisted_for_restart"]:
                call("escalate", reason=f"{first['service_name']} is down but not on the restart allowlist (runbook 3.5).", evidence=ev)
                return
            risks = ["A restart briefly interrupts the site."]
            if first["status"] == "failed":
                risks.append("The service crashed (failed state); it may crash again (RB-SVC-RESTART 4.4).")
            if len(down) > 1:
                risks.append("Also down: " + ", ".join(s["service_name"] for s in down[1:]) + "; raise a new triage task after this fix.")
            plan("restart_service", f"The site is down because {first['service_name']} is {first['status']} on {name}. Restart it.",
                 risks, ["Instance running", "SSM agent Online", f"{first['service_name']} still down", "Service allowlisted"],
                 [f"{first['service_name']} running and still running one poll later", "Status checks ok"],
                 service_name=first["service_name"])
            return
        cpu = h.get("cpu_average_24h_percent")
        ev.append({"source": "check_server_health", "fact": f"average CPU {cpu}% over 24h"})
        if cpu is not None and cpu >= 80:
            order = list(settings.allowed_instance_types)
            cur = h["instance_type"]
            nxt = order[order.index(cur) + 1] if cur in order and order.index(cur) + 1 < len(order) else None
            if nxt is None:
                call("escalate", reason=f"{name} is overloaded ({cpu}% CPU) but already at the largest allowlisted type "
                                        f"or off the list ({cur}) (runbook 3.6).", evidence=ev)
                return
            plan("resize", f"The site is slow because {name} is overloaded ({cpu}% average CPU on {cur}). Resize to {nxt}.",
                 ["Downtime: the server is stopped, resized and started (RB-EC2-RESIZE 4.1)."],
                 [f"Instance type still {cur}", "Instance still running", "No hold tag"],
                 [f"Instance type {nxt}", "State running", "Status checks ok", "Predefined services running"],
                 target_type=nxt)
            return
        call("escalate", reason=f"{name} looks healthy: running, status checks ok, predefined services running, CPU {cpu}%. "
                                "The fault is likely in the application, network or DNS, which this role does not "
                                "change (runbook 3.7).", evidence=ev)


def _call(toolbox: ToolBox, name: str, args: dict[str, Any]) -> dict[str, Any]:
    import json

    text, _ = toolbox.call(name, args)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"error": "unreadable tool output"}
