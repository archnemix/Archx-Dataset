# Archx-Dataset — State-of-the-Art Architecture (Category-Sharded, Machine-Verified)
## How the dataset is configured so thousands of samples can be built in parallel, each at the right depth

Status: Draft v1 · 2026-11-26, wiring status updated 2026-12-02 · Branch `arena/b91f5e74-archx-dataset`
Companion docs: `verified-python-dataset-standard.md` (quality bar), `machine-verified-general-corpus.md` (machine-only verification).

---

## 1. The core idea: categories are plugins, not pipelines

Do **not** write one monolithic pipeline. Instead:

- **One generic engine** executes gates (parse, lint, execute, verify, decontaminate, ledger).
- **One YAML manifest per category** declares what that category needs: languages, oracle
  type, verification depth, sources, quotas, splits, temporality, constraints.
- The engine reads manifests; adding a category = adding a file. No code changes.

This is how you let one team member/agent work `code.bug_solving` while another works
`reasoning.deductive_conclusion` without collisions: **each category is an isolated lane
with its own queue, quota cells, and release cadence; global gates (cross-lane dedup,
global decontamination, license audit) run at integration time.**

```
manifest.yaml ──► lane runner ──► gate chain ──► staging/<category>/ ──► integration gates ──► release
                       │
                       └─► work queue (claim-based, content-addressed IDs, idempotent)
```

## 2. Repo layout

```
schema/category.schema.json        # JSON Schema every manifest must pass
profiles/exec_3os.yaml             # verification depth profiles (shared)
profiles/exec_linux.yaml
profiles/symbolic_math.yaml
profiles/claim_web.yaml
profiles/public_domain_span.yaml
categories/code/generation_scratch.yaml
categories/code/bug_solving.yaml
categories/code/defensive_coding.yaml
categories/code/adversarial_security.yaml
categories/code/project_level.yaml
categories/reasoning/hypothesis_abduction.yaml
categories/reasoning/deductive_conclusion.yaml
categories/reasoning/math_verified.yaml
categories/text/public_domain_literature.yaml
categories/text/encyclopedic_verified.yaml
quotas/2026q4.yaml                 # per-cell targets; engine rebalances automatically
docs/                              # this file + standards
```

## 3. Different depths for different things (this is the heart of it)

Uniform verification is impossible and wrong: a Haskell lemma and a Python web scraper
cannot be held to the same gate chain. Depth is chosen by **domain × language tier × profile**.

**Verification profiles (depth ladder):**

| Profile | Depth | Use for |
|---|---|---|
| `exec_3os` | parse → lint → build → tests (origin CI or mutation-tested ≥0.7) → Win/Linux/macOS matrix | T1/T2 code |
| `exec_linux` | same, Linux only, honest skip labels | T3 code |
| `parse_build` | parse + compile, no tests (labeled T1/T2-quality, never "verified") | T4 niche languages |
| `symbolic_math` | two independent solver families must agree (SymPy + SMT) | math, deductive logic |
| `claim_web` | ≥2 independent resolving sources per claim, ≥95% claim coverage | text knowledge |
| `public_domain_span` | license/jurisdiction + structure integrity (no execution) | literature |
| `span_license` | rights verification only | any licensed text slice |

**Language tiers** (difficulty/depth varies, cost is explicit):

| Tier | Languages | Expectable depth |
|---|---|---|
| T1 | Python, JS/TS, Java, Go, Rust, C/C++ | Full: 3-OS matrix + mutation |
| T2 | C#, Ruby, PHP, Swift, Kotlin, SQL | Linux exec + mutation; 3-OS where toolchain allows |
| T3 | Haskell, Elixir, Lua, R, Julia, Shell | Linux exec; labeled |

**Toolchain wiring status (2026-12-02)** — this table is the *target*, not the current
fleet. Wired today (all three OSes unless noted; built by `.github/workflows/runner_*.yml`
and proven by `.github/workflows/toolchain_matrix.yml`): Python 3.10–3.14, Node 22,
Java 21, .NET 6/8, Rust stable, Go 1.23, Kotlin 2.1.10, Ruby 3.3, PHP 8.3,
Swift 6 (Linux via official tarball, macOS via Xcode — **not wired on Windows**),
C/C++ `gcc-14` (Linux + macOS only; Windows has no C/C++ toolchain wired).
NOT wired — do not schedule cells until the runners build them: Haskell (ghc-9),
Elixir 1.17, Lua 5.4, R 4.4, Julia 1.10, SQL (sqlite-3). Cells against unwired
toolchains would sit `queued` forever and are never fake-passed; manifests note this
(e.g. `categories/code/generation_scratch.yaml`).
| T4 | Forth, COBOL, assembly, niche | Parse/build only; labeled `unverified-exec` |

**Task family → oracle map** (how each kind of "category result" is concluded):

| Category flavor | Oracle |
|---|---|
| Conclude a result / derive answer (math, deduction) | Symbolic double-solver agreement |
| Make a hypothesis (abduction, science) | Constraint-satisfaction + discriminating-evidence test + constructed ground truth |
| Code generation | Generated tests, mutation-tested |
| Bug solving | Origin repo CI: FAIL_TO_PASS / PASS_TO_PASS re-derived from merged PR |
| Defensive/adversarial | Adversarial input corpus + regression tests; CVE/CWE-linked for security pairs |
| Project-level | Full CI suite of the repo snapshot |
| Encyclopedia/how-to text | ≥2 resolving web sources per claim (NLI entailment ≥ 0.75) |
| Public-domain fiction | License + structure verification (no execution) |

## 4. The temporality problem (and the full fix set)

Stale data silently poisons datasets. Archx treats time as a first-class axis:

1. **Snapshot pinning** — every sample records retrieval date, source commit, toolchain
   versions, and library versions. `snapshot_pinned: true` categories rebuild
   reproducibly from pins.
2. **Per-sample validity window** — `valid_from` / `expires_at` / `volatility`
   (evergreen | slow | volatile). Volatile slices (facts, versions, prices, officeholders)
   are excluded or stamped; evergreen knowledge preferred.
3. **Scheduled re-verification** — a cron lane re-runs gates on a cadence
   (e.g. 60–90 days for code/knowledge, 365 for evergreen). Failing samples are
   demoted/removed and logged — never silently kept.
4. **Time-aware splits** — train uses pre-cutoff data; eval uses post-cutoff tasks
   (the LiveCodeBench trick) so freshness itself is a contamination defense.
5. **Rolling channels** — `stable` (audited semver releases) + `rolling` (continuous,
   same gates, higher churn). Consumers pin one or the other.
6. **Drift ledger** — every re-verification run appends results; release notes name
   demoted samples and reasons.
7. **Freshness as metadata, not apology** — the dataset card always states
   "snapshot as of <date>" and per-slice `reverify_every_days`.

## 5. Parallel construction: how many lanes can run at once

- **Claim-based work queue**: unit = (category × difficulty cell × source shard).
  Workers claim atomically; content-addressed IDs make re-runs idempotent.
- **Lane isolation**: staging area per category; cross-lane interference impossible.
- **Global gates at integration only**: cross-lane MinHash dedup, global
  decontamination vs eval corpora, license audit, quota rebalance, canary insertion,
  release card. Integration is cheap because lanes did the heavy lifting.
- **Auto-rebalancing quotas** (`quotas/2026q4.yaml`): engine measures production vs
  target per cell; gaps auto-prioritized; over-quota slices frozen.
- **Fault tolerance**: any cell re-derivable from manifest + seeds; partial failures
  never block other lanes.

## 6. Uniform output contract (every category, same shape)

Every sample, whatever the domain:

```
id (content-addressed) · schema_version · domain · category · task_family
source {kind, url/repo, commit, license, retrieved_at}
inputs {…category-specific…} · output {…} · environment {…}
verification {profile, tier, gates{}, ledger, verified_at, expires_at}
decontamination {against, max_overlap, result}
quality {dedup_cluster, template_id, source_share}
split {train|eval|dev} · canary (eval/dev only)
```

One validator (`schema/category.schema.json` for manifests; `sample.schema` for records)
gates everything. One ledger format for all gates → published, auditable, re-runnable.

## 7. Novels / public-domain fiction — yes it works, with structure

The user's instinct is correct: almost all classic fiction data is legally usable, but
raw dumps are unusable as training gold until structured. The pipeline
(`text.public_domain_literature` + `profiles/public_domain_span.yaml`):

1. **Rights gate** — per-work license/jurisdiction (US public domain ≠ worldwide);
   allowed: Project Gutenberg US PD, CC0, CC-BY. Reject otherwise.
2. **Acquisition** — Gutenberg + equivalents; record edition + retrieval date.
3. **Cleaning** — strip boilerplate/license/headers; normalize UTF-8; rejoin
   hard-wrapped paragraphs; drop tables of contents/indices (or tag them as such).
4. **Segmentation** — book → part → chapter → scene → paragraph; emit offsets so any
   span is addressable; store structure as metadata + parallel plain text.
5. **Metadata enrichment** — title, author, year, language, genre tags, era; dedupe
   editions (translations and versions cluster, one canonical per cluster).
6. **Derived tasks** — continuation, chapter summarization, character/theme analysis,
   style transfer; each derived item cites its canonical span; quotes kept minimal.
7. **Safety & PII** — none expected in PD text, but scan anyway (misattributed files exist).
8. **Dedup vs training corpora** — fiction appears in many corpora; dedup marks it.

Output is dual-use: raw cleaned spans (completion-style) AND chat-formatted derived
tasks. Both carry the same `public_domain_us` provenance block.

## 8. Quality tiers per category (not one bar for all)

Each category declares its minimum shippable tier; global rule: **never ship below the
profile's floor as "verified"**; below-floor samples ship only in explicitly labeled
tiers (`unverified-exec`, `k1-like`, etc.). Code lanes floor at exec-verified T2/T3;
reasoning floor at symbolic double-solver agreement; text knowledge floor at ≥95%
cited claims; literature floor at rights+structure verified.

## 9. What this buys vs. current datasets

- vs **The Stack v2 / CodeParrot**: ours proves execution + license at file level + dedup + drift; theirs measure presence, not correctness.
- vs **KodCode**: ours demands mutation-tested oracles (not just LLM-told-you-so) and real cross-file/project tasks (bug_solving, project_level).
- vs **SWE-bench Verified**: ours generalizes the oracle discipline to training data at scale, all three OSes, all lanes.
- vs raw web text dumps: ours is claim-cited, deduped, evergreen-scoped, re-verified.

## 10. Build order

1. Schema + validator + manifests (done in this repo — see `schema/`, `categories/`)
2. Engine skeleton: manifest loader → gate chain runner → ledger writer
3. `exec_linux` profile first (cheapest), then `exec_3os`, then `symbolic_math`
4. Lane 0: seed each category with 25–50 hand-built verified samples → calibrate gates
5. Lane runners + queue; integration gates; first `stable` release with full card
6. Nightly rolling re-verification; drift ledger; quarterly quota rebalance
