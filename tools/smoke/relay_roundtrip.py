#!/usr/bin/env python3
"""Live agent→relay→macOS→agent round-trip smoke.

Waits for a macOS worker to register on the relay, submits a custom example
batch, polls for the verdict, downloads the artifact, verifies it, consumes
the batch. Every line is printed with a timestamp so CI can tee this into a
committed log file under control/roundtrip/results/.

Exit code 0 = PASS, 1 = FAIL. Never prints values stored in secrets or
variables — only set/unset-style booleans, statuses and hashes.
"""
from runtime_cells import runtime_cells
from pathlib import Path
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

base = (os.environ.get("RELAY_URL") or "").rstrip("/")
key = os.environ.get("AGENT_API_KEY") or ""
WORKER_PLATFORM = os.environ.get("SMOKE_WORKER_PLATFORM", "macos")
WORKER_WAIT = int(os.environ.get("SMOKE_WORKER_WAIT_SECONDS", "660"))
BATCH_DEADLINE = int(os.environ.get("SMOKE_BATCH_DEADLINE_SECONDS", "420"))


def log(msg):
    print(f"[smoke {time.strftime('%H:%M:%S')}] {msg}", flush=True)


missing = [n for n, v in (("RELAY_URL", base), ("AGENT_API_KEY", key)) if not v]
if missing:
    log("FAIL — missing configuration: " + ", ".join(missing))
    log("Set them in repo Settings → Secrets and variables → Actions "
        "(RELAY_URL may be a variable or a secret).")
    sys.exit(1)
_has_prefix = urllib.parse.urlparse(base).path not in ("", "/")
log(f"RELAY_URL set: {'yes' if base else 'NO'}; mount prefix present: {'yes' if _has_prefix else 'NO'}")
if not _has_prefix:
    log("WARN — RELAY_URL has no path; the relay mounts its API under /dataset_verification "
        "(expected something like https://<space>.hf.space/dataset_verification)")


def req(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method)
    r.add_header("Authorization", f"Bearer {key}")
    if data is not None:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        hint = ""
        if e.code == 404 and urllib.parse.urlparse(base).path in ("", "/"):
            hint = " — RELAY_URL is missing the mount prefix (expected something like https://<space>.hf.space/dataset_verification)"
        log(f"HTTP {e.code} on {method} {path}{hint}")
        raise SystemExit(1)
    except urllib.error.URLError:
        log(f"NETWORK error on {method} {path}")
        raise SystemExit(1)


# ---- 1) wait for the worker to register (and be responsive) ----
PLATFORM_ALIASES = {
    "linux": ("linux",),
    "windows": ("windows", "win32", "win"),
    "macos": ("macos", "darwin", "osx", "macosx"),
}


def _platform_of(w):
    env = w.get("environment")
    if isinstance(env, dict) and env.get("platform"):
        return str(env["platform"]).lower()
    return str(w.get("platform") or "").lower()

def _status_of(w):
    return str(w.get("status") or "online").lower()

def _safe_worker(w):
    env = w.get("environment") if isinstance(w.get("environment"), dict) else {}
    return {"worker_id": w.get("worker_id"), "status": _status_of(w),
            "platform": _platform_of(w), "os_version": env.get("os_version"),
            "runtimes": env.get("runtimes"),
            "registered_at": w.get("registered_at"), "last_seen_at": w.get("last_seen_at"),
            "last_heartbeat_at": w.get("last_heartbeat_at"),
            "last_heartbeat_ok_at": w.get("last_heartbeat_ok_at"),
            "last_heartbeat_ok": w.get("last_heartbeat_ok"),
            "heartbeat_failures": w.get("heartbeat_failures", 0)}

log(f"waiting up to {WORKER_WAIT}s for an online {WORKER_PLATFORM} worker…")
deadline = time.time() + WORKER_WAIT
worker = None
while time.time() < deadline:
    _code, payload = req("GET", "/desktop/status")
    d = json.loads(payload)
    workers = d.get("workers") or []
    aliases = PLATFORM_ALIASES.get(WORKER_PLATFORM, (WORKER_PLATFORM,))
    matched = [w for w in workers
               if _platform_of(w) in aliases
               and _status_of(w) in ("idle", "busy", "online")]
    log(f"workers online={len(workers)} {WORKER_PLATFORM}={len(matched)}")
    if workers:  # print the (redacted) worker structs — runtime metadata, never config values
        log("worker structs: " + json.dumps([_safe_worker(w) for w in workers]))
    if matched:
        worker = matched[0]
        log(f"worker registered: id={worker.get('worker_id')} status={_status_of(worker)} "
            f"platform={_platform_of(worker)}")
        break
    time.sleep(10)
if worker is None:
    log(f"FAIL — no online {WORKER_PLATFORM} worker registered before timeout")
    sys.exit(1)

# ---- 2) submit the custom example ----
ts = int(time.time())
EXPECTED_SYSTEM = {"linux": "Linux", "windows": "Windows", "macos": "Darwin"}
expected_system = EXPECTED_SYSTEM.get(WORKER_PLATFORM, WORKER_PLATFORM.capitalize())
marker = f"{WORKER_PLATFORM}-smoke-ok"
job = {
    "job_id": f"smoke_{WORKER_PLATFORM}_{ts}",
    "platform": WORKER_PLATFORM,
    "runtime": "python-3.12",
    "files": {"main.py": (
        "import platform, pathlib\n"
        "print('uname', platform.system(), platform.machine())\n"
        f"assert platform.system() == '{expected_system}', 'expected {expected_system}'\n"
        "pathlib.Path('outputs').mkdir(exist_ok=True)\n"
        f"pathlib.Path('outputs/arch.txt').write_text('{marker} ' + platform.machine())\n"
        f"print('marker {marker}')\n")},
    "entry_point": "python main.py",
    "timeout": 300,
}
prefix = job["job_id"]
job.update(env_group=prefix, group_order=2, steps=[dict(name="test", order=2, entry_point="python main.py",
               dependencies=["idna==3.10"], observe_network=True),
               dict(name="prepare", observe_network=True, order=1, entry_point="python prepare.py")])
job["files"]["prepare.py"] = "from pathlib import Path\nPath('prepared').touch()"
job["files"]["main.py"] = "import idna, pathlib, urllib.request\nassert pathlib.Path('prepared').exists()\nport=pathlib.Path('port').read_text()\nassert urllib.request.urlopen('http://127.0.0.1:'+port+'/fixture.txt', timeout=5).read()==b'fixture'\n" + job["files"]["main.py"]
service = dict(platform=WORKER_PLATFORM,runtime="python-3.12",job_id=prefix+"_app",env_group=prefix,group_order=1,
               files={"fixture.txt":"fixture", "serve.py":"from http.server import SimpleHTTPRequestHandler\nfrom socketserver import TCPServer\nfrom pathlib import Path\ns=TCPServer(('127.0.0.1',0),SimpleHTTPRequestHandler)\nPath('port').write_text(str(s.server_address[1]))\ns.serve_forever()"},
               steps=[dict(name="serve",entry_point="python serve.py",service_ready_file="port",observe_network=True,timeout=90)])
canaries = [] if os.environ.get("SMOKE_SCOPE") == "service-only" else runtime_cells(WORKER_PLATFORM,prefix)
if canaries:
    job_probe = next(c for c in canaries if c['runtime'] == 'python-3.12')
    job_probe.update(observe_network=True, dependencies=['idna==3.10'])
    service['files']['index.html'] = '<!doctype html><title>Fixture</title><h1>Ready</h1>'
    job['files']['screenshot.py'] = Path(__file__).with_name('screenshot_fixture.py').read_text()
    job['steps'].append(dict(name='screenshot', order=3, entry_point='python screenshot.py', timeout=120))
    advertised = set((worker.get('environment') or {}).get('runtimes') or [])
    if advertised != {c['runtime'] for c in canaries}:
        raise SystemExit('runtime probe inventory differs from registered worker tags')
batch_id = f"batch_{prefix}"
code, payload = req("POST", "/desktop/batch", {"batch_id": batch_id, "jobs": [job, service, *canaries]})
log(f"submit: {code}")
if code != 200:
    log(f"FAIL — unexpected submit status {code}")
    sys.exit(1)
log(f"batch submitted: {batch_id}")

# ---- 3) poll for the verdict ----
deadline = time.time() + BATCH_DEADLINE
while time.time() < deadline:
    _code, payload = req("GET", f"/desktop/batch/{batch_id}")
    d = json.loads(payload)
    if d["status"] == "complete":
        rows = d["results"]
        for row in rows:
            result = row.get('result') or {}
            if result.get('category') != 'success':
                failed = [s for s in result.get('steps', []) if s.get('exit_code')]
                diagnostics = [signature for signature in ('LNK1104','LNK1181','link.exe','no such module',
                               'unable to load standard library','could not find','not found','not recognized',
                               'unable to execute','rustup could not choose','ModuleNotFoundError','PermissionError','LNK4044','LNK2019','LNK1120','fatal error','cannot open','ENOENT','npm error','Cannot find module','not a valid Win32','kernel32.lib','libcmt.lib','MSVCRT.lib','link: extra operand','unexpected argument','unable to execute command','input line is too long',"'node' is not recognized", "'cmd' is not recognized", "'npm' is not recognized", "'node.exe' is not recognized",'esbuild/install.js','node install.js','postinstall','Could not find or load main class')
                               if any(signature.lower() in st.get('stderr','').lower() for st in failed)]
                # Only fixed canary identifiers and failure classes, never process output.
                print(f"::error::probe={row['job_id']} reason={result.get('failure_reason')} "
                      f"failed={[(s['name'], s['category'], s['exit_code']) for s in failed]} classes={diagnostics}", flush=True)
            log(f"runtime={row['runtime']} category={(row.get('result') or {}).get('category')}")
        cell = next(row for row in rows if row['cell'].startswith('group/'))
        r0 = cell.get("result") or {}
        steps = r0.get("steps") or []
        log(f"cell: {cell['job_id']}")
        log(f"category: {r0.get('category')}")
        arts = r0.get("artifacts") or []
        log(f"artifact count: {len(arts)}")
        screenshot_ok = not canaries
        artifact_ok = False
        for a in arts:
            acode, adata = req("GET", f"/desktop/artifact/{a['artifact_id']}")

            digest = hashlib.sha256(adata).hexdigest()
            sha_ok = (digest == a.get("sha256"))
            log(f"artifact {a.get('path')}: http={acode} bytes={len(adata)} "
                f"sha256={digest} relay-sha256-match={sha_ok}")
            if a.get("path") == "outputs/arch.txt" and adata.startswith(marker.encode()) and sha_ok:
                artifact_ok = True
            if a.get("path") == "outputs/page.png" and adata.startswith(b"\x89PNG\r\n\x1a\n") and sha_ok:
                screenshot_ok = True
        ok = (artifact_ok and screenshot_ok and [s.get("example") for s in steps] == [service["job_id"],prefix,prefix] + ([prefix] if canaries else [])
              and len(rows) == 1 + len(canaries) and all((r.get("result") or {}).get("category") == "success" for r in rows))
        if ok:
            active = {r['phase']: r for r in steps[2].get('network_report', [])}
            quiet = steps[1].get('network_report', [])
            service_records = steps[0].get('network_report', [])
            ok = (set(active) == {'install','execute'} and
                  all(r['status']=='observed' and r['http_send'] for r in active.values()) and
                  len(quiet)==1 and quiet[0]['status']=='not_observed' and quiet[0]['hook_loaded'] and
                  len(service_records)==1 and service_records[0]['phase']=='service' and service_records[0]['elapsed_ms']>0)
            if not ok: print('::error::phase attribution canary failed',flush=True)
        if ok and canaries:
            probe = next(r['result'] for r in rows if r['job_id'].split('#')[0] == job_probe['job_id'])
            installs = probe.get('install_network_report', [])
            assert any(r['phase']=='job_install' and r['status']=='observed' for r in installs)
            assert probe['steps'][0]['network_report'][0]['status']=='not_observed'
            counts = steps[2].get("connect_syscalls", {})
            if WORKER_PLATFORM == "linux":
                ok = (counts.get("execute") or 0) > 0 and isinstance(counts.get("install"), int)
            else:
                ok = counts == {"install": None, "execute": None}
        req("GET", f"/desktop/batch/{batch_id}?consume=true")
        log("batch consumed")
        if not ok:
            log(f"FAIL — verdict not clean success (category={r0.get('category')})")
            sys.exit(1)
        log("smoke verdict: PASS")
        sys.exit(0)
    log(f"pending — remaining={d.get('remaining')} job_count={d.get('job_count')} "
        f"cell_status={(d.get('results') or [{}])[0].get('status')}")
    time.sleep(10)

log(f"FAIL — timed out waiting for {batch_id}")
sys.exit(1)
