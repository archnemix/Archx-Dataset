# control/ — trigger files, never data

Workflows trigger on modifications to files in this directory (the `paths:` filter).
An agent requests an upload by writing `control/upload_request.json` (see
`upload_request.example.json`) and pushing it. The workflow then syncs the batch from
the runner's ephemeral `staging/` to the private HF bucket and commits back only a
scrubbed receipt under `receipts/`.

Rules:
- `control/*` must never contain sample content, only identifiers/metadata.
- `upload_request.json` is validated fail-closed by `tools/sync/hf_sync.py`.
- After a successful run, reset `upload_request.json` or bump `run_id` for the next batch.
