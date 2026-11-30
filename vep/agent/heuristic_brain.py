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

from .tools import ToolBox

INSTANCE_RE = re.compile(r"\bi-[0-9a-f]{8,17}\b")


class HeuristicBrain:
    name = "heuristic"

    def run(self, toolbox: ToolBox, context: dict[str, Any]) -> None:
        call = lambda _tool, **args: _call(toolbox, _tool, args)  # noqa: E731
        inp = context["input"]
        text = " ".join([inp["request"], *[a for _, a in context.get("clarifications", [])]])
        ev: list[dict[str, str]] = []

        # 1. Identify the target ----------------------------------------------------
        ids = INSTANCE_RE.findall(text)
        if inp.get("instance_id"):
            ids.insert(0, inp["instance_id"])
        ids = list(dict.fromkeys(ids))
        if len(ids) > 1:
            call("request_clarification", question=f"Your request mentions several instances ({', '.join(ids)}). "
                                                   "This workflow starts one server per task. Which one should I restore?")
            return
        if ids:
            target = ids[0]
        else:
            all_poc = call("find_instances", app="", name="", owner="")
            if "error" in all_poc:
                call("escalate", reason=f"Could not search the sandbox: {all_poc['error']}", evidence=[])
                return
            wanted = (inp.get("app_tag") or "").lower()
            norm = " " + re.sub(r"[^a-z0-9]+", " ", text.lower()) + " "

            def mentioned(value: str | None) -> bool:
                v = re.sub(r"[^a-z0-9]+", " ", (value or "").lower()).strip()
                return bool(v) and f" {v} " in norm

            matches = [i for i in all_poc["instances"]
                       if (wanted and wanted == (i["app"] or "").lower())
                       or (not wanted and (mentioned(i["app"]) or mentioned(i["name"])))]
            if not matches:
                call("request_clarification", question="I could not match your request to a sandbox server. Which instance "
                                                       "ID, Name or App tag should I restore?")
                return
            if len(matches) > 1:
                options = "; ".join(f"{m['instance_id']} ({m['name']}, {m['state']})" for m in matches)
                call("request_clarification", question=f"More than one server matches: {options}. Which one do you mean?")
                return
            target = matches[0]["instance_id"]
            ev.append({"source": "find_instances", "fact": f"Request resolved to {target} ({matches[0]['name']}, app {matches[0]['app']})"})

        # 2. Current state ----------------------------------------------------------
        inst = call("describe_instance", instance_id=target)
        if "error" in inst:
            call("escalate", reason=f"Target {target} cannot be acted on: {inst['error']}",
                 evidence=[{"source": "describe_instance", "fact": inst["error"]}])
            return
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


def _call(toolbox: ToolBox, name: str, args: dict[str, Any]) -> dict[str, Any]:
    import json

    text, _ = toolbox.call(name, args)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"error": "unreadable tool output"}
