#!/usr/bin/env python3
"""Fail-closed log/receipt scrubber for Archx-Dataset.

Scans stdin or files for secret-like and dataset-content-like patterns.
If anything is found, prints only the LOCATION and PATTERN NAME (never the
matched text) and exits 1. Intended as a CI gate before committing receipts.
"""
import re
import sys

PATTERNS = [
    ("hf_token",        re.compile(r"hf_[A-Za-z0-9]{20,}")),
    ("github_token",    re.compile(r"(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}")),
    ("aws_access_key",  re.compile(r"AKIA[0-9A-Z]{16}")),
    ("private_key",     re.compile(r"-----BEGIN (RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("slack_token",     re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("generic_bearer",  re.compile(r"Bearer\s+[A-Za-z0-9._-]{30,}", re.I)),
    ("openai_key",      re.compile(r"sk-[A-Za-z0-9_-]{20,}")),
    ("google_api_key",  re.compile(r"AIza[0-9A-Za-z_-]{20,}")),
    # dataset-content markers: a receipt must never contain sample payloads
    ("sample_payload",  re.compile(r"\"(solution|starter_code|tests|prompt|response|completion)\"\s*:\s*\"[^\"]{200,}")),
    ("jsonl_record",    re.compile(r"^\{\"id\":\s*\"archx-.*\"solution\"", re.M)),
]

def scan_text(label, text):
    hits = []
    for name, rx in PATTERNS:
        if rx.search(text):
            hits.append((label, name))
    return hits

def main(argv):
    hits = []
    if len(argv) > 1:
        for path in argv[1:]:
            try:
                with open(path, "r", errors="ignore") as fh:
                    hits += scan_text(path, fh.read())
            except OSError as e:
                hits.append((path, f"unreadable:{e.__class__.__name__}"))
    else:
        hits += scan_text("stdin", sys.stdin.read())
    for label, name in hits:
        # NOTE: prints pattern name only — never the matched secret/content
        print(f"SCRUB-FAIL {label}: pattern={name}")
    if hits:
        print(f"scrub: {len(hits)} violation(s); refusing to proceed")
        return 1
    print("scrub: clean")
    return 0

if __name__ == "__main__":
    sys.exit(main(sys.argv))
