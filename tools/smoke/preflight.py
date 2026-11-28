#!/usr/bin/env python3
"""Preflight: does the relay's agent API route exist at RELAY_URL?

Sends a deliberately unauthenticated GET to {RELAY_URL}/desktop/status:
  200/401/403 -> route exists, config sane (exit 0)
  404         -> mount prefix missing (exit 1)
  anything else / network error -> exit 1

Needs NO secrets, mutates NOTHING, and on GitHub runners it fails in seconds —
before any expensive macOS setup step. No keys are printed or required.
"""
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

url = (os.environ.get("RELAY_URL") or "").rstrip("/")
print(f"[preflight {time.strftime('%H:%M:%S')}] RELAY_URL={url or '<unset>'}", flush=True)
if not url:
    print("FAIL — RELAY_URL is not set (set it as an Actions variable or secret)")
    sys.exit(1)
path = urllib.parse.urlparse(url).path
if path in ("", "/"):
    print("WARN — RELAY_URL has no path; the relay mounts its API under /dataset_verification")
target = url + "/desktop/status"
req = urllib.request.Request(target, method="GET")
try:
    with urllib.request.urlopen(req, timeout=20) as resp:
        print(f"OK — {target} responded {resp.status} (route exists)")
        sys.exit(0)
except urllib.error.HTTPError as e:
    body = e.read()[:200]
    print(f"{target} -> HTTP {e.code}: {body!r}")
    if e.code in (401, 403):
        print("OK — route exists (auth rejected, as expected without credentials)")
        sys.exit(0)
    if e.code == 404:
        print("FAIL — route not found. RELAY_URL is missing the mount prefix;")
        print("expected something like https://<space>.hf.space/dataset_verification")
        sys.exit(1)
    print(f"FAIL — unexpected HTTP {e.code}")
    sys.exit(1)
except urllib.error.URLError as e:
    print(f"FAIL — network error reaching {target}: {e.reason}")
    sys.exit(1)
