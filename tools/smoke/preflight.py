#!/usr/bin/env python3
"""Preflight: does the relay's agent API route exist at RELAY_URL?

Sends a deliberately unauthenticated GET to {RELAY_URL}/desktop/status:
  200/401/403 -> route exists, config sane (exit 0)
  404         -> mount prefix missing (exit 1)
  anything else / network error -> exit 1

Needs NO secrets, mutates NOTHING, and on GitHub runners it fails in seconds —
before any expensive macOS setup step. Prints NOTHING stored in secrets or
variables: only set/unset-style booleans and HTTP status codes. (Response
bodies are not echoed; the relay error payloads are ours, but the rule is
"never print values", full stop.)
"""
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

url = (os.environ.get("RELAY_URL") or "").rstrip("/")
print(f"[preflight {time.strftime('%H:%M:%S')}] RELAY_URL set: {'yes' if url else 'NO'}", flush=True)
if not url:
    print("FAIL — RELAY_URL is not set (set it as an Actions variable or secret)")
    sys.exit(1)
has_prefix = urllib.parse.urlparse(url).path not in ("", "/")
print(f"mount prefix present: {'yes' if has_prefix else 'NO'}")
if not has_prefix:
    print("WARN — RELAY_URL has no path; the relay mounts its API under /dataset_verification")
target = url + "/desktop/status"
req = urllib.request.Request(target, method="GET")
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        print(f"OK — GET /desktop/status responded {resp.status} (route exists)")
        sys.exit(0)
except urllib.error.HTTPError as e:
    print(f"GET /desktop/status -> HTTP {e.code}")
    if e.code in (401, 403):
        print("OK — route exists (auth rejected, as expected without credentials)")
        sys.exit(0)
    if e.code == 404:
        print("FAIL — route not found. RELAY_URL is missing the mount prefix;")
        print("expected something like https://<space>.hf.space/dataset_verification")
        sys.exit(1)
    print(f"FAIL — unexpected HTTP {e.code}")
    sys.exit(1)
except urllib.error.URLError:
    print("FAIL — network error reaching /desktop/status")
    sys.exit(1)
