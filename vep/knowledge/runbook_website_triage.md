# Runbook: Website down or slow (triage and fix)

Runbook ID: RB-WEB-TRIAGE
Version: 1.0
Owner: Cloud SME (sandbox)

This is the PoC pilot workflow. A user reports that a website is down or slow. Find the
server behind the site, check its overall health and its predefined services, and propose
at most ONE corrective action. Approved actions: start, restart_service, resize.

## 1. Identify the server
1.1 Use the instance ID if given, otherwise match the site to a POC instance by Name or App tag.
1.2 If no server or more than one server matches, ask the requester. Never pick one yourself.
1.3 A target outside the POC scope (no vep-poc=true tag) is never acted on: escalate.

## 2. Check overall health
2.1 Run check_server_health. It returns state, stop reason, owner hold, EC2 status checks,
    volumes, 24h average CPU, SSM agent status and the site's predefined services (tag vep-services).
2.2 Owner hold (vep-do-not-start=true): escalate, whatever else is found.
2.3 Any volume not in-use or available: escalate.

## 3. Decide (first match wins)
3.1 Server stopped: action start. Record a risk if it was stopped by a scheduler or a host failure
    (see RB-EC2-START 3.3 and 3.4).
3.2 Server pending, stopping or shutting-down: ask the requester to retry in a few minutes.
3.3 Server running but a status check is impaired: escalate (needs an engineer, not a restart).
3.4 SSM agent not Online: escalate; the platform cannot check or restart services.
3.5 A predefined service is stopped or failed: action restart_service for that one service,
    if it is allowlisted. Not allowlisted: escalate. More than one down: restart the first and list
    the others as a risk (a new triage task follows after this fix).
3.6 All predefined services running and 24h average CPU at or above 80%: the site is slow because
    the server is overloaded. Action resize to the next larger allowlisted type. Already the largest
    allowlisted type: escalate. Record the downtime of the stop/resize/start as a risk.
3.7 Everything healthy: escalate with the health summary. The fault is likely in the application,
    the network or DNS, which this role does not change.

## 4. Plan
4.1 One action, one server, and for restart_service one service.
4.2 Cite this runbook's version and the evidence behind the decision.
4.3 Postchecks (run by the platform): the action's own postchecks, and after start or resize, every
    predefined service running.

## 5. After execution (performed by the platform, not the agent)
5.1 The platform never retries and never rolls back. A failed step or postcheck escalates.
5.2 If the site is still unhealthy after one fix, the engineer raises a new triage task.
