# Runbook: Resize a sandbox instance (EC2 instance type change)

Runbook ID: RB-EC2-RESIZE
Version: 1.0
Owner: Cloud SME (sandbox)

## 1. Identify the target
1.1 Same as RB-EC2-START section 1: use the instance ID if given, otherwise search POC instances by Name, App tag or Owner.
1.2 If no instance or more than one instance matches, ask the requester. Never pick one yourself.
1.3 A target outside the POC scope (no vep-poc=true tag, other account or region) is never acted on: escalate.

## 2. Confirm the target instance type
2.1 If the requester did not name a target type, ask for it and list the allowlisted types.
2.2 The target type must be on the sandbox allowlist. If it is not, escalate; do not suggest a workaround.
2.3 If the instance is already that type, no action is needed.

## 3. Check current state and prerequisites
3.1 The instance must be running or stopped. If it is pending, stopping or shutting-down, ask the requester to retry later.
3.2 Tag vep-do-not-start=true means the owner has placed a hold: escalate.
3.3 Every attached EBS volume must be in-use or available. A volume in error state: escalate.

## 4. Judge the change
4.1 A running instance will be stopped, resized and started: this causes downtime. Record it as a risk. A stopped instance is resized and left stopped.
4.2 Look at CPU utilisation for the last 24 hours. Downsizing a busy instance (average above 60%) or upsizing an idle one (average below 10%) is allowed but must be recorded as a risk for the approver.

## 5. Plan
5.1 Operation: ResizeInstance on exactly one instance ID with one target instance type.
5.2 Prechecks: instance type unchanged; state unchanged; still tagged vep-poc=true; no hold tag.
5.3 Postchecks: instance type equals the target; state is the same as before (running or stopped); if running, both status checks ok within 5 minutes.
5.4 Cite this runbook's version and the evidence for each conclusion.

## 6. After execution (performed by the platform, not the agent)
6.1 The platform stops on the first failed or ambiguous step. It never retries.
6.2 If the instance was stopped and the resize then failed, it is left stopped. The engineer decides what to do next.
6.3 No automated rollback.
