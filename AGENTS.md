# Dataset generators: start here

**First action: ask the owner for an assignment. Do not generate a sample yet.**
Ask: “What topic and subtopics should I cover? Code, factual text, math, or a mix?
Who is it for, at what difficulty, and what should I exclude? What is my category,
quota and first batch size? Are there required runtimes, platforms or approved
sources?” Summarize the agreed scope. If it overlaps another agent, or no category
manifest and verification profile cover it, resolve that with the owner first.
Never ask for credentials in chat.

## Where work happens

- **One generator, one assigned branch, one non-overlapping slice.** Start from the
  approved main revision; if the host provisioned a branch, use that branch. Git
  is the control plane, not dataset storage. Commit only scrubbed receipts for
  generated batches; no samples, prompts, tests, evidence, or execution output.
- **The HF Space brokers execution; the private HF bucket stores accepted data.**
  Submit code and oracle files through the authenticated [relay API](docs/relay-api-contract.md),
  poll for results, fetch required artifacts and validate their digests before
  consuming the batch. Do not execute candidates on the authoring host. The
  runner YAML may run under a different GitHub account. Do not look for that
  account, dispatch workflows, assume repository secrets, or send work via PRs.
  Use only the owner-provisioned relay URL, agent credential and private bucket
  destination. If workers are unavailable, wait or contact the owner; do not
  substitute an unverified local result.

## Acceptance evidence — private, linked by sample ID

| Kind | What must pass and what to retain |
|---|---|
| Code | Run the oracle, not just the program. Apply the manifest's OS/runtime matrix, reruns and mutation gates. Retain the verifier/profile version, cell and step IDs, order, platform/runtime, verdicts, exit codes, timeouts, relevant returned stdout/stderr, expected vs actual results, and required artifact digests or private artifact bytes. Enable `observe_network`; retain job-install, step-install, execute and service reports as returned. `not_observed` ≠ offline; `unavailable` ≠ zero. Never reconstruct a missing report. |
| Factual text | Break text into checkable claims. Open the actual sources; check the passage in context. Apply [claim_web](profiles/claim_web.yaml): allowlist, license, ≥2 independent authoritative sources per claim, entailment ≥0.75, ≥95% coverage, resolving citations, evergreen scope. Remove or reject unsupported claims; never invent a citation or a verifier score. Retain claim ID, canonical URL/DOI, publisher/author, date/version, retrieval date, section/page, license-permitted supporting span, measured entailment, and the source rating below. Label `claim_verified`, not `execution_verified`. |
| Math, reasoning, public-domain texts | Use the [worker guide](docs/dataset-worker-guide.md) and the category profile: independently re-derive mathematical results, execute formal reasoning checks where possible, and verify edition, rights and completeness for public-domain works. Store the corresponding evidence; a web citation is not a substitute for a required executable proof. |

**Rate each textual source for the specific claim**, separately from entailment:
**A** = accountable primary authority for that claim (e.g. the issuing body's
versioned standard); **B** = independently edited expert source with named
provenance and traceable evidence; **reject** = unclear origin, scraped/AI filler,
search snippet, unsupported assertion, or a source outside the allowlist. Store
the grade **and a short reason**, plus which original evidence it relies on. Two
sites copying one press release count once. Neither a famous domain nor an A
grade overrides a contradictory passage, failed license check or missing second
source. If evidence or the required verifier is unavailable, do not accept.

## Publish without exposing content

1. Generate only in an owner-approved private environment. Never put payloads in
   chat transcripts, shell command arguments/history, debug or exception logs,
   traces, workflow inputs, Actions logs/artifacts/caches, Git objects, issues or
   PRs. Use authenticated request bodies, opaque IDs and restricted temporary
   staging. `.gitignore` is not a privacy boundary. If an agent platform records
   prompts, tool bodies or workspace snapshots and cannot disable that retention,
   **stop**; do not generate private records there.
2. Keep accepted samples and their evidence together in private staging until
   upload. Screen outputs and artifacts for secrets, PII and rights violations;
   reject unsafe records. Public diagnostics: counts, hashes and status only.
3. At **50 accepted, verified examples**, upload directly to the assigned private
   HF **bucket** using the agent-side path, not GitHub Actions. Follow the
   [bucket layout](docs/bucket-layout.md). Confirm the private destination and
   bucket-capable CLI first; never fall back to a dataset repo or public target.
   Confirm the uploaded batch against its counts and digests. On upload failure,
   stop generating; do not publish a success receipt or discard the only copy.
4. After confirmation, retain the scrubbed receipt on your own branch, consume
   relay results once evidence is secured, and remove temporary data. The private
   dataset and its evidence are intentional storage; **logs are not a backup**.

These are requirements for all generators, including AI agents. This file does
not itself disable third-party logging or implement a factual verifier. For the
complete gates, see the [worker guide](docs/dataset-worker-guide.md).

Before accepting new code or text examples, use the [versioned example schemas and private validator](schemas/README.md).

## Connection card: verify on the Space, publish directly to the bucket

Run these steps **in the approved private agent environment**, not in GitHub Actions,
chat, or a recorded agent terminal. The owner injects credentials out of band.
Do not echo environment variables, enable shell tracing (`set -x`), `ARCHX_DEBUG`,
`HF_DEBUG`, or HTTP body logging. Do not put credentials or sample data in URLs.
No GitHub token, Space deployment token, or runner key is needed.

| Operation | Address / configuration | Credential |
|---|---|---|
| Submit & retrieve verification | `RELAY_URL=https://api-relay-api-relay.hf.space/dataset_verification` | `AGENT_API_KEY` as HTTP Bearer |
| Publish accepted data | `ARCHNEMIX_BUCKET=Archnemix/Archx-Dataset` (HF **Storage Bucket**, not a Hub dataset repo) | `HF_TOKEN`, scoped to the private bucket, only in the publisher environment |

**Check access before generation.** With the owner's environment already loaded,
`python -m tools.agent.relay_client status` performs authenticated `GET /desktop/status`
without submitting work. For bucket metadata only, use `hf buckets info "$ARCHNEMIX_BUCKET"`
in the private publisher environment. Confirm it is the assigned **private** bucket;
this proves metadata access, not write permission. A successful health check on the
Space says nothing about bucket access. A private bucket can appear not found to
an unauthorized client. Stop for an owner access check on denial; never create a
replacement or switch to a public repo.

**Call the Space from the generator** using the SDK in this checkout. This is a
sequence for your private program, not commands for pasting samples into a shell:

```python
from tools.agent.relay_client import RelayClient
relay = RelayClient()  # reads RELAY_URL and AGENT_API_KEY
batch = relay.submit_batch(jobs)  # POST /desktop/batch; jobs is an in-memory list
bid = batch['batch_id']
result = relay.wait_batch(bid, consume=False)  # GET /desktop/batch/{id}
# Check every expected cell / oracle, retain its evidence privately. Fetch each
# required artifact via relay.download_artifact(artifact_id) and verify its SHA-256.
# Only after evidence is secured:
relay.get_batch(bid, consume=True)
```

Never print `jobs`, `batch`, `result` or downloaded bytes. In particular, the CLI
`poll` command prints results: **do not use it for private batches**. For textual
samples, run the appropriate claim/rights profile, not a pretend code execution.

**Publish verified records directly.** Install the bucket-capable `huggingface_hub`
SDK and `hf` CLI in the publisher environment. Stage the 50 accepted records and
private evidence in a dedicated ignored batch directory, validate the JSONL with
`python schemas/validate.py <private-jsonl-path>`, and prepare a local control
file **outside the batch directory** (otherwise it is uploaded too). Its fields
are `run_id` (unique opaque ID), `category` (assigned manifest ID), `batch_dir`
(`staging/<category>/<run_id>`), `hf_path` (owner-assigned `archnemix/...` prefix),
and `verifier_version`. Use generic filenames, never prompt text in paths.

```
python tools/sync/hf_sync.py --control staging/upload-control.json --dry-run
python tools/sync/hf_sync.py --control staging/upload-control.json
```

Dry-run is local only; **it does not test access**. Real upload checks bucket
privacy and uses `hf buckets sync` directly to
`hf://buckets/<ARCHNEMIX_BUCKET>/<hf_path minus archnemix/>/<run_id>/`. Confirm
remote bytes against local digests in private storage; only the scrubbed non-dry-run
receipt belongs on GitHub. Do not push the batch, control file, or raw proof to Git.
