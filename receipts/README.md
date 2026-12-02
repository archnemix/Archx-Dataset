# receipts/ — audit trail, never data

Each file `receipts/<run_id>.json` records: run_id, category, cell, per-file SHA-256 +
size, total bytes, HF destination path, dry_run flag, verifier version. No sample
content, prompts, code, or conversation ever appears here. Receipts are the only thing
the pipeline commits back to the repository.
