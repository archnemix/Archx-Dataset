# The Gold Standard for a Verified Python Dataset (Archx-Dataset Design Doc)

Status: Draft v1 · 2026-11-26 · Branch `arena/b91f5e74-archx-dataset`

This document defines what "top of the line" means for a **verified Python dataset**,
what it must contain, how it must be structured, and the rules every sample must pass
before inclusion. It is written to be executable: every rule should eventually become a
CI gate, not a paragraph nobody reads.

Reference points (what the industry calls "verified" today):

- **SWE-bench Verified** — 500 real GitHub issues, human-screened, unit-test pass/fail
  oracle (FAIL_TO_PASS / PASS_TO_PASS). The current gold standard for "verified" in eval.
- **HumanEval / MBPP** — small, hand-written, execution-checked function-level tasks.
- **BigCodeBench / ClassEval / DS-1000** — library-call, class-level, and data-science tasks
  with hidden test suites and execution oracles.
- **The Stack v2 / Seed-Coder-style pipelines** — large-scale training corpora with
  rule-based filtering, MinHash/LSH dedup, 10-gram decontamination, and sandbox
  execution verification for synthetic SFT data.

A gold-standard dataset copies the *discipline* of these, not just the format.

---

## 1. First decision: what kind of dataset is this?

"Verified Python dataset" covers two different artifacts. The rules below serve both,
but the bar differs:

| Axis | Training corpus (SFT/pretrain) | Evaluation benchmark |
|---|---|---|
| Purpose | Teach models to write Python | Measure Python ability |
| Size | 10k–1M+ | 100–1,000, curated |
| Oracle | Execution + tests + human audit | Hidden, trusted test suite |
| Leakage tolerance | Decontaminated vs eval sets | Must never leak into training |
| Key risk | Silent wrong answers at scale | Weak/gameable tests, contamination |

Everything in this spec applies to both; sections marked **(benchmark)** or
**(training)** are where the bar diverges.

---

## 2. What it must contain (contents)

### 2.1 Every sample needs a *problem*, a *solution*, and an *oracle*

1. **Task / problem statement** — self-contained, unambiguous, no hints that leak the
   solution. For real-world style: issue text + relevant code context. For function
   style: signature + docstring + examples.
2. **Reference solution** — human-authored or human-merged (preferred), or synthetic
   code that passes all gates in §4 plus human audit.
3. **Test oracle** — the single most important asset in the dataset:
   - Human-written unit tests from the merged PR (benchmark), or
   - A test suite generated alongside the sample and **mutation-tested** (§4.5).
   - Tests must include **FAIL_TO_PASS** (fail before fix, pass after) and
     **PASS_TO_PASS** (must not regress) sets for patch-style tasks.
4. **Metadata** — see schema in §3. Non-negotiable.
5. **Environment pin** — Python version, dependency pins (or a Docker/image hash),
   so "it passes" means the same thing next year.

### 2.2 Coverage (what a top-of-the-line syllabus looks like)

- Difficulty ladder: trivial → function-level → multi-function → class design →
  multi-file repo fix. Roughly balanced, with explicit difficulty labels.
- Domain coverage: algorithms/data structures, stdlib fluency, typing, async &
  concurrency, packaging/imports, error handling, testing itself, data/ML,
  web/API, CLI, scripting, performance-relevant patterns.
- Python-specific depth: dunders/protocols, generators, decorators, context
  managers, dataclasses/pydantic, typing (generics, Protocol), GIL/async pitfalls,
  packaging (pyproject), virtualenv sanity.
- A short-answer / explanation track (optional but distinguished): samples where the
  answer is a written explanation + code, verified by execution where applicable.
- Negative examples (training only): known-bad code + why it's wrong. Clearly labeled.

### 2.3 Non-contents (explicitly excluded)

- Samples with tests that fail on the reference solution (they never enter, period).
- Samples whose solution only passes because tests are weak or skipped.
- Samples containing secrets, PII, or credentials.
- Non-redistributable source (license gate, §5.2).
- Decontamination failures (§5.4).
- Near-duplicates (§5.5) above threshold.
- Anything non-deterministic that cannot be pinned (network calls, wall-clock
  dependence) unless sandboxed and seeded.

---

## 3. How it must be structured (format & schema)

JSONL or Parquet, one record per line/row, content-addressed ID, semantic
versioning of the dataset itself. Recommended record schema:

```json
{
  "id": "archx-py-000123",
  "schema_version": "1.0.0",
  "source": {
    "kind": "github_pr | authored | synthetic",
    "repo": "owner/name", "commit": "abc123", "pr": 456,
    "url": "https://...", "license": "MIT", "retrieved_at": "2026-11-26"
  },
  "task": {
    "type": "function | class | repo_fix | refactor | repair | explain",
    "domain": "algorithms | typing | async | ...",
    "difficulty": "easy | medium | hard | expert",
    "statement": "…", "starter_code": "…", "entry_point": "solve"
  },
  "solution": { "code": "…", "explanation": "…", "language_version": "3.12" },
  "tests": {
    "suite": "…", "fail_to_pass": ["test_x"], "pass_to_pass": ["test_y"],
    "timeout_s": 10, "network": false
  },
  "environment": { "python": "3.12.x", "deps_lock": "…", "image_digest": "…" },
  "verification": {
    "status": "verified",
    "gates": { "parse": true, "lint": true, "tests": true, "mutation_score": 0.8,
               "static_types": "pass|skip", "human_review": "approved" },
    "verified_at": "2026-11-26T00:00:00Z", "verifier_version": "1.2.0"
  },
  "decontamination": {
    "method": "10-gram + MinHash/LSH", "max_overlap": 0.0,
    "checked_against": ["humaneval", "mbpp", "swe-bench-verified", "bigcodebench"]
  },
  "quality": {
    "annotator_ids": ["a1", "a2"], "agreement": "kappa:0.87",
    "dedup_cluster": null, "template_id": null, "flavor": "real|synthetic"
  },
  "split": "train | eval | dev",
  "canary": "archx-canary-<random>"
}
```

Rules of the format:

- **Immutable identity**: `id` is content-addressed (hash of inputs); re-verification
  reuses IDs, content changes get new IDs.
- **One schema, everywhere**; published JSON Schema + `pydantic` models in-repo; CI
  validates every record.
- **Splits are fixed and published**; eval items never appear in train, and vice versa,
  enforced by decontamination both directions.
- **Canary GUID** in every record to detect training-set leakage into models.
- **Dataset card** (`README.md`): intended use, construction, size, splits,
  verification methodology, license audit results, known limitations, bibtex,
  changelog. Presence is a release blocker.
- **Datasheets for Datasets**-style documentation for provenance and ethics.

---

## 4. How it is verified (the gate pipeline)

Every sample passes, in order, in a **sandbox** (no network, CPU/memory/time limits,
read-only base image):

1. **Parse** — `ast.parse`; must be valid, must be the pinned Python dialect.
2. **Security scan** — no `eval/exec` on untrusted input, no `os.system` payloads, no
   hardcoded secrets (trufflehog-style scan), no `__import__` smuggling.
3. **Lint/format** — `ruff` (or equivalent) clean at agreed ruleset; consistent style.
4. **Static types** — `mypy --strict` or `pyright` where typed; recorded as pass/skip,
   never silently downgraded.
5. **Execution** — solution + tests run in the pinned env; **100% of tests pass**;
   flaky tests are quarantined and re-run N times; any nondeterminism → rejected.
6. **Test-strength check (mutation testing)** — e.g. `mutmut`/`cosmic-ray`: the test
   suite must kill ≥ 70–80% of mutants, or the sample is rejected as "weak oracle".
   This is what separates a verified dataset from a vibes dataset.
7. **Determinism check** — run twice (or N=3); identical results required.
8. **Human review** — two independent annotators approve correctness, clarity,
   relevance, license cleanliness; disagreements adjudicated; inter-annotator
   agreement measured (target Cohen's κ ≥ 0.8); labeler-skew monitored.
9. **Decontamination + dedup** (§5.4, §5.5).
10. **Sign-off** — sample is marked `verified` only if all gates pass; result
    recorded in `verification` block. Re-gated on every dataset release.

**(Benchmark)** additionally: hidden test suite separate from any visible examples;
task statements validated by humans to exclude unsolvable/ill-posed items; the
FAIL_TO_PASS/PASS_TO_PASS sets re-derived from the merged PR.

**(Training)** additionally: rejection-sampling policy documented; synthetic samples
capped by template-share limits; human audit on a random stratified sample (≥ 5%).

---

## 5. The rules (the constitution of the dataset)

1. **No execution, no entry.** Code that does not run under the pinned
   environment is not a sample; it is a draft.
2. **License or out.** Only MIT/Apache-2.0/BSD/ISC and compatible licenses; provenance
   (repo, commit, PR) recorded; a written audit trail per source; DMCA/takedown
   process defined before release.
3. **Provenance is mandatory.** Every record cites where it came from. "Unknown"
   provenance = rejected.
4. **Decontamination is mandatory.** 10-gram overlap + MinHash/LSH near-dup detection
   against HumanEval, MBPP, BigCodeBench, SWE-bench, LiveCodeBench, and the dataset's
   own eval split; anything over threshold is removed and the removal is logged with
   eval id + score. Re-run on every release.
5. **Dedup.** MinHash/LSH near-duplicate detection within the dataset; one survivor
   per cluster; template families tracked so no single generator style can dominate
   (e.g. ≤ 5% share per template).
6. **Tests are first-class citizens.** The oracle ships with the dataset, is
   mutation-tested, never weakens to make a solution pass, and is never edited to
   game metrics.
7. **Determinism or deletion.** Flaky/nondeterministic tests are quarantined then
   fixed or the sample is dropped.
8. **No leakage of solutions.** Statements, starter code, and comments must not
   contain the answer; automated leak checks (solution substring in prompt) gate CI.
9. **Honesty of labels.** Difficulty, domain, and verification status must reflect
   reality; verified means all §4 gates passed — no manual overrides without
   re-audit.
10. **No PII/secrets.** Automated scanning; human audit on positives; never store
    identifiable data.
11. **Pinned environments.** Every release ships the lockfile/image digest; CI
    re-verifies the entire dataset from scratch.
12. **Versioning & changelog.** SemVer for the dataset; breaking changes bump major;
    a `CHANGELOG.md` records every add/remove/re-gate with reasons.
13. **Balanced distribution.** Track domain × difficulty × source distributions;
    publish them in the card; cap over-represented slices rather than flood.
14. **Human-in-the-loop for final say.** Automation gates, humans adjudicate.
    Automation may reject; only a human reviewer (or documented audit) may accept
    over a soft failure.
15. **Right to removal.** Defined process to remove a record (legal, quality,
    contamination) with a logged reason; downstream users notified via changelog.
16. **Metrics are published, not vibes.** Each release reports: gate pass rate,
    mutation-score distribution, contamination scan results, annotator agreement,
    size per split, and known limitations.
17. **Safe code only.** No malware, exploits, or weaponized samples unless the
    dataset is explicitly security-focused and labeled; executable code is always
    sandboxed.
18. **Split discipline.** Train/eval/dev splits frozen per release; any movement
    between splits is a major-version change.
19. **Canary strings** in eval items to detect leakage in model training corpora.
20. **Reproducible build.** The pipeline that builds the dataset is code, is tested,
    and can rebuild any release from source pins.

---

## 6. Definition of Done (release checklist)

- [ ] 100% of records carry `source`, license, and provenance
- [ ] 100% execution pass on pinned env; determinism verified
- [ ] Mutation score ≥ threshold on reported samples; distribution published
- [ ] Zero decontamination hits against listed eval corpora (or logged removals)
- [ ] Near-dup rate below threshold; template-share cap respected
- [ ] Human audit complete; agreement κ ≥ 0.8; adjudication log archived
- [ ] JSON Schema validates all records; splits frozen
- [ ] Dataset card + datasheet + changelog updated
- [ ] CI green on rebuild from scratch
- [ ] Canary GUIDs present; removal process documented

## 7. What makes it "top of the line" vs. just good

Good datasets execute code. Gold-standard datasets:

- prove their tests are strong (mutation testing),
- prove their data is clean (decontamination + dedup + license audit),
- prove their labels are honest (human agreement, adjudication),
- prove their build is reproducible (pipeline as code, semver, changelogs), and
- prove their value honestly (published metrics, limitations, canaries).

If any of those five "proves" is missing, it is a good dataset — not a verified one.

## 8. Build order (practical roadmap)

1. Schema + JSON Schema + CI validator (§3)
2. Sandbox execution harness with pinned env (§4.1–4.5)
3. License/provenance/PII gates (§5.2, §5.3, §5.10)
4. Test-strength (mutation) gate (§4.6)
5. Dedup + decontamination pipeline (§5.4, §5.5)
6. Human annotation + adjudication tooling (§4.8)
7. Dataset card, changelog, release CI (§3, §6)
8. Seed with 50–200 hand-verified samples; audit; then scale

## Appendix A. Anti-patterns that disqualify a dataset

- "Verified" by LLM judge only, no execution
- Tests written to match the solution (or vice versa) with no mutation check
- Copy-pasted HumanEval/MBPP/SWE-bench items inside the "training" split
- License-unknown scraped code presented as original
- Single-annotator review on security/legal-sensitive gates
- A README that overclaims; no limitations section
