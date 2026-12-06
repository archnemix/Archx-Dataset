# Archx-Dataset

A category-sharded, machine-verified, general-purpose dataset (code + reasoning + text),
built to exceed Stack v2 / CodeParrot / KodCode-class quality bars by making every
sample *provably* correct rather than presumed correct.

**Generating examples?** Read [AGENTS.md](AGENTS.md) first. Get an owner-assigned topic before generating.

## Design documents
- [docs/verified-python-dataset-standard.md](docs/verified-python-dataset-standard.md) — what "verified" means; the release quality bar
- [docs/machine-verified-general-corpus.md](docs/machine-verified-general-corpus.md) — machine-only verification at internet scale (AI + web + 3-OS execution)
- [docs/sota-dataset-architecture.md](docs/sota-dataset-architecture.md) — category manifests, depth profiles, temporality, parallel lanes
- [docs/relay-execution-architecture.md](docs/relay-execution-architecture.md) — relay → runner execution system (contract, security, lifecycle)
- [docs/bucket-layout.md](docs/bucket-layout.md) — private HF Storage Bucket folder taxonomy
- [docs/multi-agent-playbook.md](docs/multi-agent-playbook.md) — agent loop: assignment → submit → poll → accept → bucket
- [docs/dataset-worker-guide.md](docs/dataset-worker-guide.md) — worker-facing law: verification per data kind, 50-example cadence, branch/receipt rules, fleet budget
- [docs/hf-accounts.md](docs/hf-accounts.md) — two HF accounts, token boundaries, setup checklist
- [docs/agent-branch-flow.md](docs/agent-branch-flow.md) — per-agent branches, gates, merge rules
- [space/README.md](space/README.md) — relay space v4: deploy, push delivery, persistence
- [docs/deploy.md](docs/deploy.md) — from-scratch deploy runbook (secrets reset → verify → pilot → upload-lane pilot)

## Tooling
- `space/` — relay v4 (push delivery, crash-safe, hybrid pull backstop) + `space/tests/`
- `.github/workflows/space_deploy.yml` — push to `main` touching `space/` → Hugging Face Space (keyless, Trusted Publishers)
- `.github/workflows/deploy_space.yml` — legacy manual deploy (workflow_dispatch only; needs `HF_SPACES_TOKEN`)
- `.github/workflows/agent_gate.yml` — per-agent-branch fast gate (no secrets, contents:read)
- `tools/ci/guard_no_data.py` — diff guard: no dataset content / secrets into Git
- `tools/agent/relay_client.py` — relay v4 client (batch submit/poll/artifact download)
- `tools/runner/worker.py` — push runner (Cloudflare quick tunnels, log hygiene, disposable venvs)
- `.github/workflows/keepalive.yml` — hourly cryptographically-random Space health ping
- `space/tests/` — e2e (push delivery, crash recovery) + detailed (13/13) + heartbeat + languages (runtime inference, runner-ID reservation)
- `tools/sync/hf_sync.py` + `.github/workflows/upload_verified.yml` — bucket upload + receipt
- `tools/pilot/` + `.github/workflows/pilot_generate.yml` — commit-as-trigger end-to-end pilot (deterministic corpus → live 3-OS relay round-trip → private bucket → content-free receipt)
- `tools/sync/scrub.py` — fail-closed secret/payload scrubber
- `.github/workflows/runner_{linux,windows,macos}.yml` — 3 OS runner generations (Linux 1-20, macOS 21-40, Windows 41-50 runner IDs)
- `.github/workflows/toolchain_matrix.yml` — native hello-world for every wired toolchain, per OS (not the relay path)
- `config/runner_budget.yaml` — 5-runner fleet budget + runtime tag matrix
- `schema/`, `profiles/`, `categories/`, `quotas/` — category registry & verification depths

## Runner & language wiring (on `main`)
- Runner ID reservation (permanent once submitted): **linux 1–20, macOS 21–40, Windows 41–50**.
  The relay rejects registration of any ID outside these ranges or paired with the wrong OS (422).
- Runtime selection per job: explicit `runtime` tag > inference from file extensions
  (`space/projects/dataset_verification/languages.py`) > configured relay default
  (`DEFAULT_RUNTIME`; unset ⇒ 422, never silently wrong).
- Toolchains wired on all three runners: Python 3.10–3.14 (≥5 recreatable base venvs per runner,
  fresh copy per cell), Node 22, Java 21, .NET 6/8, Rust stable, Go 1.23, Kotlin 2.1.10,
  Ruby 3.3, PHP 8.3. Swift 6 on Linux (official tarball) and macOS (Xcode) — **not wired on
  Windows**. C/C++ (`gcc-14`) on Linux (apt) and macOS (brew gcc@14) — not wired on Windows.
  See `docs/relay-execution-architecture.md` §5 and `.github/workflows/toolchain_matrix.yml`.
- Not wired yet (do not schedule): Haskell, Elixir, Lua, R, Julia, SQL/sqlite-3.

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
