#!/usr/bin/env python3
"""Upload verified Archx-Dataset batches from GitHub Actions to the private
Hugging Face storage bucket — without ever letting content touch Git.

What this script does:
  1. Reads a control file (control/upload_request.json) written by an agent.
  2. Validates every path (must stay inside staging/, no traversal).
  3. Hashes files (SHA-256, streamed) and enforces size/file-type limits.
  4. Uploads to the private HF bucket/dataset repo via huggingface_hub,
     using HF_TOKEN from the environment (GitHub Actions secret).
  5. Writes a content-free receipt to receipts/<run_id>.json.

What it never does:
  - print or log any sample content;
  - write sample content anywhere inside the Git working tree;
  - run outside staging/.

Usage:
  python tools/sync/hf_sync.py --control control/upload_request.json [--dry-run]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGING = (REPO_ROOT / "staging").resolve()
RECEIPTS = REPO_ROOT / "receipts"

ALLOWED_SUFFIXES = {".jsonl", ".parquet", ".json", ".gz", ".txt", ".md"}
MAX_BATCH_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB hard cap per batch
MAX_FILES = 2000
SAFE_HF_PATH = re.compile(r"^archnemix/[A-Za-z0-9._/-]+$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{5,80}$")


def die(msg):
    print(f"hf_sync: ERROR {msg}", file=sys.stderr)
    sys.exit(2)


def load_control(path):
    if not path.exists():
        die(f"control file not found: {path}")
    try:
        cfg = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        die(f"control file is not valid JSON: {e}")
    for key in ("run_id", "category", "batch_dir", "hf_path"):
        if key not in cfg:
            die(f"control file missing required key: {key}")
    if not RUN_ID_RE.match(cfg["run_id"]):
        die("run_id must be 6-81 chars of [A-Za-z0-9._-]")
    if not SAFE_HF_PATH.match(cfg["hf_path"]):
        die("hf_path must look like 'archnemix/<main>/<sub>[/<subsub>]'")
    batch = (REPO_ROOT / cfg["batch_dir"]).resolve()
    if not (STAGING == batch or STAGING in batch.parents):
        die("batch_dir must resolve inside staging/")
    if not batch.is_dir():
        die(f"batch_dir does not exist: {cfg['batch_dir']}")
    return cfg, batch


def collect_files(batch):
    files = [p for p in batch.rglob("*") if p.is_file()]
    if len(files) > MAX_FILES:
        die(f"too many files ({len(files)} > {MAX_FILES})")
    for p in files:
        if p.suffix.lower() not in ALLOWED_SUFFIXES:
            die(f"disallowed file type in batch: {p.name}")
    return files


def hash_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--control", default="control/upload_request.json")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg, batch = load_control(REPO_ROOT / args.control)
    files = collect_files(batch)

    total_bytes = 0
    file_entries = []
    for p in files:
        size = p.stat().st_size
        total_bytes += size
        if total_bytes > MAX_BATCH_BYTES:
            die("batch exceeds 2 GiB cap")
        file_entries.append({"name": p.name, "bytes": size, "sha256": hash_file(p)})

    target = cfg["hf_path"].rstrip("/") + f"/{cfg['run_id']}"
    print(f"hf_sync: {len(files)} files, {total_bytes} bytes -> hf:{target}")

    if args.dry_run:
        print("hf_sync: DRY-RUN (no upload). Receipt would be written.")
    else:
        token = os.environ.get("HF_TOKEN")
        bucket = os.environ.get("ARCHNEMIX_BUCKET")
        if not token:
            die("HF_TOKEN is not set (configure it as a GitHub Actions secret)")
        if not bucket:
            die("ARCHNEMIX_BUCKET is not set (configure it as a GitHub Actions variable/secret)")
        if shutil.which("hf"):
            # HF Storage Buckets (hf CLI v1.x): sync the batch dir into the bucket.
            # Destination: hf://buckets/<namespace>/<bucket>/<hf_path-without-archnemix-prefix>/<run_id>/
            dest = f"hf://buckets/{bucket}/{cfg['hf_path'].split('/', 1)[1] if cfg['hf_path'].startswith('archnemix/') else cfg['hf_path']}/{cfg['run_id']}"
            print("hf_sync: hf CLI found; starting bucket sync")
            r = subprocess.run(["hf", "buckets", "sync", str(batch), dest],
                               capture_output=True, text=True, timeout=3600,
                               env={**os.environ, "HF_TOKEN": token})
            if r.returncode != 0:
                die(f"hf buckets sync failed (exit {r.returncode})")
            print("hf_sync: bucket sync complete")
        else:
            # Fallback: bucket not reachable via CLI -> dataset-repo path (legacy).
            try:
                from huggingface_hub import HfApi
            except ImportError:
                die("no 'hf' CLI and huggingface_hub missing; cannot upload")
            print("hf_sync: WARNING 'hf' CLI not found; falling back to dataset-repo upload. "
                  "Set bucket mode explicitly or install huggingface_hub>=1.5.")
            api = HfApi(token=token)
            for p in files:
                api.upload_file(
                    path_or_fileobj=str(p),
                    path_in_repo=f"{cfg['hf_path'].split('/', 1)[1]}/{cfg['run_id']}/{p.name}",
                    repo_id=bucket,
                    repo_type="dataset",
                )
                print(f"hf_sync: uploaded {p.name} ({p.stat().st_size} bytes)")

    receipt = {
        "run_id": cfg["run_id"],
        "category": cfg["category"],
        "cell": cfg.get("cell"),
        "batch_sha256_files": file_entries,
        "total_bytes": total_bytes,
        "file_count": len(files),
        "hf_destination": f"hf:{target}",
        "dry_run": args.dry_run,
        "verifier_version": cfg.get("verifier_version", "unknown"),
    }
    RECEIPTS.mkdir(exist_ok=True)
    out = RECEIPTS / f"{cfg['run_id']}.json"
    out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(f"hf_sync: receipt written to receipts/{out.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
