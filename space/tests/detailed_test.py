#!/usr/bin/env python3
"""Detailed edge-case suite for the Archx relay (schema 4).

Boots its own local relay subprocess (no network) and real runner worker
subprocesses. Companion to e2e_test.py — this suite focuses on exactly-once
semantics, expiry/requeue, and load:

 1. boot; /health reports schema 4; agent endpoints reject runner keys (401)
 2. matrix (2 runtimes x 4 stdin cases) = 8 cells, ONE batch_id; every cell's
    stdin verified byte-exactly via the echo artifact uploaded by the runner
 3. unsafe ".." path in files -> checker_error (not a silent pass)
 4. duplicate /job delivery to a runner intake -> 202/202, duplicate flag,
    cell executed exactly once (counter file)
 5. duplicate /worker/result on a completed cell -> already_recorded; batch counted once
 5b. mixed-case platform ('Linux') registration still matches lowercase cells (GitHub-hosted
    runners export RUNNER_OS='Linux'/'Windows'/'macOS' by default; the relay must not miss)
 7. SURGE: one batch, 10 cells (1 platform x 1 runtime x 10 stdin cases),
    3 REAL workers x 1 slot -> all 10 complete exactly once, 10 unique artifacts
    byte-verified, batch finalizes once
 8. mid-work SIGKILL of a worker -> claim expires (5s buffer) -> requeued ->
    completed by a NEW worker; result byte-verified, still exactly once
 9. supersede: black-hole gen-1 intake gets /shutdown when the same worker_id
    re-registers with a new url
10. /worker/done -> claimed cell released back to queued -> completed by another worker
11. ?consume=true -> complete; second consume still 200 (results kept for the post-consumption window)
12. RAM-only /desktop/debug: 401 for agent keys, runner key reads events, DELETE purges
13. tally + teardown
"""
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PORT = 8796
BASE = f"http://127.0.0.1:{PORT}/dataset_verification"
PERSIST_DIR = "/tmp/relay_detailed_test"

MATRIX_PORT = 8831
UNSAFE_PORT = 8832
DUPE_PORT = 8834
SURGE1_PORT, SURGE2_PORT, SURGE3_PORT = 8841, 8842, 8843
KILL_PORT = 8835
COMPLETE_PORT = 8844
DONE_PORT = 8836
AFTER_DONE_PORT = 8837
SUPERSEDE_BH_PORT = 8848
DUPE2_BH_PORT = 8849
MIXEDCASE_BH_PORT = 8851

ENV = dict(os.environ, PERSIST_DIR=PERSIST_DIR,
           RUNNER_API_KEY="runner-key", AGENT_API_KEY="agent-key",
           PUSH_URL_HOST_SUFFIX="*", RETENTION_SECONDS="10800",
           CLAIM_TIMEOUT_BUFFER_SECONDS="5", HEARTBEAT_WINDOW_SECONDS="0")
SPACE_DIR = os.path.join(os.path.dirname(__file__), "..")

ECHO = ("import sys, pathlib\n"
        "data = sys.stdin.buffer.read()\n"
        "pathlib.Path('outputs').mkdir(exist_ok=True)\n"
        "pathlib.Path('outputs/echo.txt').write_bytes(data)\n"
        "print('echo-ok', len(data))\n")

def req(method, path, body=None, key="agent-key", query="", raw=False, timeout=15):
    from urllib.parse import quote
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    if query:
        query = "&".join(
            f"{k}={quote(v, safe='')}"
            for k, v in (p.split("=", 1) for p in query.split("&") if p))
    r = urllib.request.Request(BASE + path + (("?" + query) if query else ""), data=data, method=method)
    if key:
        r.add_header("Authorization", f"Bearer {key}")
    if not raw:
        r.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        payload = resp.read()
        return (resp.status, payload, dict(resp.headers)) if raw else json.loads(payload.decode() or "{}")

def boot():
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app",
                             "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=SPACE_DIR, env=ENV,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/dataset_verification/health", timeout=1)
            return proc
        except Exception:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError("boot failed")

def start_worker(name, runner_id, runner_os, port, tags="python-3.12", max_concurrent="1"):
    env = dict(os.environ,
               RELAY_URL=BASE, RUNNER_API_KEY="runner-key",
               RUNNER_ID=str(runner_id), RUNNER_OS=runner_os,
               RUNTIME_TAGS=tags, RUNNER_PORT=str(port),
               RUNNER_LOCAL_URL=f"http://127.0.0.1:{port}",
               RUNNER_MODE="push",
               MAX_CONCURRENT_JOBS=str(max_concurrent), RUNNER_LIFETIME_SECONDS="300",
               BASE_VENV_DIR="/tmp/relay_detailed_novenv")
    logf = open(f"/tmp/relay_detailed_{name}.log", "w")
    return subprocess.Popen([sys.executable, os.path.join(REPO, "tools", "runner", "worker.py")],
                            env=env, cwd=REPO, stdout=logf, stderr=subprocess.STDOUT)

def retire(worker_id, url):
    """Mark a (terminated) worker reported_done so the push loop stops targeting it."""
    try:
        req("POST", "/worker/done", {"worker_id": worker_id, "url": url}, key="runner-key")
    except Exception:
        pass

class BlackHole:
    """Accepts /job (202) and /shutdown (200) with correct auth, records posts, never runs cells."""
    def __init__(self, port):
        self.records = []
        outer = self
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *a): pass
            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers(); self.wfile.write(body)
            def do_GET(self):
                self._json(401, {"detail": "auth required"})
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                if self.headers.get("Authorization") != "Bearer runner-key":
                    return self._json(401, {"detail": "Unauthorized"})
                path = self.path.rstrip("/")
                outer.records.append(path)
                if path == "/job":
                    return self._json(202, {"accepted": True})
                if path == "/shutdown":
                    return self._json(200, {"draining": True})
                self._json(404, {"detail": "not found"})
        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        try:
            self.server.shutdown()
        except Exception:
            pass

def wait_for(predicate, timeout_s, what, interval=1.0):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    raise RuntimeError(f"timeout waiting for: {what}")

def cell_row(batch_id, idx=0):
    return req("GET", f"/desktop/batch/{batch_id}")["results"][idx]

def main():
    shutil.rmtree(PERSIST_DIR, ignore_errors=True)
    workers = []
    ok = []
    fail = []

    def check(label, fn):
        try:
            fn()
            ok.append(label)
            print(f"  PASS  {label}")
        except Exception as e:
            fail.append((label, e))
            print(f"  FAIL  {label}: {e}")

    proc = boot()
    print("1. booted")

    # ---------- 1. boot + schema 4 + audience-scoped keys ----------
    try:
        health = json.load(urllib.request.urlopen(
            f"http://127.0.0.1:{PORT}/dataset_verification/health", timeout=5))
        assert health["schema"] == 4, f"schema must be 4, got {health}"
        try:
            req("GET", "/desktop/status", key="runner-key")
            raise AssertionError("runner key must not read agent endpoints")
        except urllib.error.HTTPError as e:
            assert e.code == 401, e.code
        ok.append("boot + schema 4 + audience-scoped keys")
        print("  PASS  boot + schema 4 + audience-scoped keys")
    except Exception as e:
        fail.append(("boot + schema 4 + audience-scoped keys", e))
        print(f"  FAIL  boot: {e}")

    # ---------- 2. matrix: 2 runtimes x 4 stdin cases = 8 cells, one batch ----------
    print("2. matrix batch (8 cells, one batch_id, stdin byte-verified)")
    matrix = {
        "batch_id": "batch_detail_matrix",
        "jobs": [{
            "job_id": "job_matrix",
            "platform": "linux",
            "runtime": "python-3.12",
            "files": {"main.py": ECHO},
            "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 15}],
            "timeout": 15,
            "matrix": {"platforms": ["linux"],
                       "runtimes": ["python-3.11", "python-3.12"],
                       "stdin_cases": ["case-a\n", "case-b\n", "case-c\n", "case-d\n"]},
        }],
    }
    matrix_worker = start_worker("matrix", 1, "linux", MATRIX_PORT,
                                 tags="python-3.11,python-3.12", max_concurrent="4")
    workers.append(("matrix", matrix_worker, 1, MATRIX_PORT))
    try:
        req("POST", "/desktop/batch", matrix)
        wait_for(lambda: req("GET", "/desktop/batch/batch_detail_matrix")["completed_job_count"] == 8,
                 150, "all 8 matrix cells complete", interval=2.0)
        rows = req("GET", "/desktop/batch/batch_detail_matrix")["results"]
        assert len(rows) == 8
        assert all(r["status"] == "complete" for r in rows)
        assert all(r["result"]["category"] == "success" for r in rows)
        got_bytes = sorted(
            hashlib.sha256(
                req("GET", f"/desktop/artifact/{r['result']['artifacts'][0]['artifact_id']}",
                    raw=True)[1]
            ).hexdigest()
            for r in rows if r["result"].get("artifacts")
        )
        expected_bytes = sorted(
            hashlib.sha256(c.encode()).hexdigest()
            for c in ["case-a\n", "case-b\n", "case-c\n", "case-d\n"] * 2  # one per runtime
        )
        assert got_bytes == expected_bytes, "per-cell stdin echo bytes mismatch"
        ok.append("matrix 8 cells one batch_id; per-cell stdin byte-verified")
        print("  PASS  matrix 8 cells, one batch_id, stdin byte-verified")
        fin = req("GET", "/desktop/batch/batch_detail_matrix", query="consume=true")
        assert fin["status"] == "complete" and fin["remaining"] == 0
    except Exception as e:
        fail.append(("matrix 8 cells", e))
        print(f"  FAIL  matrix: {e}")
    matrix_worker.terminate()
    try:
        matrix_worker.wait(timeout=20)
    except Exception:
        matrix_worker.kill()
    retire(1, f"http://127.0.0.1:{MATRIX_PORT}")

    # ---------- 3. unsafe ".." path -> checker_error ----------
    print("3. unsafe file path -> checker_error")
    unsafe_batch = {
        "batch_id": "batch_detail_unsafe",
        "jobs": [{"job_id": "job_unsafe", "platform": "linux", "runtime": "python-3.12",
                  "files": {"../evil.txt": "escape", "main.py": "print('unreachable')\n"},
                  "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 15}],
                  "timeout": 15}],
    }
    unsafe_worker = start_worker("unsafe", 2, "linux", UNSAFE_PORT)
    workers.append(("unsafe", unsafe_worker, 2, UNSAFE_PORT))
    try:
        req("POST", "/desktop/batch", unsafe_batch)
        wait_for(lambda: cell_row("batch_detail_unsafe")["status"] == "complete",
                 90, "unsafe cell completes", interval=1.0)
        r = cell_row("batch_detail_unsafe")
        assert r["result"]["category"] == "checker_error", r["result"].get("category")
        ok.append("unsafe path -> checker_error")
        print("  PASS  unsafe path -> checker_error")
        req("GET", "/desktop/batch/batch_detail_unsafe", query="consume=true")
    except Exception as e:
        fail.append(("unsafe path -> checker_error", e))
        print(f"  FAIL  unsafe path: {e}")
    unsafe_worker.terminate()
    try:
        unsafe_worker.wait(timeout=20)
    except Exception:
        unsafe_worker.kill()
    retire(2, f"http://127.0.0.1:{UNSAFE_PORT}")

    # ---------- 4. duplicate /job delivery executes exactly once ----------
    print("4. duplicate /job delivery -> exactly-once execution")
    counter_file = Path("/tmp/relay_detailed_dupe_counter.txt")
    counter_file.unlink(missing_ok=True)
    dupe_worker = start_worker("dupe", 51, "linux", DUPE_PORT, max_concurrent="1")
    workers.append(("dupe", dupe_worker, 51, DUPE_PORT))
    try:
        time.sleep(2.0)   # let the worker register and open its intake
        dupe_body = {
            "job_id": "job_dupe1#linux/python-3.12",
            "platform": "linux", "runtime": "python-3.12",
            "files": {"main.py":
                      "import time, pathlib\n"
                      "time.sleep(3)\n"
                      "p = pathlib.Path('/tmp/relay_detailed_dupe_counter.txt')\n"
                      "p.write_text((p.read_text() if p.exists() else '') + 'x\\n')\n"},
            "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 30}]}
        statuses, duplicates = [], []
        for _ in range(2):
            data = json.dumps(dupe_body).encode()
            r = urllib.request.Request(f"http://127.0.0.1:{DUPE_PORT}/job", data=data, method="POST")
            r.add_header("Authorization", "Bearer runner-key")
            r.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(r, timeout=10) as resp:
                body = json.loads(resp.read())
                statuses.append(resp.status)
                duplicates.append(bool(body.get("duplicate")))
        assert statuses == [202, 202], statuses
        assert duplicates == [False, True], duplicates
        wait_for(lambda: counter_file.exists() and "x" in counter_file.read_text(),
                 30, "dupe cell writes counter", interval=1.0)
        assert counter_file.read_text() == "x\n", counter_file.read_text()
        ok.append("duplicate /job -> 202/202, executed exactly once")
        print("  PASS  duplicate /job -> 202/202, executed exactly once")
    except Exception as e:
        fail.append(("duplicate /job exactly-once", e))
        print(f"  FAIL  duplicate /job: {e}")
    dupe_worker.terminate()
    try:
        dupe_worker.wait(timeout=20)
    except Exception:
        dupe_worker.kill()
    retire(51, f"http://127.0.0.1:{DUPE_PORT}")
    counter_file.unlink(missing_ok=True)

    # ---------- 5 & 6. duplicate /worker/result and /worker/artifact ----------
    print("5/6. duplicate /worker/result -> already_recorded; duplicate artifact -> same id")
    dupe2_batch = {
        "batch_id": "batch_detail_dupe2",
        "jobs": [{"job_id": "job_dupe2", "platform": "linux", "runtime": "python-3.12",
                  "files": {"main.py": "print('dupe2-ok')\n"},
                  "entry_point": "python main.py", "timeout": 15,
                  "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 15}]}],
    }
    req("POST", "/desktop/batch", dupe2_batch)
    bh_dupe2 = BlackHole(DUPE2_BH_PORT)
    try:
        req("POST", "/worker/register",
            {"worker_id": 91, "url": "http://127.0.0.1:9",
             "urls": ["http://127.0.0.1:9", f"http://127.0.0.1:{DUPE2_BH_PORT}"],
             "environment": {"platform": "linux", "os_version": "ubuntu",
                             "runtimes": ["python-3.12"], "max_concurrent_jobs": 1}},
            key="runner-key")
        wait_for(lambda: "/job" in bh_dupe2.records, 45, "dupe2 cell pushed via failover", interval=1.0)
        cell_id2 = req("GET", "/desktop/batch/batch_detail_dupe2")["results"][0]["job_id"]
        result_body = {"job_id": cell_id2, "exit_code": 0, "timed_out": False,
                       "category": "success",
                       "steps": [{"name": "run", "stdout": "dupe2-ok", "stderr": "",
                                  "exit_code": 0, "timed_out": False}],
                       "filesystem_state": None, "artifacts": []}
        q = f"worker_id=91&url=http://127.0.0.1:{DUPE2_BH_PORT}"
        first = req("POST", "/worker/result", result_body, key="runner-key", query=q)
        second = req("POST", "/worker/result", result_body, key="runner-key", query=q)
        assert first["status"] == "recorded", first
        assert second["status"] == "already_recorded", second
        b2 = req("GET", "/desktop/batch/batch_detail_dupe2")
        assert b2["completed_job_count"] == 1 and b2["job_count"] == 1
        ok.append("duplicate /worker/result -> already_recorded; batch counted once")
        print("  PASS  duplicate /worker/result -> already_recorded; batch counted once")
        art_payload = b"dupe-artifact-bytes-\x00\x01\x02"
        from urllib.parse import urlencode
        def put_artifact():
            q2 = urlencode({"job_id": cell_id2, "batch_id": "batch_detail_dupe2",
                            "path": "outputs/dupe.bin", "kind": "file"})
            r = urllib.request.Request(f"{BASE}/worker/artifact?{q2}",
                                       data=art_payload, method="POST")
            r.add_header("Authorization", "Bearer runner-key")
            with urllib.request.urlopen(r, timeout=15) as resp:
                return json.loads(resp.read())
        a1 = put_artifact()
        a2 = put_artifact()
        assert a1["artifact_id"] == a2["artifact_id"], (a1["artifact_id"], a2["artifact_id"])
        ok.append("duplicate /worker/artifact -> same artifact_id")
        print("  PASS  duplicate /worker/artifact -> same artifact_id")
        req("GET", "/desktop/batch/batch_detail_dupe2", query="consume=true")
    except Exception as e:
        fail.append(("duplicate /worker/result + /worker/artifact", e))
        print(f"  FAIL  duplicate result/artifact: {e}")
    bh_dupe2.stop()
    retire(91, "http://127.0.0.1:9")

    # ---------- 5b. mixed-case platform registration matches lowercase cells ----------
    print("5b. mixed-case platform ('Linux') registration matches lowercase cells")
    mixed_batch = {
        "batch_id": "batch_detail_mixedcase",
        "jobs": [{"job_id": "job_mixedcase", "platform": "linux", "runtime": "python-3.12",
                  "files": {"main.py": "print('mixed-ok')\n"},
                  "entry_point": "python main.py", "timeout": 15}],
    }
    req("POST", "/desktop/batch", mixed_batch)
    bh_mc = BlackHole(MIXEDCASE_BH_PORT)
    try:
        req("POST", "/worker/register",
            {"worker_id": 95, "url": f"http://127.0.0.1:{MIXEDCASE_BH_PORT}",
             "environment": {"platform": "Linux", "os_version": "ubuntu-test",
                             "runtimes": ["python-3.12"], "max_concurrent_jobs": 1}},
            key="runner-key")
        wait_for(lambda: "/job" in bh_mc.records, 45,
                 "cell pushed to mixed-case-registered worker", interval=1.0)
        ok.append("mixed-case platform registration matches lowercase cells")
        print("  PASS  mixed-case platform registration matches lowercase cells")
    except Exception as e:
        fail.append(("mixed-case platform registration", e))
        print(f"  FAIL  mixed-case platform registration: {e}")
    bh_mc.stop()
    retire(95, f"http://127.0.0.1:{MIXEDCASE_BH_PORT}")

    # ---------- 7. SURGE: 10 cells, 3 real workers x 1 slot ----------
    print("7. surge: 10 cells, 3 workers x 1 slot")
    surge = {
        "batch_id": "batch_detail_surge",
        "jobs": [{
            "job_id": "job_surge",
            "platform": "linux",
            "runtime": "python-3.12",
            "files": {"main.py": ECHO},
            "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 20}],
            "timeout": 20,
            "matrix": {"platforms": ["linux"], "runtimes": ["python-3.12"],
                       "stdin_cases": [f"surge-{i:02d}\n" for i in range(10)]},
        }],
    }
    req("POST", "/desktop/batch", surge)
    surge_workers = []
    for i, (name, wid, port) in enumerate([("surge1", 61, SURGE1_PORT),
                                           ("surge2", 62, SURGE2_PORT),
                                           ("surge3", 63, SURGE3_PORT)]):
        w = start_worker(name, wid, "linux", port, tags="python-3.12", max_concurrent="1")
        surge_workers.append(w)
        workers.append((name, w, wid, port))
    try:
        wait_for(lambda: req("GET", "/desktop/batch/batch_detail_surge")["completed_job_count"] == 10,
                 240, "all 10 surge cells complete", interval=2.0)
        rows = req("GET", "/desktop/batch/batch_detail_surge")["results"]
        assert len(rows) == 10, f"expected 10 results, got {len(rows)}"
        assert all(r["status"] == "complete" for r in rows)
        arts = [r for r in rows if r["result"].get("artifacts")]
        got = []
        for r in arts:
            art = r["result"]["artifacts"][0]
            code, data, headers = req("GET", f"/desktop/artifact/{art['artifact_id']}", raw=True)
            assert hashlib.sha256(data).hexdigest() == art["sha256"], "artifact sha mismatch"
            got.append(data)
        expected = sorted(f"surge-{i:02d}\n".encode() for i in range(10))
        assert sorted(got) == expected, "surge stdin echo bytes mismatch"
        sha_set = {hashlib.sha256(d).hexdigest() for d in got}
        assert len(sha_set) == 10, "artifacts are not all unique"
        ok.append("surge: 10/10 cells complete exactly once, 10 unique artifacts byte-verified")
        print("  PASS  surge: 10/10 cells complete, 10 unique artifacts byte-verified")
    except Exception as e:
        fail.append(("surge 10 cells / 3 workers", e))
        print(f"  FAIL  surge: {e}")
    finally:
        for i, w in enumerate(surge_workers):
            w.terminate()
        for w in surge_workers:
            try:
                w.wait(timeout=20)
            except Exception:
                w.kill()
        for i, wid, port in [(0, 61, SURGE1_PORT), (1, 62, SURGE2_PORT), (2, 63, SURGE3_PORT)]:
            retire(wid, f"http://127.0.0.1:{port}")

    # ---------- 8. mid-work SIGKILL -> claim expiry -> requeue -> completed ----------
    print("8. worker SIGKILL mid-work -> claim expiry -> requeue -> completion")
    kill_batch = {
        "batch_id": "batch_detail_kill",
        "jobs": [{"job_id": "job_kill", "platform": "linux", "runtime": "python-3.12",
                  "files": {"main.py": ECHO},
                  "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 8}],
                  "timeout": 8,
                  "matrix": {"platforms": ["linux"], "runtimes": ["python-3.12"],
                             "stdin_cases": ["victim\n"]}}],
    }
    req("POST", "/desktop/batch", kill_batch)
    kill_worker = start_worker("kill", 71, "linux", KILL_PORT, max_concurrent="1")
    workers.append(("kill", kill_worker, 71, KILL_PORT))
    try:
        wait_for(lambda: cell_row("batch_detail_kill")["status"] == "claimed",
                 60, "victim cell claimed by doomed worker", interval=0.5)
        kill_worker.send_signal(signal.SIGKILL)
        kill_worker.wait()
        print("   [kill] worker SIGKILLed while cell claimed; waiting for claim expiry + requeue")
        wait_for(lambda: cell_row("batch_detail_kill")["status"] == "queued",
                 90, "claimed cell requeued after claim_deadline", interval=1.0)
        completer = start_worker("complete", 72, "linux", COMPLETE_PORT, max_concurrent="1")
        workers.append(("complete", completer, 72, COMPLETE_PORT))
        try:
            wait_for(lambda: cell_row("batch_detail_kill")["status"] == "complete",
                     120, "requeued cell completed by a new worker", interval=1.0)
            r = cell_row("batch_detail_kill")
            assert r["result"]["category"] == "success", r["result"].get("category")
            art = r["result"]["artifacts"][0]
            code, data, _ = req("GET", f"/desktop/artifact/{art['artifact_id']}", raw=True)
            assert data == b"victim\n", data
            ok.append("SIGKILL mid-work -> claim expiry -> requeue -> exactly-once completion")
            print("  PASS  SIGKILL -> claim expiry -> requeue -> completed, bytes verified")
        finally:
            completer.terminate()
            try:
                completer.wait(timeout=20)
            except Exception:
                completer.kill()
            retire(72, f"http://127.0.0.1:{COMPLETE_PORT}")
    except Exception as e:
        fail.append(("kill -> expire -> requeue -> complete", e))
        print(f"  FAIL  kill/requeue: {e}")
    kill_worker.terminate()   # already dead; no-op
    retire(71, f"http://127.0.0.1:{KILL_PORT}")
    try:
        req("GET", "/desktop/batch/batch_detail_kill", query="consume=true")
    except Exception:
        pass

    # ---------- 9. supersede pushes /shutdown to the old generation ----------
    print("9. supersede -> old intake receives /shutdown")
    bh_sup = BlackHole(SUPERSEDE_BH_PORT)
    try:
        req("POST", "/worker/register",
            {"worker_id": 77, "url": f"http://127.0.0.1:{SUPERSEDE_BH_PORT}",
             "environment": {"platform": "linux", "os_version": "ubuntu",
                             "runtimes": ["python-3.12"], "max_concurrent_jobs": 1}},
            key="runner-key")
        req("POST", "/worker/register",
            {"worker_id": 77, "url": "http://127.0.0.1:9",
             "environment": {"platform": "linux", "os_version": "ubuntu",
                             "runtimes": ["python-3.12"], "max_concurrent_jobs": 1}},
            key="runner-key")
        wait_for(lambda: "/shutdown" in bh_sup.records, 15,
                 "superseded generation receives /shutdown", interval=0.5)
        ok.append("supersede -> /shutdown pushed to old generation")
        print("  PASS  supersede -> /shutdown pushed to old generation")
    except Exception as e:
        fail.append(("supersede /shutdown", e))
        print(f"  FAIL  supersede: {e}")
    bh_sup.stop()
    retire(77, "http://127.0.0.1:9")

    # ---------- 10. /worker/done releases the claim; another worker completes it ----------
    print("10. /worker/done releases claimed cell -> another worker completes it")
    done_batch = {
        "batch_id": "batch_detail_done",
        "jobs": [{"job_id": "job_done", "platform": "linux", "runtime": "python-3.12",
                  "files": {"main.py":
                            "import time, sys, pathlib\n"
                            "time.sleep(5)\n"
                            "data = sys.stdin.buffer.read()\n"
                            "pathlib.Path('outputs').mkdir(exist_ok=True)\n"
                            "pathlib.Path('outputs/echo.txt').write_bytes(data)\n"
                            "print('done-ok')\n"},
                  "steps": [{"name": "run", "entry_point": "python main.py", "timeout": 20}],
                  "timeout": 20,
                  "matrix": {"platforms": ["linux"], "runtimes": ["python-3.12"],
                             "stdin_cases": ["release-me\n"]}}],
    }
    req("POST", "/desktop/batch", done_batch)
    done_worker = start_worker("done", 81, "linux", DONE_PORT, max_concurrent="1")
    workers.append(("done", done_worker, 81, DONE_PORT))
    try:
        wait_for(lambda: cell_row("batch_detail_done")["status"] == "claimed",
                 60, "done-batch cell claimed by first worker", interval=0.5)
        released = req("POST", "/worker/done",
                       {"worker_id": 81, "url": f"http://127.0.0.1:{DONE_PORT}"},
                       key="runner-key")
        released_ids = released.get("released_job_ids", [])
        assert released_ids, f"/worker/done released nothing: {released}"
        done_worker.terminate()
        try:
            done_worker.wait(timeout=20)
        except Exception:
            done_worker.kill()
        wait_for(lambda: cell_row("batch_detail_done")["status"] == "queued",
                 15, "released cell returns to queued", interval=0.5)
        after_done = start_worker("after_done", 82, "linux", AFTER_DONE_PORT, max_concurrent="1")
        workers.append(("after_done", after_done, 82, AFTER_DONE_PORT))
        try:
            wait_for(lambda: cell_row("batch_detail_done")["status"] == "complete",
                     120, "released cell completed by another worker", interval=1.0)
            r = cell_row("batch_detail_done")
            assert r["result"]["category"] == "success"
            art = r["result"]["artifacts"][0]
            code, data, _ = req("GET", f"/desktop/artifact/{art['artifact_id']}", raw=True)
            assert data == b"release-me\n", data
            ok.append("/worker/done releases claim; another worker completes it")
            print("  PASS  /worker/done release -> completed by another worker")
        finally:
            after_done.terminate()
            try:
                after_done.wait(timeout=20)
            except Exception:
                after_done.kill()
            retire(82, f"http://127.0.0.1:{AFTER_DONE_PORT}")
    except Exception as e:
        fail.append(("/worker/done release", e))
        print(f"  FAIL  /worker/done: {e}")
    retire(81, f"http://127.0.0.1:{DONE_PORT}")
    try:
        req("GET", "/desktop/batch/batch_detail_done", query="consume=true")
    except Exception:
        pass

    # ---------- 11. consume -> complete; double consume -> 200 within window ----------
    print("11. consume -> complete; double consume -> 200 within window")
    try:
        fin = req("GET", "/desktop/batch/batch_detail_surge", query="consume=true")
        assert fin["status"] == "complete" and fin["remaining"] == 0, fin
        fin2 = req("GET", "/desktop/batch/batch_detail_surge", query="consume=true")
        assert fin2["status"] == "complete" and fin2["remaining"] == 0, fin2
        ok.append("consume -> complete; double consume -> 200 (kept for the post-consumption window)")
        print("  PASS  consume -> complete; double consume -> 200 within window")
    except Exception as e:
        fail.append(("consume semantics", e))
        print(f"  FAIL  consume: {e}")

    # ---------- 12. RAM-only debug endpoint ----------
    print("12. RAM-only debug endpoint: auth + read + purge")
    try:
        try:
            req("GET", "/desktop/debug", key="agent-key")
            raise AssertionError("agent key must NOT read the debug ring")
        except urllib.error.HTTPError as e:
            assert e.code == 401, e.code
        dbg = req("GET", "/desktop/debug?limit=500", key="runner-key")
        assert isinstance(dbg.get("events"), list), dbg
        assert dbg.get("ttl_seconds") == 600.0, dbg
        assert len(dbg["events"]) >= 1, "expected prior activity in the RAM ring"
        assert all("ts" not in e for e in dbg["events"]), "raw ts must not leak; age_s only"
        assert not any("trycloudflare" in json.dumps(e) or "Bearer" in json.dumps(e)
                       for e in dbg["events"]), "URL hosts/credentials must never appear"
        cl = req("DELETE", "/desktop/debug", key="runner-key")
        assert cl.get("cleared") is True, cl
        dbg2 = req("GET", "/desktop/debug", key="runner-key")
        assert dbg2.get("count") == 0, dbg2
        ok.append("debug ring: agent 401, runner-key read (no ts/hosts/secrets), DELETE purges")
        print("  PASS  debug ring: auth + read + purge")
    except Exception as e:
        fail.append(("debug endpoint", e))
        print(f"  FAIL  debug endpoint: {e}")

    # ---------- 13. teardown ----------
    print("13. teardown")
    for name, w, wid, port in workers:
        try:
            w.terminate()
        except Exception:
            pass
    for name, w, wid, port in workers:
        try:
            w.wait(timeout=10)
        except Exception:
            try:
                w.kill()
            except Exception:
                pass
    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        pass

    print()
    print(f"DETAILED TOTAL: {len(ok)} passed, {len(fail)} failed")
    return 1 if fail else 0

if __name__ == "__main__":
    sys.exit(main())
