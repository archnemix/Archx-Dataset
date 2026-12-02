#!/usr/bin/env python3
"""Minimal, dependency-free client for the Archx relay v4.

    from tools.agent.relay_client import RelayClient
    rc = RelayClient()                      # env: RELAY_URL, AGENT_API_KEY
    out = rc.submit_batch(jobs)             # one batch_id for the whole batch
    fin = rc.wait_batch(out["batch_id"])    # results include per-cell outcomes

CLI:
    python -m tools.agent.relay_client status
    python -m tools.agent.relay_client submit jobs.json
    python -m tools.agent.relay_client poll <batch_id> [--consume]
    python -m tools.agent.relay_client artifact <artifact_id> [out_file]
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

RELAY_URL = os.environ.get("RELAY_URL", "").rstrip("/")
AGENT_API_KEY = os.environ.get("AGENT_API_KEY", "")

class RelayError(RuntimeError):
    pass

class RelayClient:
    def __init__(self, base_url: str = RELAY_URL, key: str = AGENT_API_KEY, timeout: float = 30.0):
        if not base_url or not key:
            raise RelayError("RELAY_URL and AGENT_API_KEY must be set")
        self.base = base_url
        self.key = key
        self.timeout = timeout

    def _req(self, method, path, body=None, query="", raw=None, timeout=None):
        if query:
            query = "&".join(f"{k}={urllib.parse.quote(v, safe='')}"
                             for k, v in (p.split("=", 1) for p in query.split("&") if p))
        url = f"{self.base}{path}{('?' + query) if query else ''}"
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.key}")
        if raw is None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                payload = r.read()
                ctype = r.headers.get("Content-Type", "")
                return payload if (raw is not None or "application/octet-stream" in ctype
                                   or "image/" in ctype or "audio/" in ctype) else json.loads(payload)
        except urllib.error.HTTPError as e:
            detail = ""
            if os.environ.get("ARCHX_DEBUG"):
                try:
                    detail = e.read().decode(errors="ignore")
                except Exception:
                    detail = "<unreadable>"
            raise RelayError(f"HTTP {e.code} on {method} {path} {detail}") from None
        except urllib.error.URLError as e:
            raise RelayError(f"connection error on {method} {path}: {e.reason}") from None

    # ---------- batches ----------
    def submit_batch(self, jobs, batch_id=None):
        body = {"jobs": jobs}
        if batch_id:
            body["batch_id"] = batch_id
        return self._req("POST", "/desktop/batch", body)

    def get_batch(self, batch_id: str, consume: bool = False):
        return self._req("GET", f"/desktop/batch/{batch_id}",
                         query=f"consume={'true' if consume else 'false'}")

    def wait_batch(self, batch_id: str, timeout: float = 3600.0,
                   poll_interval: float = 10.0, consume: bool = True):
        deadline = time.time() + timeout
        while time.time() < deadline:
            res = self.get_batch(batch_id, consume=consume)
            if res.get("status") == "complete":
                return res
            time.sleep(poll_interval)
        raise RelayError(f"timed out waiting for batch {batch_id}")

    def cancel_batch(self, batch_id: str):
        return self._req("DELETE", f"/desktop/batch/{batch_id}")

    # ---------- artifacts ----------
    def download_artifact(self, artifact_id: str, out_path: str = None) -> bytes:
        data = self._req("GET", f"/desktop/artifact/{artifact_id}", raw=b"")
        if out_path:
            with open(out_path, "wb") as fh:
                fh.write(data)
        return data

    # ---------- admin ----------
    def status(self):
        return self._req("GET", "/desktop/status")

def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    cmd = sys.argv[1]
    rc = RelayClient()
    if cmd == "status":
        s = rc.status()
        print(json.dumps({"jobs_by_status": s.get("jobs_by_status"),
                          "pending_batches": s.get("pending_batches"),
                          "workers": len(s.get("workers", [])),
                          "schema": s.get("schema")}, indent=2))
    elif cmd == "submit":
        jobs = json.load(open(sys.argv[2]))
        if isinstance(jobs, dict) and "jobs" in jobs:
            jobs = jobs["jobs"]
        print(json.dumps(rc.submit_batch(jobs), indent=2))
    elif cmd == "poll":
        consume = "--consume" in sys.argv
        print(json.dumps(rc.get_batch(sys.argv[2], consume=consume), indent=2))
    elif cmd == "artifact":
        data = rc.download_artifact(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None)
        print(f"artifact {sys.argv[2]}: {len(data)} bytes")
    else:
        print(f"unknown command: {cmd}")
        return 2
    return 0

if __name__ == "__main__":
    sys.exit(main())
