# Archx-Dataset

A category-sharded, machine-verified, general-purpose dataset (code + reasoning + text),
built to exceed Stack v2 / CodeParrot / KodCode-class quality bars by making every
sample *provably* correct rather than presumed correct.

## Design documents
- [docs/verified-python-dataset-standard.md](docs/verified-python-dataset-standard.md) — what "verified" means; the release quality bar
- [docs/machine-verified-general-corpus.md](docs/machine-verified-general-corpus.md) — machine-only verification at internet scale (AI + web + 3-OS execution)
- [docs/sota-dataset-architecture.md](docs/sota-dataset-architecture.md) — category manifests, depth profiles, temporality, parallel lanes
- [docs/relay-execution-architecture.md](docs/relay-execution-architecture.md) — relay → runner execution system (contract, security, lifecycle)
- [docs/bucket-layout.md](docs/bucket-layout.md) — private HF Storage Bucket folder taxonomy
- [docs/multi-agent-playbook.md](docs/multi-agent-playbook.md) — agent loop: assignment → submit → poll → accept → bucket
- [docs/hf-accounts.md](docs/hf-accounts.md) — two HF accounts, token boundaries, setup checklist
- [docs/agent-branch-flow.md](docs/agent-branch-flow.md) — per-agent branches, gates, merge rules
- [space/README.md](space/README.md) — relay space v4: deploy, push delivery, persistence
- [docs/deploy.md](docs/deploy.md) — from-scratch deploy runbook (secrets reset → verify → pilot)

## Tooling
- `space/` — relay v4 (push delivery, crash-safe) + `space/tests/e2e_test.py`
- `.github/workflows/deploy_space.yml` — push `space/` → Hugging Face Space on change
- `.github/workflows/agent_gate.yml` — per-agent-branch fast gate (no secrets, contents:read)
- `tools/ci/guard_no_data.py` — diff guard: no dataset content / secrets into Git
- `tools/agent/relay_client.py` — relay v4 client (batch submit/poll/artifact download)
- `tools/runner/worker.py` — push runner (Cloudflare quick tunnel, log hygiene, disposable venvs)
- `.github/workflows/keepalive.yml` — hourly cryptographically-random Space health ping
- `space/tests/` — v4 end-to-end test: real runner subprocess, push delivery, crash recovery
- `tools/sync/hf_sync.py` + `.github/workflows/upload_verified.yml` — bucket upload + receipt
- `tools/sync/scrub.py` — fail-closed secret/payload scrubber
- `.github/workflows/runner_{linux,windows,macos}.yml` — 3 OS runner generations
- `config/runner_budget.yaml` — 5-runner fleet budget
- `schema/`, `profiles/`, `categories/`, `quotas/` — category registry & verification depths

## Machine-readable layout
- `schema/category.schema.json` — JSON Schema every category manifest must pass
- `profiles/` — verification depth profiles (`exec_3os`, `exec_linux`, `symbolic_math`, `claim_web`, `public_domain_span`)
- `categories/{code,reasoning,text}/*.yaml` — per-category manifests (languages, oracle, quotas, splits, temporality)
- `quotas/2026q4.yaml` — seeding targets per cell

## Ground rules
1. No execution/verification, no "verified" label — every sample carries a ledger.
2. Category depth is explicit — different domains get different gates, never one-size-fits-all.
3. Temporality is managed — snapshots pinned, `expires_at`, scheduled re-verification.
4. License + provenance per record; eval splits never leak into train.
