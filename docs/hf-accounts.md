# Two Hugging Face Accounts — token boundaries (critical)

| Account | Bucket/Space | Token | Stored where | Used by |
|---|---|---|---|---|
| **Archnemix** (dataset account) | `Archnemix/Archx-Dataset` (private bucket — the actual dataset) | `HF_TOKEN` (fine-grained, write to that bucket only) | GitHub secret for `upload_verified` only | `upload_verified.yml` |
| **api-relay** (relay account) | Space `api-relay/api_relay` | `HF_SPACES_TOKEN` (fine-grained, write to that space repo only) | GitHub secret for the legacy manual `deploy_space.yml` only — live deploys via `space_deploy.yml` are keyless OIDC and need no token | space deploys (manual fallback) |
| — | — | `RUNNER_API_KEY` | Space **and** GitHub secrets (same value) | runners ↔ relay; also the relay→runner bearer for job pushes |
| — | — | `AGENT_API_KEY` | Space **and** GitHub secrets (same value) | agents ↔ relay |

Hard rules:

1. **No workflow that executes job code ever receives `HF_TOKEN`.** Runners get
   only `RUNNER_API_KEY`; job payloads therefore cannot reach the dataset bucket.
2. **`upload_verified` never executes job code** — it only syncs `staging/` →
   `Archnemix/Archx-Dataset` and commits a scrubbed receipt.
3. Tokens are fine-grained and single-purpose; rotate any that is over-scoped.
4. Cross-account trust does not exist; the relay and the dataset are connected only
   by humans promoting curated slices.
5. The relay persists to Space disk only (`/data` via Persistent Storage). There is
   no relay persistence bucket — `api-relay/job-persist` is from the deleted v2 and
   can be removed.

Setup checklist:
- [ ] Space secrets: `RUNNER_API_KEY`, `AGENT_API_KEY` (nothing else;
      `PERSIST_DIR`/`RETENTION_SECONDS` live in the Dockerfile)
- [ ] Space: Persistent Storage attached at `/data`
- [ ] GitHub secrets: `HF_TOKEN` (Archnemix bucket), `HF_SPACES_TOKEN` (relay Space repo),
      `RUNNER_API_KEY`, `AGENT_API_KEY`
- [ ] GitHub secrets **or** variables: `RELAY_URL=https://<space-host>.hf.space/dataset_verification`,
      `ARCHNEMIX_BUCKET=Archnemix/Archx-Dataset` (this repo sets them as **secrets** —
      every workflow reads `vars.X || secrets.X`)
- [ ] Space **Trusted Publishers**: one GitHub Actions entry — repo
      `archnemix/Archx-Dataset`, ref `refs/heads/main` (previously pinned to the
      retired round-trip branch; without this the keyless deploy 403s)
- [ ] Full walkthrough with verification curls: `docs/deploy.md`
