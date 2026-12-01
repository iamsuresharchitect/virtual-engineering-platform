# Build assumptions for open decisions

The design leaves these decisions open. The POC picks a default for each so it runs end to end; each is a configuration change, not a rewrite.

| Open decision | Owner | Default in this build | Where to change |
|---|---|---|---|
| Formal selection of the pilot workflow | Project owner | **Decided 2026-12-01: website down or slow triage** (`website-triage`), with fixes start / restart service / resize. The three building blocks stay enabled on their own | `enabled_workflows` / `VEP_ENABLED_WORKFLOWS` |
| Resize allowlist | Cloud SME / security | t3.micro, t3.small, t3.medium, t3.large | `allowed_instance_types` and the executor IAM policy (keep both in sync) |
| Service restart allowlist | Cloud SME / app owners | W3SVC, Spooler, LanmanServer, nginx, queue-consumer, report-worker (examples) | `allowed_services` **and** `allowedValues` in `infra/ssm/VEP-RestartService.json` (keep both in sync) |
| Agent read role may run one SSM document | Security | Yes: `VEP-GetServiceStatus` only, read-only, sandbox-owned; every other document is denied | `infra/iam/agent-read-role-policy.json` |
| Predefined services per site | App owners | Instance tag `vep-services` (comma list); only these can be restarted by triage | Tag on each sandbox instance |
| "Slow" threshold for a resize | Cloud SME | 24h average CPU ≥ 80%, next allowlisted type up | `vep/knowledge/runbook_website_triage.md` 3.6 |
| Sandbox account, region, test instances | Cloud SME | Placeholder account `111122223333`, `us-east-1`, instances tagged `vep-poc=true` | `config/settings.json` or `VEP_*` env vars |
| Postchecks include application health? | Cloud SME / app owner | No: EC2 state + system + instance status checks | `vep/gateway.py` `_postchecks` |
| Approved AI model and model-data policy | Security / architecture | `claude-opus-5-5` via the Anthropic API, server-side refusal fallback on | `VEP_MODEL`, `VEP_MODEL_FALLBACKS=0` |
| Approver roles, segregation, validity window | Change / security owner | Separate `approver` role, requester ≠ approver, 60-minute validity | `config/users.json`, `approval_validity_minutes` |
| Executor role and allowlists | AWS engineer / security | `infra/iam/executor-write-role-*.json`: StartInstances on tagged instances only, assumable only by the gateway host | `infra/` |
| Runbook and role-profile approval | Domain SME | Drafts in `vep/knowledge/`, hashes in `approved_manifest.json` | Re-hash and commit after SME sign-off |
| Scenario set (30+) and baseline timings | Operations owner / Cloud SME | 10 built-in scenarios (`vep demo`) + tests | Extend `SCENARIOS` in `vep/cli.py` |

Updating approved knowledge: edit the markdown, have the SME review the diff, then regenerate the manifest:

```bash
python -c "import hashlib,json,pathlib; p=pathlib.Path('vep/knowledge'); print(json.dumps({f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(p.glob('*.md'))}, indent=2))"
```
