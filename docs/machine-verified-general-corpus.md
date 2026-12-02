# The Machine-Verified General Corpus (Archx-Dataset)
## Spec: a general, multi-language CODE + TEXT training dataset, zero human review per sample, verified only by machines

Status: Draft v1 · 2026-11-26 · Companion to `verified-python-dataset-standard.md`

> Toolchain reality (2026-12-02): the runners wire Python 3.10–3.14, Node 22, Java 21,
> .NET 6/8, Rust, Go, Swift, Kotlin, Ruby, PHP on all three OSes (C/C++ on Linux+macOS) —
> see `sota-dataset-architecture.md` §toolchain-wiring for the authoritative list and the
> not-yet-wired set. The language list below is the full design space, not a claim that
> every named toolchain is built today.

The scenario: a general-purpose dataset (not tied to one category) containing code and
many programming languages plus general textual knowledge. The verifier is an AI with
(a) web search, (b) strict rules, (c) a real execution machine running on three
platforms (Windows, Linux, macOS), and (d) for the text track, the internet to verify
facts. No per-sample human review. What would make this the gold standard?

---

## 1. Why the current "high quality" datasets are not it

| Dimension | The Stack v2 | CodeParrot | KodCode | The Archx target |
|---|---|---|---|---|
| Dedup | MinHash, decent | weak | synthetic, low dup | MinHash/LSH + cross-language semantic dedup, published stats |
| License hygiene | repo-level, partial | weak | generator licenses | per-FILE SPDX detection, allowlist, provenance manifest with hashes |
| Correctness oracle | none — code may not run | none | LLM-generated tests, single platform | executed tests, 3-platform matrix, mutation-tested oracles |
| Test strength | untested | untested | tests LLM-written, easy to fool | mutation testing, property tests, CI-corroboration from origin repo |
| Text knowledge | n/a | n/a | n/a | claim-level web verification with citations |
| Provenance | yes, weak schema | weak | synthetic | full: source, commit, license, retrieval date, verification ledger |
| Freshness | snapshot, stale fast | stale | static | valid-by dates, re-verification on release, drift detection |
| Platform portability | linux-ish assumptions | none checked | linux | explicit win/linux/macOS pass matrix recorded per sample |

Common failure modes of "high-quality" corpora: broken code shipped as ground truth,
trivial or circular tests, template-synthetic dominance, license contamination, SEO-spam
text, stale facts, and zero measurement of *verifier error rate*.

**Gold standard = every sample is proven to (a) run, (b) pass strong tests on three OSes,
(c) be license-clean and deduplicated, and (d) for text, have its claims traceable to
retrievable sources — with the verifier itself calibrated and audited.**

---

## 2. Two tracks, one ledger

### Track A — Code (multi-language)

Pipeline stages, each a hard gate, all recorded in a per-sample **verification ledger**:

**A0. Ingest & provenance** — source repo, commit, path, retrieved-at, per-file license
(classifier + SPDX), allowlist-only (MIT/Apache/BSD/ISC/CC0/public domain equivalents).
Per-file, not per-repo: repos mix licenses.

**A1. Parse** — tree-sitter parse for every supported language (Python, JS/TS, Go, Rust,
C/C++, Java, C#, Ruby, PHP, Swift, Kotlin, Shell…). Unparseable → rejected. Records
exact grammar version.

**A2. Static gates** — language-appropriate linter + formatter check (ruff, eslint,
clippy, go vet, checkstyle…), and type checks where the ecosystem has them
(mypy/pyright, tsc --noEmit, cargo check). Type errors recorded; typed ecosystems must
pass.

**A3. Build/compile** — for compiled languages: full build in pinned container.
Failure → rejected.

**A4. Test oracle (the hard part)**
- Prefer **golden tests**: tests from the origin repo at/after the sample's commit,
  ideally ones the repo's own CI ran green. A merged commit with green CI is the
  strongest zero-cost machine signal in existence — exploit it.
- Where no tests exist: AI generates tests + properties under strict rules
  (below), and those tests are **mutation-tested**: suite must kill ≥ 70–80% of
  injected mutants, else the sample is rejected as "weak oracle." This kills the
  KodCode failure mode (circular LLM tests).
- **Property-based tests** (hypothesis-style) where semantically applicable.
- Self-consistency: solution must ALSO pass tests held out from the generator.

**A5. 3-platform execution matrix** — every test-verified sample runs in sandboxed
Windows / Linux / macOS images (or wine/remote runners). Record
`platforms: {linux: pass, windows: pass|skip, macos: pass|skip}`. Samples passing only
linux are labeled, not discarded (most OSS is Linux-first) — but the *flag ships in the
metadata*, and cross-platform-verified samples get a higher tier badge. No network,
CPU/mem/time caps, read-only base images, dependency lockfiles.

**A6. Security & safety** — secret scan (keys, tokens), malware/exploit heuristics,
known-vulnerable dependency check (OSV database), dangerous API lint
(`eval`, `os.system`, `pickle.loads` on untrusted data…). Fail → rejected or quarantined
with label (never silently mixed into train).

**A7. Dedup & diversity** — MinHash/LSH near-dup removal; exact-dup; cross-language
semantic dedup (same algorithm in 10 languages is *allowed* but tagged as a cluster with
a share cap); template-share caps for synthetic items; per-source and per-repo
contribution caps (no single project dominates).

**A8. Freshness & drift** — record library versions; flag APIs deprecated after
retrieval date; periodic re-verification job re-runs the matrix and demotes samples
that rot. A dataset that cannot go stale-proof is not gold.

**A9. Decontamination** — 10-gram + embedding near-dup vs every major eval corpus
(HumanEval, MBPP, BigCodeBench, SWE-bench, LiveCodeBench, EvalPlus, MultiPL-E,
DS-1000) AND vs its own eval split. Hits logged with eval-id + score; rejected.

**A10. Negative examples (training-only tier)** — broken/vulnerable code + minimal fix,
always explicitly labeled `negative`, never mixed into positive samples.

**Tier badges (published per sample):**
- T1 — parses + lints, not executed
- T2 — tests pass on ≥ 1 platform
- T3 — tests pass on all available platforms + mutation ≥ 0.7 + golden/CI-corroborated oracle
- T4 — T3 + origin CI green/merged + clean security scan + decontaminated + low-dup cluster

**Only T3/T4 ship as "verified".** T1/T2 may ship only in clearly-labeled tiers.

### Track B — Text / general knowledge

**B0. Source allowlist** — official docs, standards bodies, RFCs, universities,
primary research, reputable press; explicit denylist for SEO spam, content farms,
scraped/AI-slop domains. Rank by domain authority; record the ranking model.

**B1. License & rights** — per-document license detection; allowlist
(CC-BY/CC0/public domain/permissive); quotes within fair-use limits; provenance
(url, retrieval date, license) mandatory.

**B2. Claim-level verification** — split text into atomic claims; for each claim:
1. Retrieve ≥ 2 independent authoritative sources (web search API).
2. NLI/entailment scoring of claim vs source (verifier model pinned + versioned).
3. ≥ threshold + sources agree → claim marked supported (URLs stored).
4. Sources conflict → contradiction flag → rejected or human-queued (if any human
   capacity exists) / dropped otherwise.
5. No sources found → claim rejected or rewritten around what is verifiable.
6. Volatile facts (prices, officeholders, versions, schedules) → excluded or stamped
   with valid-by date. Evergreen knowledge preferred.

**B3. Code-in-text** — any code block inside text runs through Track A gates before
the text sample is accepted. A wrong code snippet is a wrong sample.

**B4. Quality & safety** — PII scrub (NER + regex + entropy scans), toxicity/hate/CSAM
classifiers, copyrighted-verbatim detection vs the source snapshot.

**B5. Dedup** — near-dup at document and paragraph level; template caps.

**B6. Freshness & re-verification** — every document carries retrieval date and
valid-by; volatile slices re-crawled on release cycle; claims re-checked against
current sources each release; drifted documents demoted/removed.

**B7. Citation integrity** — stored citations must resolve (HTTP 200 + content
match) at verification time; dead-link half-life tracked per release.

**Text tier badges:**
- K1 — sourced, licensed, deduped, safety-passed (not claim-checked)
- K2 — ≥ 95% of factual claims verified against ≥ 2 sources
- K3 — K2 + single-primary-source claims additionally corroborated + evergreen
  classification + citations resolve

**Only K2/K3 ship as "verified".**

---

## 3. The verification ledger (per-sample metadata additions)

```json
{
  "verification": {
    "tier": "T3 | T4 | K2 | K3",
    "verifier": {"model": "<id>", "version": "<x.y.z>", "prompt_hash": "…"},
    "platforms": {"linux": "pass", "windows": "pass", "macos": "pass"},
    "tests": {"source": "origin_ci | generated", "mutation_score": 0.82,
              "fail_to_pass": ["…"], "pass_to_pass": ["…"], "reruns": 3},
    "claims": [{"claim": "…", "sources": ["url1", "url2"], "entailment": 0.91}],
    "license": {"spdx": "MIT", "file_hash": "…", "source_repo": "…", "commit": "…"},
    "verified_at": "2026-11-26T00:00:00Z", "expires_at": "2027-05-26"
  }
}
```

The ledger is publishable, hash-chained (append-only), and auditable offline: anyone
can re-run any sample's gates from the pinned environment and get the same verdict.

---

## 4. The rules that make it "one of the gold standards"

1. **Proven, not asserted.** Every sample carries its receipts (ledger) — no badge
   without machine-checkable evidence.
2. **Strong oracles only.** Generated tests must survive mutation testing; origin-CI
   tests preferred; weak-oracle samples never ship as verified.
3. **Three platforms or an honest skip flag.** Platform results are data, not
   assumptions; nothing is silently Linux-flavored.
4. **Per-file license allowlist + provenance hashes.** No license, no entry — at file
   granularity, with a takedown mechanism.
5. **Zero eval-corpus contamination** — checked and logged on every release.
6. **Verifier calibration.** Even with no per-sample human review, the *pipeline* is
   calibrated against a small, hand-labeled gold set (a few thousand samples) to measure
   verifier false-accept/false-reject rates, published per release. Gold standard
   methodology requires knowing your machine's error rate — you cannot get that from
   machines grading machines alone.
7. **Drift is a first-class enemy.** Re-verification jobs, expiry dates, demotion
   policy. A snapshot is not a gold standard.
8. **Diversity caps.** Per-repo, per-template, per-domain shares capped and published.
9. **Negative knowledge is labeled.** Broken code and false claims appear only as
   explicitly labeled negatives.
10. **Reproducible release.** Build pipeline as code; rebuild any release; SemVer +
    changelog; dataset card with limitations (including verifier blind spots:
    unverifiable-but-plausible claims, closed-source drift, mutation-score gaming).
11. **Canary GUIDs** in eval items; split discipline; eval never in train.
12. **Nothing unverifiable ships as "verified."** Opinions without sources, novel code
    with no possible test, and contradictory claims are labeled tiers — never mixed
    into the gold tier.

---

## 5. Hard numbers (release-blocking thresholds)

- 100% of "verified" code samples: parse + build/compile + tests green on pinned envs.
- Mutation score ≥ 0.7 (generated oracles); origin-CI oracles ≥ 1 FAIL_TO_PASS test.
- 3-platform matrix executed for 100% of verified code; per-platform pass rates
  published (skips declared).
- Near-dup rate < 1% post-filter; per-repo share ≤ 5%; template share ≤ 5%.
- 0 known-eval-corpus hits (or logged removals with scores).
- ≥ 95% claim-verification coverage on "verified" text; ≥ 2 independent sources/claim;
  100% cited URLs resolve at release time.
- Verifier measured against human gold set: report false-accept rate (target < 5%)
  and false-reject rate per release — published, not hidden.
- 100% records carry ledger; 100% licenses allowlisted; canaries present.

## 6. Honest limitations (publish these)

- Machine verification ≠ human judgment; the gold-set calibration (rule 6) bounds but
  does not eliminate verifier error.
- Generated tests can be gamed by solutions that hardcode to tests; mutation testing +
  held-out tests mitigate, never perfect.
- Web sources can be wrong, biased, or enshittified; source ranking is modeled, not
  truth. Evergreen-only slices reduce this but shrink coverage.
- Cross-platform execution covers supported OS/toolchain combos only — macOS/ARM vs
  x86 differences remain.
- Scale vs perfection: re-verification cadence trades cost against drift.

## 7. Why this would be "one of the gold standards"

The Stack v2 proved scale + licensing discipline. KodCode proved execution-verified
synthetic data works. Neither proves *correctness* end-to-end nor text truthfulness.
The dataset that adds (a) mutation-tested strong oracles, (b) 3-OS execution receipts,
(c) claim-level cited text verification, (d) calibrated machine verifiers with
published error rates, (e) drift management and revocation, and (f) fully auditable
ledgers — is the dataset the field would point to. That is the target Archx-Dataset
should build: not bigger than The Stack, but **proven** in ways none of them are.
