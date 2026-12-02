#!/usr/bin/env python3
"""Language selection + runner-ID reservation test (local, no external network).

Boots a relay and verifies:
  1.  jobs may carry an explicit runtime tag (kept, lowercased)
  2.  a job without runtime is inferred from file extensions (.go -> go-1.23, .py -> python-3.12)
  3.  mixed-language jobs without runtime are rejected 422 (ambiguous)
  4.  jobs whose files have no recognizable extension are rejected 422 (or use DEFAULT_RUNTIME)
  5.  inference covers go/swift/kotlin/ruby/php (new native defaults)
  6.  runner registration is rejected (422) when worker_id is outside the reserved
      ranges or paired with the wrong OS (linux 1-20, macos 21-40, windows 41-50)
  7.  valid registrations are accepted (linux 1, macos 21, windows 41, linux 20, windows 50)
  8.  batch matrix + inference compose: matrix cells carry the inferred runtime
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PORT = 8794
BASE = f"http://127.0.0.1:{PORT}/dataset_verification"
PERSIST_DIR = "/tmp/relay_languages_test"
SPACE_DIR = os.path.join(os.path.dirname(__file__), "..")
ENV = dict(os.environ, PERSIST_DIR=PERSIST_DIR,
           RUNNER_API_KEY="runner-key", AGENT_API_KEY="agent-key",
           PUSH_URL_HOST_SUFFIX="*", RETENTION_SECONDS="10800")


def req(method, path, body=None, key="agent-key", timeout=15):
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if key:
        r.add_header("Authorization", f"Bearer {key}")
    if not isinstance(body, bytes):
        r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def req_raw(method, path, body=None, key="agent-key", timeout=15):
    data = json.dumps(body).encode()
    r = urllib.request.Request(BASE + path, data=data, method=method)
    if key:
        r.add_header("Authorization", f"Bearer {key}")
    r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        payload = e.read().decode() or "{}"
        try:
            payload = json.loads(payload)
        except Exception:
            pass
        return e.code, payload


def register(worker_id, platform, runtimes=("python-3.12",)):
    return req_raw("POST", "/worker/register",
                   {"worker_id": worker_id, "url": f"http://127.0.0.1:9/{worker_id}",
                    "environment": {"platform": platform, "os_version": "test",
                                    "runtimes": list(runtimes), "max_concurrent_jobs": 1}},
                   key="runner-key")


def submit_job(files, runtime=None, job_id="job_lang", batch_id="batch_lang", **kw):
    job = {"job_id": job_id, "platform": "linux", "files": files,
           "entry_point": "python main.py", "timeout": 15}
    if runtime is not None:
        job["runtime"] = runtime
    job.update(kw)
    body = {"batch_id": batch_id, "jobs": [job]}
    return req_raw("POST", "/desktop/batch", body)


def main():
    shutil.rmtree(PERSIST_DIR, ignore_errors=True)
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app",
                             "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=SPACE_DIR, env=ENV,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ok, fail = [], []
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(f"{BASE}/health", timeout=1)
                break
            except Exception:
                time.sleep(0.5)
        else:
            proc.kill()
            raise RuntimeError("boot failed")
        print("1. booted (runtime inference + ID reservation)")

        # ---------- 2. explicit runtime tag is kept (and lowercased) ----------
        s, body = submit_job({"main.txt": "hello\n"}, runtime="Rust-Stable",
                             job_id="job_explicit", batch_id="batch_explicit")
        cells = [r for r in req("GET", "/desktop/batch/batch_explicit")["results"]]
        assert s == 200 or s == 201, (s, body)
        assert cells and cells[0]["runtime"] == "rust-stable", cells
        ok.append("explicit runtime tag kept (lowercased): Rust-Stable -> rust-stable")
        print("  PASS  explicit runtime tag kept (lowercased)")

        # ---------- 3. inference: .py and .go and matrix composition ----------
        for fname, want in (("main.py", "python-3.12"), ("main.go", "go-1.23"),
                            ("main.swift", "swift-6"), ("Main.kt", "kotlin-2"),
                            ("app.rb", "ruby-3.3"), ("index.php", "php-8.3")):
            b = f"batch_infer_{fname.split('.')[-1]}"
            s, body = submit_job({fname: "x\n"}, job_id=f"job_{fname}", batch_id=b)
            assert s in (200, 201), (fname, s, body)
            cells = req("GET", f"/desktop/batch/{b}")["results"]
            assert cells and cells[0]["runtime"] == want, (fname, cells)
            ok.append(f"inferred {fname} -> {want}")
        print("  PASS  inference: .py/.go/.swift/.kt/.rb/.php map to native toolchain tags")

        # ---------- 4. ambiguous mixed-language job -> 422 ----------
        s, body = submit_job({"main.py": "x\n", "main.js": "x\n"},
                             job_id="job_ambig", batch_id="batch_ambig")
        assert s == 422, (s, body)
        assert "ambiguous" in json.dumps(body).lower() or "no runtime" in json.dumps(body).lower(), body
        ok.append("mixed python+js without runtime -> 422 (ambiguous)")
        print("  PASS  mixed-language job without runtime -> 422")

        # ---------- 5. no recognizable extension -> 422 ----------
        s, body = submit_job({"Makefile": "all:\n\ttrue\n"},
                             job_id="job_noext", batch_id="batch_noext")
        assert s == 422, (s, body)
        ok.append("unrecognizable extensions -> 422 (no DEFAULT_RUNTIME configured)")
        print("  PASS  unrecognizable extensions -> 422")

        # ---------- 6. runner ID reservation ranges ----------
        cases = [
            (1, "linux", True), (20, "linux", True),
            (21, "macos", True), (40, "macos", True),
            (41, "windows", True), (50, "windows", True),
            (21, "linux", False), (1, "macos", False),
            (1, "windows", False), (5, "windows", False),
            (41, "linux", False), (41, "macos", False),
            (20, "macos", False), (51, "windows", False),
            (99, "linux", False), (0, "linux", False),
        ]
        mismatches = []
        for wid, platform, expect_ok in cases:
            s, body = register(wid, platform)
            got_ok = s in (200, 201)
            if got_ok != expect_ok:
                mismatches.append((wid, platform, expect_ok, s, body))
        assert not mismatches, mismatches
        ok.append("runner ID reservation enforced: linux 1-20, macos 21-40, windows 41-50 (out-of-range/mismatch -> 422)")
        print("  PASS  runner ID reservation ranges enforced (16/16 cases)")

        # ---------- 7. matrix + inference compose ----------
        b = "batch_matrix_infer"
        s, body = submit_job({"main.go": "package main\nfunc main() {}\n"},
                             job_id="job_matrix_infer", batch_id=b,
                             matrix={"platforms": ["linux", "macos"], "stdin_cases": ["a\n", "b\n"]})
        assert s in (200, 201), (s, body)
        cells = req("GET", f"/desktop/batch/{b}")["results"]
        runtimes = {c["runtime"] for c in cells}
        platforms = {c["platform"] for c in cells}
        assert runtimes == {"go-1.23"}, runtimes
        assert platforms == {"linux", "macos"}, platforms
        assert len(cells) == 4, cells
        ok.append("matrix x inference: 4 cells, runtime go-1.23 on both platforms")
        print("  PASS  matrix x extension inference compose")

        print()
        print(f"LANGUAGES TOTAL: {len(ok)} passed, {len(fail)} failed")
        return 1 if fail else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
