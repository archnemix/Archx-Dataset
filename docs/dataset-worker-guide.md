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
| **Toolchain: Assembly** | Not inference-mapped; linux+macOS have `nasm` wired as an explicit runtime tag (`runtime: nasm`) for `.asm` cells (hand-written `entry_point`, e.g. `nasm -f elf64 x.asm && ld x.o -o x && ./x`). Windows: **not wired**. `gcc-14` assembles `.s` files likewise. If you need assembly, ask the owner first — quotas may not cover it yet. | explicit tag only |

**Rejected is rejected.** Anything failing its gate is discarded (and counted), never
"mostly accepted". See below for what you commit instead of the samples.

---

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

## 5. Scheduler, runners, budget (fleet-wide, not per-worker)

- The relay assigns each cell to the **eligible same-OS worker with the fewest
  in-flight cells** (runtime-tag match, `max_concurrent_jobs` cap, tie-break by lowest
  worker_id). Pull (`/worker/next`) and push modes both honor this.
- Runner capacities per generation: linux 4 slots · Windows 3 · macOS 2.
- **Hard fleet cap: 5 concurrent runner generations** (cron linux+windows on main,
  macOS dispatch-only, spare). Do not dispatch extra runners without integrator sign-off.
- A GitHub workflow job = one fresh VM; parallelism across jobs (not within a job);
  matrix fans out ≤256 cells per job; queue length is not capped, only concurrency is
  (account plan — check *Settings → Actions* if you see `queued` forever).
- One job per runner generation per OS; **30 parallel cells ≠ 30 jobs** — it's ~3–4
  linux generations worth of slots (or raise `MAX_CONCURRENT_JOBS`, know your CPU/RAM).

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
