#!/usr/bin/env python3
"""PR/branch diff guard for Archx-Dataset: refuse dataset content & secrets entering Git.

Usage:  python tools/ci/guard_no_data.py <base_ref> [head_ref]
Exits non-zero (with names only, never matches) if any changed/added file:
  - has a data/artifact extension or exceeds 2 MB;
  - matches a secret pattern (hf_, ghp_, private keys, AWS, bearer tokens);
  - is a JSONL line file containing sample payloads (heuristic).
"""
import json
import re
import subprocess
import sys

DENY_EXT = {".jsonl", ".parquet", ".arrow", ".feather", ".h5", ".hdf5", ".bin",
            ".safetensors", ".ckpt", ".pt", ".pth", ".onnx", ".db", ".sqlite",
            ".zip", ".tar", ".gz", ".tgz", ".7z", ".xz"}
ALLOW_PREFIXES = ("receipts/", "schema/", "categories/", "profiles/", "quotas/",
                  "control/", "docs/", "tools/", "space/", ".github/", "config/")
DENY_PATTERNS = [
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN (RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
]
MAX_BYTES = 2 * 1024 * 1024

def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)

def main():
    base = sys.argv[1] if len(sys.argv) > 1 else "origin/main"
    head = sys.argv[2] if len(sys.argv) > 2 else "HEAD"
    merge_base = git("merge-base", base, head).stdout.strip() or base
    diff = git("diff", "--name-only", f"{merge_base}..{head}").stdout.split()
    violations = []

    for path in diff:
        lower = path.lower()
        dot = lower.rfind(".")
        ext = lower[dot:] if dot != -1 else ""
        if ext in DENY_EXT and not lower.startswith(ALLOW_PREFIXES):
            violations.append(f"{path}: denied extension {ext}")
            continue
        # size check via working tree
        import os
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > MAX_BYTES and not lower.startswith(ALLOW_PREFIXES):
            violations.append(f"{path}: file too large ({size} bytes)")
            continue
        try:
            with open(path, "r", errors="ignore") as fh:
                text = fh.read(MAX_BYTES)
        except OSError:
            continue
        for rx in DENY_PATTERNS:
            if rx.search(text):
                violations.append(f"{path}: secret pattern {rx.pattern[:12]}…")
                break
        if lower.startswith(("receipts/", "control/")):
            continue  # receipts/control are machine-written; scrub.py covers them
        if text.count('\n"solution"') > 2 or text.count('"starter_code"') > 2:
            violations.append(f"{path}: looks like JSONL dataset payload")

    for v in violations:
        print("GUARD-FAIL", v)
    if violations:
        print(f"guard_no_data: {len(violations)} violation(s); merge blocked")
        return 1
    print(f"guard_no_data: clean ({len(diff)} files checked)")
    return 0

if __name__ == "__main__":
    sys.exit(main())
