# Multi-Agent Playbook — from "agent assigned a category" to "batch in the bucket"

Any AI agent (same access level as the repo) follows this loop. No improvisation.

1. **Load your assignment**: `categories/<domain>/<category>.yaml` — sources, license
   allowlist, verification profile, quota cell, splits, temporality. Your task exists
   only if it matches a quota cell; otherwise stop and report.
2. **Generate candidates** using allowed sources only; store them in the runner's
   ephemeral `staging/` (via your own tooling), never in Git.
3. **Build verification jobs** (see `docs/relay-execution-architecture.md` §5):
   one job per candidate; `timeout ≤ 900s`; `network_required: false` (keep payloads lean — there is no hard cap, but the Space disk and push latency are real).
4. **Submit** with `tools/agent/relay_client.py`: `submit_batch(jobs)` → one
   `batch_id` per batch. You do not need to stay connected.
5. **Poll** `wait_batch(batch_id)` (use `consume=true`) → results with
   per-cell `category` and parsed verdicts from stdout
   (`{"verified": true|false, "mutation_score": …}` or your profile's verdict JSON).
6. **Accept** only `success` + `verified: true`. Failures → quarantine list with
   reasons (never silently dropped, never silently accepted).
7. **Gate**: license re-check, dedup cluster id, decontamination vs the pinned eval
   list, PII/secret scan (`tools/sync/scrub.py` on anything before commit).
8. **Sync**: write `control/upload_request.json` with run_id + cell; the
   `upload_verified` workflow uploads the batch to `hf://buckets/<bucket>/<category path>/<run_id>/`
   and commits ONLY a scrubbed receipt.
9. **Report**: your final message contains counts, hashes, receipt id — never sample content.

Rules that get you stopped (instantly) if violated:
- printing/committing sample content or secrets anywhere
- polling the relay in a tight loop (agents wait with sleeps; runners are pushed jobs via Cloudflare quick tunnel)
- running anything on HF directly (no HF access from agents) or outside the relay
- using more than the 5-runner budget or booking macOS for non-portability work
- skipping mutation/decontamination because "it looks right"
- changing `schema/`, `profiles/`, `.github/` without explicit owner instruction
