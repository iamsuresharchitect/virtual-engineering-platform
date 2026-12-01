# Adding a workflow

Every workflow reuses the same platform: console intake, the agent loop, scoped read tools, signed approvals, the policy gateway, postchecks and the audit log. A new workflow only adds what is specific to it.

## Checklist

1. **Module** in `vep/workflows/` subclassing `Workflow`:
   - `id`, `title`, `operation` (the name an approval binds), `write_calls` (AWS calls the executor role needs)
   - Optional `operation_for(parameters)` when one workflow chooses between actions (see `website_triage.py`, which composes the other workflows and names the real write per plan)
   - `runbook_file` and a one-paragraph `agent_brief`
   - `plan_param_schema`: extra fields the agent supplies in `submit_plan`
   - `bind_parameters()`: validate the agent's parameters and bind live facts the gateway will re-check
   - `approval_conditions()`, `prechecks()`: what must still be true right before the write
   - `execute()`: the deterministic write sequence; record every step; raise on failure; never retry
   - `postchecks()`: deterministic verification
2. **Register** it in `vep/workflows/__init__.py` and list it in `enabled_workflows`.
3. **Runbook** in `vep/knowledge/`, reviewed by the domain SME, then regenerate `approved_manifest.json`.
4. **IAM**: add only the new write calls to the executor role, with tag and parameter conditions.
5. **Heuristic path** in `vep/agent/heuristic_brain.py` (offline demos and CI only).
6. **Tests**: happy path, clarification, no-action, escalation, and negative tests (parameters changed after approval, live state changed, allowlist shrunk, ambiguous write, partial sequence).
7. **Demo scenarios** in `vep/cli.py`.

## Built

| Workflow | Operation | Writes | Notes |
|---|---|---|---|
| Restore a stopped sandbox server | StartInstances | 1 | Pilot workflow |
| Resize a sandbox instance | ResizeInstance | Stop → Modify type → Start (running) or Modify only (stopped) | Allowlisted types; stops on the first failed step; no rollback |

## Proposed next (not built)

| Workflow | Read side | Write side | Prerequisites |
|---|---|---|---|
| Restart a stopped service | Service status via an SSM inventory/describe call; app health endpoint | One pre-approved SSM document `VEP-RestartService` whose only parameter is a service name from a fixed allowlist. No free-form commands. | SSM agent on sandbox instances; security review of the document; allowlist of service names per app |
| Windows patch compliance via Tanium, restart if required | Tanium API: missing patches, pending-reboot flag | `ec2:RebootInstances` on tagged Windows instances, inside an approved window | Tanium API account (read-only), Windows sandbox instances, separate task/access/risk review (Windows is a roadmap domain in the strategic design) |
