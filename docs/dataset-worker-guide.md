# Dataset Worker Guide — how every Archx worker builds the dataset

**Audience:** any AI worker assigned a slice of Archx-Dataset. The owner tells you
**which** dataset/category you own and your **quota slice**; **this file tells you HOW**.
If your task contradicts anything here, stop and ask the owner.

Companion docs (binding): `docs/verified-python-dataset-standard.md` (what "verified"
means), `docs/sota-dataset-architecture.md` (registry, depth profiles, quotas, lanes),
`docs/relay-api-contract.md` (relay contract), `docs/relay-execution-architecture.md`
(execution system, OS↔ID reservation), `docs/bucket-layout.md` (bucket taxonomy),
`docs/multi-agent-playbook.md` (loop), `docs/agent-branch-flow.md` (branches),
`docs/deploy.md` (§6a upload lane, §6b pilot).

---

## 0. Absolute ground rules (never negotiable)

1. **No execution, no "verified".** A sample is only `verified` if its gate ran and passed.
2. **Dataset content never enters Git.** Not in code, not in logs, not in artifacts, not
   in comments, not in commit messages. `staging/` is git-ignored; `guard_no_data` fails
   any PR that tries; `scrub.py` fails any file that smells like content/secrets.
3. **CI logs must never reveal sample content or executed code.** Print counts, hashes,
   exit codes only. Receipts contain hashes + counts only.
4. **Every 50 accepted verified examples → push to the private HF bucket immediately.**
   Never accumulate more than 50 unverified or more than 50 unpublished.
5. **Work on YOUR branch** of this repo (`agent/<your-name>/<category-path>`, cut from
   `main`). Never push data, never merge your own PR, never force-push anything shared.
6. **Runner-ID ↔ OS is permanent.** linux 1–20 · macOS 21–40 · Windows 41–50. You do not
   mint or recycle runner IDs; the runner workflows do.
7. **Quotas are law.** Your slice is in `quotas/2026q4.yaml`. Over- and under-delivery
   both go back to the owner; report numbers with receipts.
8. **License + provenance per record.** `sources.kind` from the category manifest;
   reject anything outside `license_allowlist`.
9. **Decontamination is 0.0 overlap** against the manifest's `decontamination.against`
   list (e.g. HumanEval, MBPP, EvalPlus, BigCodeBench, LiveCodeBench for code).
10. **Splits discipline.** train/eval/dev per the manifest (`splits:`). Eval never leaks
    into train.

---

## 1. Which dataset needs which verification (binding)

| Data kind | Verification | Gate / profile |
|---|---|---|
| **Code** (any language in the wired matrix, e.g. code.generation_scratch, code.bug_solving) | **Execution verification.** The sample (prompt→canonical code) plus its oracle tests run in a fresh, per-cell environment on the relay: exit 0 ⇒ verified. T1 targets = `exec_3os` (linux+windows+macos, 3-run reruns, mutation-tested oracle ≥0.7); T2/T3 targets may use `exec_linux` (linux only, 2 reruns, ≥0.6) with failures *labeled*, never hidden. Matrix: 5–20 % mutation testing of the oracle per batch. | `profiles/exec_3os.yaml`, `profiles/exec_linux.yaml` |
| **Math** (symbolic/competition/applied) | **Code-based execution.** Re-derive, don't string-match: SymPy/SMT (`solve` + independent re-evaluation; agreement between ≥2 method families; `numeric_tolerance=1e-9`). For large claims sourced from **research papers**: verify the *specific* claimed result with executable code; record the paper (DOI) as provenance; the record holds a paraphrase or a short public-domain-safe quote — never a reproduced text wholesale. | `profiles/symbolic_math.yaml` |
| **Reasoning / logic** (deductive, abductive, hypothesis) | Wherever formulable: executable check (SAT/SMT/small model; generated checker; `symbolic_math`). Non-formulable: **claim_web** triangulation — the claim is checked against ≥2 independent sources; the record stores citations + short supporting spans. Label such samples `claim_verified`, **never** `execution_verified`. | `profiles/symbolic_math.yaml`, `profiles/claim_web.yaml` |
| **Textual / factual** (encyclopedic verified, public-domain literature, PII-free wiki-style) | **NOT executable.** Verification = **fact/claim + source verification**: every claim is extracted, retrieved against an allowlisted domain, must pass entailment ≥0.75 from ≥2 independent sources, claims must resolve (citation opens, span contains the claim), ≥95 % claim coverage, evergreens only. Public-domain texts use rights + integrity gates instead: license jurisdiction check (`public_domain_us`/`cc0`/`cc_by`), Gutenberg boilerplate strip, encoding normalization, chapter segmentation, metadata extract, ≥0.98 completeness. | `profiles/claim_web.yaml`, `profiles/public_domain_span.yaml` |
| **Toolchain: Assembly** | `.asm` (NASM syntax) → infers `nasm`: native on **linux x86-64** (`nasm -f elf64` → `ld` → run) and **windows win64** (`nasm -f win64` → `gcc -nostdlib -lkernel32` → `x.exe`). macOS: nasm only emits x86-64/macho64 — use `.s` (GAS syntax, infers `gcc-14`) with `clang`/`gcc@14` for **native arm64** on Apple Silicon (or `nasm -f macho64` + `ld -macosx_version_min` for Rosetta x86-64). `entry_point` is argv-split — NEVER `a && b` in one step; use one step per command (assemble → link → run). Assembly quotas are not assumed — ask the owner first. | `profiles/exec_linux.yaml` or `exec_3os.yaml` + explicit `runtime: nasm` |

**Rejected is rejected.** Anything failing its gate is discarded (and counted), never
"mostly accepted". See below for what you commit instead of the samples.

---

## 1a. Multi-file examples and cross-example shared environments

- **Single-file vs multi-file: invisible to the runner.** `files{}` maps
  `relpath -> text` (subdirectories included); the cell's fresh temp dir gets all of
  them. No flag needed. Unsafe paths (absolute, `..`) are rejected.
- **One example creating files another reads**, or any 2+ examples that must run in
  ONE environment: give them the SAME **`env_group`** string plus a **`group_order`**
  integer (ascending; stable submission order breaks ties). The relay bundles them
  into ONE cell on ONE runner — merged files (conflicting relpath ⇒ rejected, never
  silently overwritten), concatenated steps in `group_order` order, ordered-union
  dependencies, always run to completion (no early exit), per-step `example` attribution
  in the result. Per example: all its steps must pass ⇒ that example is verified.
- Members must share platform + runtime and may NOT carry `matrix:`.
- v1 scope: an env-group is ONE cell — it counts once against that runner's 15 slots.

## 2. The 50-example publication cadence (exact)

For every 50 **accepted verified** examples you produce:

1. Stage them **only** under `staging/<category>/<batch_id>/` (e.g.
   `staging/code.generation_scratch/batch_20261203_0001/corpus.jsonl` + `ledger.json`).
   `ledger.json` = counts, cell ids, platform, exit codes, corpus sha256 — **no content**.
2. Publish with one of two modes (below). The receipt header records `dry_run: false`.
3. Commit **only** `receipts/<run_id>.json` on your branch (scrubbed; counts+hashes).
4. Reset `staging/`, resume. Over 50 staged but unpublished = you're violating the cap.

### Mode A — worker-side self-verify + direct push (works today, everywhere)

1. Generate candidates + oracle locally (or your branch CI). Verify by executing them
   locally first (cheap filter; exact per-cell semantics like the relay's).
2. For the 3-OS/exec depth the manifest demands, submit one batch through the relay
   (`AGENT_API_KEY` provisioned to you out-of-band; `tools/agent/relay_client.py`).
   Every cell exit 0 ⇒ the 50 samples are accepted.
3. Mirror to the private bucket straight from your environment:

   ```bash
   python tools/sync/hf_sync.py --control cfg.json     # HF_TOKEN (Archnemix bucket only) + ARCHNEMIX_BUCKET
   ```

4. Commit `receipts/<run_id>.json` on your branch. Done. **No CI touched the data.**

### Mode B — fully-in-CI lane (pilot-style; owner-enabled)

The owner sets an LLM API key as a repo secret (e.g. `GENERATION_API_KEY`) — the
workflow calls the model, keeps samples **in runner memory only**, verifies via the
relay (3-OS dispatch), mirrors survivors to the bucket via `hf_sync.py`, and commits
**only the content-free receipt**. No content in Git, no content in logs. This is the
"GitHub Action performs it but logs never reveal what code was executed" mode.
Until the owner declares Mode B live for your category, Mode A is the default.

---

## 3. Receipt requirements (what lands in Git)

`receipts/<run_id>.json`, produced by `hf_sync.py`:
`{ run_id, category, batch_sha256_files:[{name, bytes, sha256}], total_bytes,
file_count, hf_destination ("hf:archnemix/<bucket>/..."), dry_run:false,
verifier_version }`.

What a reviewer checks on your PR (never content — they can't see it):
counts vs your assigned quota, bucket path matches the category folder assigned to you,
hashes present, `dry_run:false`, and you haven't touched anything outside
`receipts/` and your own tooling.

---

## 4. Branches, PRs, integration

```
main ──► agent/<you>/<category>     cut fresh from main
           commits: generators, check-harness templates, configs, receipts/
           push  ──► agent-gate (schema/scrub/guard_no_data/py_compile)
           PR    ──► integrator review (counts + receipts only) ──► merge
           branch deleted post-merge
```

- One worker = one category = one branch. No cross-worker branches.
- If you detect benchmark overlap (decontamination) or license doubt → reject + report.
- Never bypass gates with `--no-verify`, `force-push`, or "temporary" content in Git.

## 5. Execution model — three actions, one per OS, 15 jobs each, built-in parallelism

This is the **binding fleet design**. GitHub-hosted runners are the only runners.

- **Three actions exist and no more runner kinds may be added:** `runner-linux`,
  `runner-windows`, `runner-macos`. One action per OS. No matrices, no
  per-language runners. Every language cell (any category) goes to the SAME action.
- **Each action is self-parallel (15-way), not a matrix.** One workflow run = ONE fresh
  VM with 15 consumer threads; each thread executes one cell in its own fresh,
  isolated temp dir (`archxcell_*`, mkdtemp) with env scrubbing and a per-cell
  timeout. "15 VMs" is realized as **15 isolated sandbox subprocesses inside the one
  runner VM** — GitHub does not give nested VMs, and none are needed: isolation comes
  from the per-cell temp dir + env, exactly like a worktree per task.
- **One action runs up to 15 cells concurrently, of ANY category and ANY wired
  language** (Python, Node, Java, Rust, Go, Ruby, PHP, Kotlin, .NET, swift, gcc-14,
  nasm, …) — the dispatch is runtime-tag agnostic. A 16th cell is NOT accepted
  beyond the 15-slot cap; the relay simply doesn't push more to that worker.
- **Claim/return semantics (how the 15 flows work):** the relay
  (`hf:archnemix/textual/...` bucket side — NOT Hugging Face Jobs; HF hosts the
  bucket/data, the **relay** schedules) declares each cell to a reachable worker with
  room. If 15 cells are claimable, one runner generation gets all 15 at once; if only
  10 cells exist, 10 are delivered and results stream back per cell as they finish;
  if fewer slots remain than cells, only the remaining slots are filled — **never
  more than 15 concurrent, never more than what is left**. Batch-shaped results are
  collected at batch level by the submitter via `wait_batch`.
- **Runner lifecycle:** runs for ~6 h per generation — self-drains at
  `RUNNER_LIFETIME_SECONDS=21000` (5 h 50 m, under GitHub's 6 h hard cap; the job's
  `timeout-minutes: 359` is the backstop). Cadence is **every 5 h 30 m** on
  Linux/Windows via paired crons (e.g. `0 */11 * * *` + `30 5,16 * * *` ⇒ 00:00,
  05:30, 11:00, 16:30, 22:00 starts; 24 h isn't divisible by 5.5 h, so the wrap is a
  2 h gap fully hidden by overlapping 6 h generations). macOS stays **dispatch-only**
  (10× minute cost) — same 15 slots when a generation does run. Idle runners exit
  after their idle timeout (linux/windows 600 s, macOS 300 s).
- **HF/relay assignment law (how jobs are divided):** the relay assigns each queued
  cell to the **eligible same-OS worker with the fewest in-flight cells** —
  eligibility = platform match + runtime-tag match + no push-failure history +
  in-flight < that worker's advertised `max_concurrent_jobs`; ties break to the lowest
  worker_id. Overloaded workers get nothing until their in-flight count drops.
  Pull backstop (`/worker/next`) requests exactly the worker's free slots, so
  partial batches (3 free → 3 cells) are the norm, never over-delivery.
- **Fleet budget:** ≤5 concurrent generations total. With 5 h 30 m cadence + 6 h
  lifetime, a full Linux+Windows fleet is ~2 generations per OS at peak + at most one
  macOS dispatch + 1 spare. **Do not raise `MAX_CONCURRENT_JOBS`, add crons, or
  dispatch spares without integrator sign-off.**
- A GitHub workflow job = one fresh VM; parallelism lives INSIDE the one action
  (15 sandboxes), plus across generations (fleet). Matrix stays ≤256 cells but is
  not used here by design.
- **15 × heavy compiler jobs on a hosted VM (≈4 vCPU / 16 GB) will thrash CPU**;
  light/medium verification cells are fine. If Rust/C++ build times degrade, the
  integrator may cap heavy-language lanes separately — not workers.

## 6. Failure handling

- Cell exit ≠ 0, timeout, or infra_failure → sample rejected, counted in your report.
- Relay 404/TTL on a batch → resubmit as a new batch_id (idempotent; old one expired).
- Three failures of the same template family → quarantine the template, ping integrator.
- Missing runner for your platform → do not "fall back" silently; report; the owner
  decides (runners are capacity-bound, macOS especially).

## 7. Security hard rules (repeat — these are the ones that get people fired)

- Never `print(sample)`, never `git add corpus*`, never paste content in issues/PRs.
- Never put content in workflow logs; the CI lanes are built to tee only counts/hashes.
- Receipts and ledgers travel; bodies never do.
- Your branch is disposable; the bucket is forever — treat pushes as irreversible.
- If you broke a rule by accident: stop, report, do NOT try to scrub history yourself.

---

*Owner: pin this file in the task assignment for every worker. Revise via PR to
`main` (integrator approval), never in-place on a worker branch.*
