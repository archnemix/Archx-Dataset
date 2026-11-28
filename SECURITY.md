# Security & Data-Containment Policy — Archx-Dataset

**Principle: the dataset must remain undiscoverable.** Git history is forever, so this
repository contains *orchestration and metadata only*. Raw samples, raw logs, and any
dataset content live exclusively in the private Hugging Face storage bucket
(`ARCHNEMIX_BUCKET`). The repository is private, but we treat every committed line as if
it could be public — because a determined scraper can mine any clone.

## Hard rules
1. **Never commit** raw samples, datasets, artifacts, or unscrubbed logs. `.gitignore`
   enforces this mechanically; CI also fails if staging content appears in the diff.
2. **Never print** sample content or secrets to stdout in CI. Workflows print counts,
   hashes, and statuses only. `tools/sync/scrub.py` fails the job if secret- or
   data-like strings are detected in what would be committed.
3. **Secrets by name only** — `HF_TOKEN` (write scope limited to the Archnemix bucket),
   `ARCHNEMIX_BUCKET`, `AGENT_API_KEY`, `RUNNER_API_KEY`, `HF_SPACES_TOKEN` are GitHub
   Actions *secrets/variables*. They are
   never echoed, never written to files, never committed.
4. **Receipts only** — the sole thing a compute run commits back is a
   `receipts/<run_id>.json` containing: run id, category, cell, counts (generated /
   verified / accepted), SHA-256 hashes of uploaded batches, HF destination path, gate
   verdicts, timestamp, verifier version. No content, no prompts, no code from samples.
5. **Tokens are scope-minimal** — fine-grained HF token, write access to the Archnemix
   bucket only, no read access to other namespaces, rotated on suspicion.
6. **No forks, no public mirrors.** Keep the repo private; disable forking if possible;
   branch protection on `main`; PRs required for protected paths.
7. **If something leaks** — assume permanent. Revoke tokens immediately, purge via
   history rewrite + force-push, rotate all credentials, notify the owner, and log the
   incident in `docs/incidents/`. Report it yourself; never hide it.

## For agents working in this repo
- Your only write paths: files matching this repo's manifests/schemas, `receipts/`,
  `control/`, `docs/`. Everything else is off-limits.
- If you are tempted to `cat` a sample file — don't. Counts and hashes are your outputs.
- If a task would require committing dataset content, STOP and mark the cell `blocked`
  in the control file with a reason — do not improvise.
