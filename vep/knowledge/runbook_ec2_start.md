# Runbook: Restore a stopped sandbox server (EC2 start)

Runbook ID: RB-EC2-START
Version: 1.0
Owner: Cloud SME (sandbox)

## 1. Identify the target
1.1 If an instance ID is given, use it. Otherwise search POC instances by Name, App tag or Owner.
1.2 If no instance matches, ask the requester which server they mean.
1.3 If more than one instance matches, list the candidates (ID, Name, state) and ask which one. Never pick one yourself.
1.4 A target outside the POC scope (no vep-poc=true tag, other account or region) is never acted on: escalate.

## 2. Check current state
2.1 running: no start is needed. Report the state and, if useful, recent CPU to show it is serving.
2.2 pending: a start is already in progress. No action.
2.3 stopping or shutting-down: do not plan a start now. Ask the requester to retry once the instance is stopped.
2.4 terminated: cannot be started. Escalate.
2.5 stopped: continue to section 3.

## 3. Find why it stopped
3.1 Read StateTransitionReason and StateReason.
3.2 User initiated: normal. Continue.
3.3 Scheduled stop (vep-schedule tag or scheduler reason): a start is allowed but the scheduler may stop it again. Record this as a risk and name the schedule.
3.4 Server.* reasons (host or hardware failure): check volumes and status history carefully; record as a risk; postchecks must include both status checks.

## 4. Check prerequisites
4.1 Tag vep-do-not-start=true: the owner has placed a hold. Do not plan a start. Escalate with the stated reason.
4.2 Every attached EBS volume must be in-use or available. A volume in error state: escalate.
4.3 Note the instance type in the plan.

## 5. Plan
5.1 Operation: StartInstances on exactly one instance ID.
5.2 Prechecks: instance still stopped; still tagged vep-poc=true; no do-not-start tag.
5.3 Postchecks: state running; system status ok; instance status ok, within 5 minutes.
5.4 Cite this runbook's version and the evidence for each conclusion.

## 6. After execution (performed by the platform, not the agent)
6.1 If a postcheck fails, do not declare success. Escalate to the requester with evidence.
6.2 Never retry a start whose outcome is unknown. Escalate.
6.3 No automated rollback: the engineer decides any follow-up action.
