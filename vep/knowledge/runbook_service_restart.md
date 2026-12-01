# Runbook: Restart a stopped service on a sandbox server

Runbook ID: RB-SVC-RESTART
Version: 1.0
Owner: Cloud SME (sandbox)

## 1. Identify the target
1.1 Same as RB-EC2-START section 1: use the instance ID if given, otherwise search POC instances by Name, App tag or Owner.
1.2 If no instance or more than one instance matches, ask the requester. Never pick one yourself.
1.3 A target outside the POC scope (no vep-poc=true tag, other account or region) is never acted on: escalate.

## 2. Identify the service
2.1 If the requester did not name the service, ask for its exact name.
2.2 Only allowlisted services may be restarted. A service that is not on the allowlist: escalate; do not suggest a workaround.

## 3. Check the server
3.1 The instance must be running. If it is stopped, escalate and say the server itself is down (that is the restore workflow, a separate task).
3.2 Tag vep-do-not-start=true means the owner has placed a hold: escalate.
3.3 The SSM agent must be Online. If the instance is not managed by SSM or the agent is not Online, escalate: the platform cannot reach the server.
3.4 Check the EC2 status checks. An impaired instance needs an engineer, not a service restart: escalate.

## 4. Check the service
4.1 Read the service status with get_service_status.
4.2 running: no action needed.
4.3 not-found: escalate; the name may be wrong or the software is not installed.
4.4 stopped or failed: a restart is appropriate. A failed service (crashed) is a risk: it may crash again; record it.

## 5. Plan
5.1 Operation: RestartService on exactly one instance ID for exactly one service name.
5.2 Prechecks: instance running; SSM agent Online; service still stopped or failed; service still allowlisted; no hold tag.
5.3 Postchecks: service running, and still running one poll later; instance status checks ok.
5.4 Risk to record: a restart briefly interrupts anything that depends on the service.
5.5 Cite this runbook's version and the evidence for each conclusion.

## 6. After execution (performed by the platform, not the agent)
6.1 The restart command runs once. It is never retried.
6.2 If the command fails, or the service does not stay running, the task escalates with the evidence.
6.3 No automated rollback and no further restarts without a new task and a new approval.
