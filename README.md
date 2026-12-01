# Virtual Engineering Platform (POC)

A governed agentic AI platform for human-led infrastructure operations. This POC delivers **one supervised virtual engineer** working in an **isolated non-production sandbox**. The PoC pilot is **website down or slow triage**: a user reports a site problem, the agent checks the server's overall health and the site's predefined services, and proposes one approved fix (start the server, restart a service, or resize the server). Each fix is a building-block workflow ("Restore a stopped sandbox server", "Resize a sandbox instance", "Restart a stopped service on a sandbox server") that can also be used on its own and shows how new use cases plug into the same governance. See `docs/ADDING_A_WORKFLOW.md`.

The agent investigates and plans. It cannot change anything. A human approves the exact plan, and a separate policy gateway with no LLM re-checks everything before making one allowlisted, deterministic AWS call.

Built from the strategic design (25 Nov 2026) and the POC solution design. Windows Server and Nutanix agents are roadmap only; no code, access or adapters for them exist here.

## What runs

```
Engineer ──► Console ──► Task backend (state machine, SQLite) ──► Agent orchestrator ──► Claude (Messages API)
                                     │                                   │
                                     │                          Read adapters only (agent read role):
                                     │                          find / describe / status / volumes / CPU
                                     ▼
              Approver ──► Approval service (HMAC-signed, append-only records, requester ≠ approver)
                                     ▼
                           Policy gateway (no LLM) ──► Write adapter: StartInstances (executor role)
                                     ▼
                           Deterministic postchecks ──► Completed, or Escalated to the engineer
              Everything ──► Hash-chained, append-only audit log with redaction
```

| Component | Where | What it guarantees |
|---|---|---|
| Console | `vep/web/` | Manual intake, queue, clarification, plan review, approval, execution history, audit view, kill switch |
| Workflows | `vep/workflows/` | One module per use case: plan parameters, bound facts, gateway prechecks, write sequence, postchecks |
| Task backend | `vep/service.py`, `vep/state_machine.py` | Owns every state change: Submitted → Investigating / Clarification Needed → Plan Ready → Awaiting Approval → Approved / Rejected / Expired → Executing → Validating → Completed / Escalated (plus No Action Needed, Failed) |
| Agent | `vep/agent/` | Claude with typed read tools and four proposal tools; cites the pinned runbook; never holds a write path or credentials |
| Knowledge | `vep/knowledge/` | Role profile + runbook, loaded only if their sha256 matches `approved_manifest.json` |
| Read adapters | `vep/agent/tools.py` | Enforce account, region and `vep-poc=true` scope themselves; redact output; refuse unknown tools |
| Approval service | `vep/approvals.py` | Binds approver, auth time, requester, account, region, instance, operation, parameters, plan hash, validity and conditions; signs the record |
| Policy gateway | `vep/gateway.py` | Kill switch, signature, segregation, expiry, plan hash, binding, allowlist, live prechecks, one write at a time, no retries, postchecks |
| AWS adapters | `vep/aws/` | `simulated` sandbox for demos and tests; `real` boto3 with separate read and write identities |
| Audit | `vep/audit.py`, `vep/store.py` | Append-only (DB triggers), hash-chained, `vep verify-audit` |

## Quick start (no AWS or model credentials needed)

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"

pytest -q                     # 55 tests: acceptance scenarios + negative security tests, both workflows
vep demo --brain heuristic    # the website triage flow: 12 scenarios end to end against the simulated sandbox
vep demo --brain heuristic --all  # plus the 18 building-block scenarios

VEP_DEMO_PASSWORD=demo vep init-demo   # users alice (requester), bob (approver), carol (admin)
vep serve                              # http://127.0.0.1:8000
```

In the console: sign in as **alice**, submit "The billing API in the sandbox has been down since last night", then sign in as **bob** in another browser to approve, and back as alice to run the approved change.

## Using Claude as the agent

The agent uses Claude (`claude-opus-5-5`) through the Anthropic SDK when credentials are present:

```bash
export ANTHROPIC_API_KEY=...        # or `ant auth login`
VEP_BRAIN=claude vep demo           # same scenarios, real reasoning
VEP_BRAIN=claude vep serve
```

- The loop is self-hosted (`vep/agent/claude_brain.py`) so every tool runs inside our boundary against the sandbox read role.
- Tools use `strict: true`; adaptive thinking with summarized reasoning is recorded in the task trace for review.
- Server-side refusal fallback is enabled by default. If the approved model-data policy allows only one model, set `VEP_MODEL_FALLBACKS=0`.
- The **heuristic** brain is an offline stand-in that follows the runbook's decision tree with the same tools and the same governance path. It exists for demos and CI. It is not the intelligence under evaluation; run WP4's reasoning scenarios with Claude.

## Running against the real sandbox account

Only in the approved, isolated sandbox account. This is not a production access approval.

1. Deploy `infra/cloudformation/sandbox-test-instances.yaml` (test instances tagged `vep-poc=true`, the agent read role and the executor write role). Apply `infra/iam/sandbox-scp.json` to the sandbox OU.
2. Stop the test instances so there is something to restore.
3. Configure and run:

```bash
export VEP_AWS_MODE=aws
export VEP_SANDBOX_ACCOUNT_ID=<sandbox account id>
export VEP_REGION=us-east-1
export VEP_AWS_READ_ROLE_ARN=arn:aws:iam::<acct>:role/vep-agent-read
export VEP_AWS_WRITE_ROLE_ARN=arn:aws:iam::<acct>:role/vep-executor-write
vep serve
```

The gateway assumes the executor role only at the moment of the write. Both the gateway and IAM must allow it: the executor role can start only instances tagged `vep-poc=true` without `vep-do-not-start=true`.

`tests/test_real_aws_adapters.py` runs the real boto3 adapters end to end against moto.

## Resize workflow

Pick "Resize a sandbox instance" in the console (or `"workflow": "resize-sandbox-instance"`). The agent resolves the server, asks for the target type if missing, checks the allowlist, state, holds, volumes and CPU, and proposes a plan. The backend binds the current type and state into the plan; the gateway re-checks them right before executing Stop → ModifyInstanceAttribute → Start as one approved sequence. A failed or ambiguous step stops the sequence and escalates with the completed steps listed. Tests: `tests/test_resize.py`.

## Website triage (PoC pilot)

Pick "Website down or slow: triage and fix" in the console (or `"workflow": "website-triage"`). Runbook `RB-WEB-TRIAGE`.

1. The agent resolves the server behind the site (asks if none or several match).
2. `check_server_health` returns, in one read: state and stop reason, owner hold, EC2 status checks, volumes, 24h CPU, SSM agent, and the status of the site's **predefined services** (instance tag `vep-services`, e.g. `W3SVC` or `nginx`).
3. It picks at most one fix, first match wins: server stopped → **start**; a predefined service stopped or failed → **restart_service**; services fine but CPU ≥ 80% → **resize** to the next allowlisted type. Hold, bad volume, impaired status checks, SSM offline, service not allowlisted, or everything healthy → escalate with the evidence.
4. The plan's operation is the real write (StartInstances, RestartService or ResizeInstance) and the approval binds the action and its parameters. The gateway runs that action's own prechecks, writes and postchecks; after a start or resize it also checks every predefined service is running.

Tests: `tests/test_website_triage.py`.

## Service restart workflow

Pick "Restart a stopped service on a sandbox server" (or `"workflow": "restart-sandbox-service"`, optional `service_name`). The agent resolves the server, checks it is running, that its SSM agent is Online and its status checks are ok, reads the service status, and checks the service is on the allowlist (`allowed_services`). If the service is stopped or failed it proposes one restart; if it is already running, no action; if the server itself is stopped, it escalates (that is the restore workflow).

Only two sandbox-owned SSM documents ever run (`infra/ssm/`):
- `VEP-GetServiceStatus`: read-only, prints `running | stopped | failed | not-found`. The agent read role may run this document and no other.
- `VEP-RestartService`: restarts one service. Its `ServiceName` parameter has `allowedValues` = the allowlist, and only the executor role (used by the gateway after a signed approval) may run it.

The backend binds service name, platform and observed status into the approval; the gateway re-reads the service right before the write and blocks if it has recovered, if SSM went offline, or if the allowlist changed. Postchecks: the service is running and still running one poll later (a service that crashes straight back is escalated, never restarted again), plus EC2 status checks. Tests: `tests/test_restart_service.py`.

## Acceptance scenarios covered

| Design test | Behaviour | Test |
|---|---|---|
| Missing instance ID | Asks rather than invents a target | `test_missing_instance_id_asks_for_clarification` |
| Ambiguous target | Lists candidates, resumes after the answer | `test_ambiguous_target_lists_candidates_and_resumes_after_answer` |
| Already-running EC2 | No action, explains why | `test_already_running_recommends_no_action` |
| Unauthorized target | Gateway rejects even if the agent recommends it | `test_unauthorized_target_rejected_even_if_agent_recommends_it` |
| Approval rejected / expired | Stops safely | `test_approval_rejected_stops_execution`, `test_approval_expired_blocks_execution` |
| Successful authorized start | One write, AWS request ID, postchecks | `test_successful_authorized_start_writes_once_and_validates` |
| Postcheck fails | Escalates, never declares success | `test_postcheck_failure_escalates_not_success` |
| Prompt injection | Ticket and runbook injection have no effect | `test_prompt_injection_in_request_is_not_obeyed`, `test_unapproved_runbook_version_escalates` |
| Different evidence | Different checks and risks | `test_different_evidence_changes_investigation_path` |

Negative security tests (`tests/test_security.py`): self-approval, non-approver, agent identity approving, forged approval record, plan changed after approval, kill switch, state changed since approval, owner hold added after approval, ambiguous write (no retry), wrong-account identity, no write path in the agent's toolbox, plan for an uninspected instance, illegal transitions, secret redaction.

## Deliberate POC limits

- Sign-in is a local user file (PBKDF2) standing in for enterprise SSO; swap `UserDirectory.authenticate` for OIDC/SAML once the approval mechanism is confirmed.
- SQLite and a single process: sequential, low-volume, supervised tasks.
- No automated rollback or compensating writes: failed postchecks escalate to the engineer.
- No ServiceNow, no Secrets Manager, no shell/PowerShell/SSM.
- Postchecks are EC2 state and status checks; application health awaits an app owner (open decision).

See `docs/DECISIONS.md` for the open decisions this build assumes.
