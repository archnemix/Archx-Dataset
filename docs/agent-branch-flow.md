# Agent Branch Flow — one agent, one branch, one category

## Naming
`agent/<agent-name>/<category-path>` e.g. `agent/claude-3/code-bug-solving`.
All agent branches start from `main` and are **never merged by the agent**.

## Lifecycle
```
main ──► agent/<name>/<category>      (agent creates branch)
            │
            ├─ commits: manifests, tools, staging helpers — NEVER samples/logs
            ├─ push → agent-gate workflow (fast: guard_no_data + schema + scrub + compile)
            │
            ├─ verification: agents DON'T run heavy jobs in CI.
            │   They call the relay (AGENT_API_KEY) exactly as any worker does;
            │   results come back out-of-band; samples land in staging/ (ephemeral)
            │
            ├─ sync: agent writes control/upload_request.json on ITS branch? No —
            │   syncs are triggered from main only (upload_verified is main-gated).
            │
            └─ PR to main ──► required checks: agent-gate green + human/owner review
                    │                (or integrator-agent approval, your call)
                    ▼
                  main ──► curated slices promoted by the Archnemix upload workflow
```

## Why per-branch actions stay safe
- Branch workflows (`agent-gate`) have `contents: read`, no secrets beyond GITHUB_TOKEN,
  no HF keys — worst case a poisoned manifest fails validation.
- `upload_verified` runs only on changes to `control/upload_request.json` (any
  branch, path-filtered) and `space_deploy` only on pushes to `main` that touch
  `space/**` (keyless via Trusted Publishers; the Space must trust
  `refs/heads/main`) — so stray branches can never overwrite the Space, and the
  upload lane can never carry dataset content itself. The legacy
  `deploy_space.yml` is `workflow_dispatch`-only.
- The 5-runner budget is untouched: branch pushes use 1 short job each
  (`cancel-in-progress: true` per branch).

## Branch hygiene for the integrator (you or your integrator agent)
1. Require green `agent-gate` + linear history (rebase/squash merge).
2. Squash-merge keeps category provenance legible: one commit per landed category slice.
3. Delete merged agent branches; stale unmerged > 14 days → park or close.
4. `main` protection: PR required, gate required, no force-push, no direct agent push.
5. Releases: tags `vYYYY.MM.N` on `main`; the upload workflow moves approved staging
   batches into `Archnemix/Archx-Dataset` on tag or on manual dispatch — not on every merge.

## What agents may and may not do on their branch
MAY: edit their own category manifest (via PR), add tests for tools, write docs,
     update quotas via proposal, create `staging/` locally (never committed).
MAY NOT: touch `.github/workflows/*` (except via owner PR review), `space/`, `SECURITY.md`,
     bucket paths, receipts they didn't generate, or merge anything themselves.
