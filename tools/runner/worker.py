#!/usr/bin/env python3
"""Archx runner v4 — Cloudflare quick-tunnel PUSH worker.

The runner DIALS OUT only. On start it opens one local intake server PER tunnel
(127.0.0.1:RUNNER_PORT, +1, ...) and one cloudflared quick tunnel per intake
(no Cloudflare account, no secrets), each yielding a public
https://<random>.trycloudflare.com URL. The runner registers those URLs with the
relay; the relay PUSHES jobs to the first reachable tunnel and fails over to the
next. In "hybrid" mode (default) a gentle pull backstop (default 60 s) also drains
cells if every tunnel is unreachable.

Env:
  RELAY_URL               e.g. https://<space>.hf.space/dataset_verification
  RUNNER_API_KEY          shared secret (Space secret RUNNER_API_KEY); also gates the
                          runner's own /job and /shutdown intake
  RUNNER_ID               int — fixed ranges: linux 1-20, macos 21-40, windows 41-50.
                           The relay rejects any id outside these ranges or an id
                           paired with the wrong OS.
  RUNNER_OS               linux | windows | macos
  GITHUB_RUN_ID           set by Actions; otherwise a random suffix is used
  RUNNER_LIFETIME_SECONDS default 21000 (5h50m < 6h GitHub hard limit; self-drains before kill)
  RUNTIME_TAGS            informational; runner attempts what it can, reports
                          not_applicable for unsupported cells
  MAX_CONCURRENT_JOBS     default 4 (the GitHub workflows pass 15)
  BASE_VENV_DIR           base venvs to copy per job (linux/macos: /opt/venvs).
                           Each runner pre-builds >=5 disposable base environments
                           (python 3.10..3.14); every cell gets its own recreatable
                           copy. Steps of a cell share ONE environment; files that
                           need different environments belong in different cells.
                           Dependencies (`dependencies: [...]`) are installed per cell:
                           pip (python), npm (node), go get (go), cargo add (rust);
                           java/dotnet/swift/kotlin resolve through the project's
                           build file (pom.xml / build.gradle / *.csproj / Package.swift).
  RUNNER_PORT             local intake port (default 8788)
  CLOUDFLARED_BIN         path/name of the cloudflared binary (default "cloudflared")
  RUNNER_LOCAL_URL        DEV ONLY: skip cloudflared and register this URL directly
                          (for local integration tests where runner and relay
                          share a host). Never set this in CI.
  RUNNER_MODE             "hybrid" (default): tunnel push PRIMARY + a gentle pull
                          backstop. "pull": no tunnels, polls {RELAY_URL}/worker/next
                          only. "push": tunnels only, no backstop.
  RUNNER_TUNNELS          push tunnels to open (default 2, max 5). EACH tunnel gets
                          its OWN intake port (RUNNER_PORT, RUNNER_PORT+1, ...) —
                          never two tunnels on one port. The relay fails over
                          across them in order
  RUNNER_POLL_SECONDS     pull backstop interval (default 60 — deliberately gentle;
                          do NOT set this to 2: HF may flag the Space for bot traffic)

Security: the intake server binds 127.0.0.1; the public surface is the Cloudflare
edge + TLS. Every request to /job and /shutdown requires the RUNNER_API_KEY bearer,
so an attacker who stumbles on the random tunnel URL still cannot execute anything.
The child process gets a scrubbed env (no RELAY_*). Job content is never printed to
logs. Artifacts under outputs/ are uploaded to the relay for the agent to fetch
(digest verified by the agent).
"""
import base64
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RELAY_URL = os.environ.get("RELAY_URL", "").rstrip("/")
RUNNER_API_KEY = os.environ.get("RUNNER_API_KEY", "")
RUNNER_ID = int(os.environ.get("RUNNER_ID", "1"))
# GitHub-hosted runners export a built-in RUNNER_OS ("Linux" / "Windows" /
# "macOS") which can reach this process instead of the workflow's lowercase
# value. Normalize once here so registration always uses the same
# lowercase tag the relay and the smoke tests expect.
RUNNER_OS = os.environ.get("RUNNER_OS", sys.platform).strip().lower()
if RUNNER_OS.startswith("darwin"):
    RUNNER_OS = "macos"
RUNNER_PORT = int(os.environ.get("RUNNER_PORT", "8788"))
CLOUDFLARED_BIN = os.environ.get("CLOUDFLARED_BIN", "cloudflared")
RUNNER_MODE = os.environ.get("RUNNER_MODE", "hybrid").lower()   # hybrid | pull | push
RUNNER_TUNNELS = max(1, min(5, int(os.environ.get("RUNNER_TUNNELS", "2"))))
RUNNER_POLL_SECONDS = float(os.environ.get("RUNNER_POLL_SECONDS", "60"))
RUNNER_LOCAL_URL = os.environ.get("RUNNER_LOCAL_URL", "").rstrip("/")   # dev escape hatch
LIFETIME = int(os.environ.get("RUNNER_LIFETIME_SECONDS", "21000"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT_JOBS", "4"))
BASE_VENV_DIR = Path(os.environ.get("BASE_VENV_DIR", "/opt/venvs"))
DRAIN_GRACE_SECONDS = int(os.environ.get("DRAIN_GRACE_SECONDS", "900"))
# GitHub bills wall-clock, so an idle waiting runner is pure cost: exit when nothing
# has been pushed for this long (queue empty, nothing in flight).
IDLE_TIMEOUT = int(os.environ.get("RUNNER_IDLE_TIMEOUT_SECONDS", "900"))
OUT_CAP = 256 * 1024
FS_INLINE_CAP = 256 * 1024
FS_MAX_FILES = 200

# set in main() once the public URL is known
RUNNER_URL = ""
_draining = threading.Event()      # /shutdown received (superseded) or SIGTERM/SIGINT
_shutdown_flag = threading.Event() # lifetime reached / idle-exit
_activity_lock = threading.Lock()
_inflight = 0
_last_activity = time.time()

def log(msg):
    print(f"[runner {RUNNER_ID} {RUNNER_OS}] {msg}", flush=True)

def relay(method, path, body=None, query="", raw=None, timeout=60):
    t0 = time.time()
    q = urllib.parse.quote
    if query:
        query = "&".join(f"{k}={q(v, safe='')}" for k, v in
                         ((p.split("=", 1) for p in query.split("&") if p)))
    url = f"{RELAY_URL}{path}{('?' + query) if query else ''}"
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    size = f" bytes={len(data)}" if data else ""
    def _trace(outcome):
        # no bodies, no headers, no query values — path + outcome only
        log(f"trace -> {method} {path} :: {outcome} ({time.time()-t0:.2f}s){size}")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {RUNNER_API_KEY}")
    if raw is None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = r.read()
            _trace(r.status)
            try:
                return json.loads(payload.decode())
            except Exception:
                return {"raw": payload}
    except urllib.error.HTTPError as e:
        _trace(f"HTTP {e.code}")
        raise
    except Exception as e:
        _trace(e.__class__.__name__)
        raise

# ---------------- job execution (unchanged semantics) ----------------

def child_env(workdir=None):
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
    if RUNNER_OS == "windows":
        for k in ("SYSTEMROOT", "COMSPEC", "USERPROFILE", "TEMP", "TMP", "PATHEXT", "SDKROOT", "DEVELOPER_DIR", "LOCALAPPDATA", "APPDATA", "ProgramFiles", "ProgramFiles(x86)",
                  "ProgramW6432", "ProgramData", "SystemDrive", "INCLUDE", "LIB", "LIBPATH",
                  "VCToolsInstallDir", "VCINSTALLDIR", "VSINSTALLDIR", "WindowsSdkDir",
                  "WindowsSDKVersion", "UniversalCRTSdkDir", "UCRTVersion", "JAVA_HOME",
                  "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "CARGO_HOME"):
            if k in os.environ:
                env[k] = os.environ[k]
    if RUNNER_OS == "windows" and env.get("VCToolsInstallDir"):
        # MSYS also ships a link.exe (a filesystem utility, not the MSVC linker).
        # rustc invokes the linker from the child PATH, not from the setup shell.
        msvc = Path(env["VCToolsInstallDir"]) / "bin" / "Hostx64" / "x64"
        if (msvc / "link.exe").is_file():
            env["PATH"] = str(msvc) + os.pathsep + env["PATH"]
    if RUNNER_OS == "windows":
        # setup actions and VsDevCmd prepend overlapping PATHs. cmd.exe drops
        # oversized environment values, breaking npm lifecycle scripts.
        paths = {}
        for part in env["PATH"].split(os.pathsep):
            part = part.strip('"')
            if part and os.path.isdir(part):
                paths.setdefault(os.path.normcase(os.path.normpath(part)), part)
        env["PATH"] = os.pathsep.join(paths.values())
    if workdir is not None:
        env.update(GEM_HOME=str(workdir / ".gems"), GEM_PATH=str(workdir / ".gems"),
                   COMPOSER_HOME=str(workdir / ".composer"))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env  # no RELAY_* by design

def make_venv(workdir: Path, runtime: str):
    venv = workdir / "venv"
    tag = runtime.replace("python-", "venv-")
    base = BASE_VENV_DIR / tag
    if base.is_dir():
        if RUNNER_OS == "windows":
            subprocess.run(["cmd", "/c", "robocopy", str(base), str(venv), "/MIR", "/NJH"],
                           capture_output=True, check=False)
        else:
            shutil.copytree(base, venv, symlinks=True)
        return venv
    try:
        subprocess.run([sys.executable, "-m", "venv", "--copies", str(venv)],
                       check=True, capture_output=True, timeout=300)
        return venv
    except Exception:
        return None

def venv_python(venv: Path) -> Path:
    return venv / "Scripts" / "python.exe" if RUNNER_OS == "windows" else venv / "bin" / "python"

def truncate(b):
    if b is None:
        return ""
    return b[:OUT_CAP].decode(errors="replace") + ("\n[truncated]" if len(b) > OUT_CAP else "")

def manifest(root: Path):
    m = {}
    for p in root.rglob("*"):
        if p.is_file() and "venv" not in p.parts and "outputs" not in p.parts:
            try:
                m[p.relative_to(root).as_posix()] = (p.stat().st_mtime_ns, p.stat().st_size)
            except OSError:
                pass
    return m

def filesystem_state(root: Path, before: dict):
    state = {}
    for p in root.rglob("*"):
        if not p.is_file() or "venv" in p.parts:
            continue
        rel = p.relative_to(root).as_posix()
        key = (p.stat().st_mtime_ns, p.stat().st_size)
        if before.get(rel) == key:
            continue
        blob = p.read_bytes()
        if len(blob) <= FS_INLINE_CAP:
            state[rel] = "b64:" + base64.b64encode(blob).decode()
        else:
            state[rel] = "sha256:" + hashlib.sha256(blob).hexdigest()
        if len(state) >= FS_MAX_FILES:
            state["_truncated"] = "sha256:cap"
            break
    return state

def upload_artifacts(workdir: Path, job):
    outdir = workdir / "outputs"
    refs = []
    if not outdir.is_dir():
        return refs
    for p in sorted(outdir.rglob("*")):
        if not p.is_file():
            continue
        data = p.read_bytes()
        ext = p.suffix.lower()
        kind = ("image" if ext in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".png", ".svg", ".bmp"}
                else "audio" if ext in {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus"}
                else "file")
        try:
            meta = relay("POST", "/worker/artifact", raw=data,
                         query=f"job_id={job['job_id']}&batch_id={job.get('batch_id', '')}"
                               f"&path={p.relative_to(workdir).as_posix()}&kind={kind}",
                         timeout=300)
        except Exception as e:
            log(f"artifact upload failed for {job.get('job_id')}: {e.__class__.__name__}")
            continue
        refs.append({"artifact_id": meta["artifact_id"], "path": meta["path"], "kind": meta["kind"],
                     "content_type": meta["content_type"], "size": meta["size"],
                     "sha256": meta["sha256"]})
    return refs

def install_deps(deps, runtime, workdir, venv, run=subprocess.run):
    """Install user-supplied libraries inside the cell. Returns (ok, note).

    pip (python) / npm (node) / go get (go) / cargo add (rust). java, dotnet,
    swift and kotlin resolve dependencies through the project's build file with
    network access; there is no unambiguous one-line installer for them, so we
    return ok with a note rather than silently dropping or hard-failing.
    """
    if not deps:
        return True, ""
    if os.name == "nt":
        invoke = run
        def run(argv, **kwargs):
            return invoke([shutil.which(argv[0]) or argv[0], *argv[1:]], **kwargs)
    if any(not dep.strip() or dep.startswith("-") for dep in deps):
        return False, "expected dependency names, not installer flags"
    try:
        if runtime.startswith(("ruby", "php")):
            argv = (["gem", "install", "--no-document", *deps] if runtime.startswith("ruby")
                    else ["composer", "require", "--no-interaction", *deps])
            r = run(argv, cwd=workdir, env=child_env(workdir), capture_output=True, timeout=600)
            return r.returncode == 0, truncate(r.stderr)
        if "python" in runtime:
            if venv is None:
                return False, "venv unavailable"
            r = run([str(venv_python(venv)), "-m", "pip", "install", "-q", *deps], cwd=workdir,
                               env=child_env(workdir), capture_output=True, timeout=600)
            return (r.returncode == 0), truncate(r.stderr)
        if runtime.startswith("node"):
            npm_env = child_env(workdir)
            npm = ["npm"]
            if os.name == "nt":
                # Invoke the actual CLI with argv; npm.cmd adds a cmd.exe quoting layer.
                node = shutil.which("node.exe")
                if not node:
                    return False, "Node executable unavailable"
                npm = [node, str(Path(node).parent / "node_modules/npm/bin/npm-cli.js")]
                # npm prepends node_modules/.bin to PATH for child scripts. Keep
                # node, git, Windows tools and native build tools discoverable
                # without carrying every unrelated hosted SDK into cmd.exe.
                tools = ("node.exe", "git.exe", "python.exe", "cl.exe", "msbuild.exe", "cmake.exe", "gcc.exe", "cmd.exe", "powershell.exe")
                dirs = [str(Path(p).parent) for name in tools if (p := shutil.which(name, path=npm_env["PATH"]))]
                npm_env["PATH"] = os.pathsep.join(dict.fromkeys(dirs))
            if not (workdir / "package.json").exists():
                run([*npm, "init", "-y"], cwd=workdir,
                               env=npm_env, capture_output=True, timeout=120)
            r = run([*npm, "install", "--no-fund", "--no-audit", "--no-save", *deps],
                               cwd=workdir, env=npm_env, capture_output=True, timeout=600)
            return (r.returncode == 0), truncate(r.stderr)
        if runtime.startswith("go"):
            if not (workdir / "go.mod").exists():
                run(["go", "mod", "init", "archxcell"], cwd=workdir,
                               env=child_env(workdir), capture_output=True, timeout=120)
            r = run(["go", "get", *deps], cwd=workdir,
                               env=child_env(workdir), capture_output=True, timeout=600)
            return (r.returncode == 0), truncate(r.stderr)
        if runtime.startswith("rust"):
            if not (workdir / "Cargo.toml").exists():
                run(["cargo", "init", "--bin", "--name", "cell"], cwd=workdir,
                               env=child_env(workdir), capture_output=True, timeout=120)
            r = run(["cargo", "add", *deps], cwd=workdir,
                               env=child_env(workdir), capture_output=True, timeout=600)
            return (r.returncode == 0), truncate(r.stderr)
        return False, (f"declare dependencies for {runtime} resolve through the project's "
                      f"build file (pom.xml / build.gradle / *.csproj / Package.swift)")
    except OSError as e:
        return False, f"dependency installer unavailable: {type(e).__name__}"
    except subprocess.TimeoutExpired:
        return False, "dependency install timed out (600s)"


def run_step(step, workdir, venv, runtime, job, services):
    # Aggregate syscalls from this command and its children only. Never record
    # socket addresses or payloads, or inspect another concurrent cell.
    observations = {}
    reports = []
    enabled = job.get("observe_network") or step.get("observe_network")
    def phase(name):
        def run(argv, **kwargs):
            if not enabled:
                return subprocess.run(argv, **kwargs)
            from network_observation import observed_run
            observations.setdefault(name, None)
            if RUNNER_OS != "linux" or not shutil.which("strace"):
                return observed_run(reports, name, argv, **kwargs)
            with tempfile.TemporaryFile(mode="w+b") as summary:
                try:
                    return observed_run(reports, name, ["strace", "-f", "-c", "-e", "trace=connect",
                                           "-o", f"/proc/self/fd/{summary.fileno()}", "--", *argv],
                                          pass_fds=(summary.fileno(),), **kwargs)
                finally:
                    summary.seek(0)
                    lines = summary.read().decode(errors="replace").splitlines()
                    for line in lines:
                        fields = line.split()
                        if fields and fields[-1] == "total":
                            observations[name] = (observations[name] or 0) + int(fields[3])
        return run
    out = _run_step(step, workdir, venv, runtime, job, phase, services, reports)
    if enabled:
        out["network_report"] = reports
        out["connect_syscalls"] = observations
    return out


def _run_step(step, workdir, venv, runtime, job, phase, services, service_reports):
    argv = shlex.split(step["entry_point"], posix=(RUNNER_OS != "windows"))
    if venv and argv and os.path.basename(argv[0]) in ("python", "python3"):
        argv[0] = str(venv_python(venv))
    if RUNNER_OS == "windows" and argv and Path(argv[0]).stem.lower() == "rustc":
        linker = shutil.which("link.exe", path=child_env(workdir)["PATH"])
        if linker and os.environ.get("VCToolsInstallDir"):
            argv.extend(["-C", f"linker={linker}"])
    if argv and argv[0].startswith("./"):
        argv[0] = str(workdir / argv[0])
    elif os.name == "nt" and argv and argv[0].lower() in {"kotlinc", "kotlinc.bat"}:
        launcher = shutil.which("kotlinc.bat")
        if launcher:
            home = Path(launcher).parent.parent
            argv = ["java", f"-Dkotlin.home={home}", "-cp", str(home / "lib/kotlin-compiler.jar"),
                    "org.jetbrains.kotlin.cli.jvm.K2JVMCompiler", *argv[1:]]
    elif argv and os.name == "nt":
        # CreateProcess only adds .exe; resolve PATHEXT for e.g. kotlinc.bat.
        argv[0] = shutil.which(argv[0]) or argv[0]
    deps = step.get("dependencies") or []
    dep_note = ""
    if deps:
        ok, note = install_deps(deps, runtime, workdir, venv, phase("install"))
        if not ok:
            out = {"name": step["name"], "stdout": "", "stderr": note,
                   "exit_code": 1, "timed_out": False, "category": "dependency_install_failed"}
            if step.get("example"):
                out["example"] = step["example"]
            return out
        dep_note = note + ("\n" if note else "")
    try:
        if step.get("service_ready_file"):
            ready = (workdir / step["service_ready_file"]).resolve()
            if not ready.is_relative_to(workdir) or ready.exists():
                raise ValueError("service readiness marker must be new and cell-local")
            service_env = child_env(workdir)
            obs = None
            if job.get("observe_network") or step.get("observe_network"):
                from network_observation import Observation
                obs = Observation("service")
                service_env = obs.environment(service_env)
                services.callback(obs.close)
                service_reports.append(obs.report)
            proc = subprocess.Popen(argv, cwd=workdir, env=service_env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=os.name != "nt")
            services.processes.append(proc)
            if obs:
                obs.watch(proc)
            deadline = time.monotonic() + float(step.get("timeout", 60))
            while proc.poll() is None and not ready.is_file():
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, step.get("timeout", 60))
                time.sleep(.05)
            ok = ready.is_file() and proc.poll() is None
            return {"name": step["name"], "stdout": "", "stderr": dep_note,
                    "exit_code": 0 if ok else 1, "timed_out": False,
                    "category": "success" if ok else "checker_error",
                    **({"example": step["example"]} if step.get("example") else {})}
        r = phase("execute")(argv, cwd=workdir, capture_output=True,
                           timeout=float(step.get("timeout", job.get("timeout", 60))),
                           env=child_env(workdir),
                           input=((step.get("stdin", job.get("stdin"))) or "").encode() or None)
        out = {"name": step["name"], "stdout": truncate(r.stdout),
               "stderr": dep_note + truncate(r.stderr),
               "exit_code": r.returncode, "timed_out": False,
               "category": "success" if r.returncode == 0 else "checker_error"}
        if step.get("example"):
            out["example"] = step["example"]
        return out
    except subprocess.TimeoutExpired as e:
        out = {"name": step["name"], "stdout": truncate(e.stdout), "stderr": truncate(e.stderr),
               "exit_code": 124, "timed_out": True, "category": "timeout"}
        if step.get("example"):
            out["example"] = step["example"]
        return out

def execute_cell(job):
    runtime = job.get("runtime", "python-3.12")
    from contextlib import ExitStack
    services = ExitStack()
    services.processes = []
    install_reports = []
    workdir = Path(tempfile.mkdtemp(prefix="archxcell_")).resolve()
    try:
        for rel, content in (job.get("files") or {}).items():
            if rel.startswith("/") or ".." in Path(rel).parts:
                return {"job_id": job["job_id"], "exit_code": 1, "timed_out": False,
                        "category": "checker_error", "steps": [], "filesystem_state": None,
                        "artifacts": [], "failure_reason": "unsafe path in files"}
            dest = workdir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content)

        venv = make_venv(workdir, runtime) if runtime.startswith("python-") else None
        if job.get("dependencies"):
            install_run = subprocess.run
            if job.get("observe_network"):
                from functools import partial
                from network_observation import observed_run
                install_run = partial(observed_run, install_reports, "job_install")
            ok, note = install_deps(job["dependencies"], runtime, workdir, venv, install_run)
            if not ok:
                step_res = {"name": "install", "stdout": "", "stderr": note,
                            "exit_code": 1, "timed_out": False,
                            "category": "dependency_install_failed"}
            else:
                step_res = None
            if step_res is not None:
                return {"job_id": job["job_id"], "exit_code": 1, "timed_out": False,
                        "category": "dependency_install_failed", "steps": [step_res], "install_network_report": install_reports,
                        "filesystem_state": None, "artifacts": [],
                        "failure_reason": "job-level dependency install failed"}

        before = manifest(workdir)
        steps = job.get("steps")
        if not steps:
            steps = [{"name": "run", "entry_point": job.get("entry_point"),
                      "timeout": job.get("timeout", 60), "dependencies": []}]
        results, final = [], "success"
        for step in steps:
            if not step.get("entry_point"):
                continue
            r = run_step(step, workdir, venv, runtime, job, services)
            results.append(r)
            if r["category"] != "success":
                final = r["category"]
                if job.get("stop_on_failure", True):
                    break
        artifacts = upload_artifacts(workdir, job)
        fs = filesystem_state(workdir, before)
        exit_code = next((r["exit_code"] for r in results if r["exit_code"]), 0 if results else 1)
        return {"job_id": job["job_id"], "exit_code": exit_code,
                "timed_out": any(r.get("timed_out") for r in results),
                "category": final, "steps": results, "install_network_report": install_reports,
                "filesystem_state": fs, "artifacts": artifacts,
                "failure_reason": None}
    except Exception as e:
        return {"job_id": job["job_id"], "exit_code": 1, "timed_out": False,
                "category": "infra_failure", "steps": [], "filesystem_state": None,
                "artifacts": [], "failure_reason": e.__class__.__name__}
    finally:
        for proc in reversed(services.processes):
            try:
                if os.name == "nt":
                    if proc.poll() is None:
                        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                       capture_output=True, timeout=15)
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        services.close()
        shutil.rmtree(workdir, ignore_errors=True)

def handle_cell(job):
    global _inflight, _last_activity
    with _activity_lock:
        _inflight += 1
        _last_activity = time.time()
    t0 = time.time()
    try:
        result = execute_cell(job)
    finally:
        with _activity_lock:
            _inflight -= 1
            _last_activity = time.time()
    try:
        relay("POST", "/worker/result", body=result,
              query=f"worker_id={RUNNER_ID}&url={RUNNER_URL}")
    except Exception as e:
        log(f"result report failed for {job.get('job_id')}: {e.__class__.__name__}")
    log(f"cell {job.get('job_id')} -> {result['category']} in {time.time()-t0:.1f}s "
        f"(artifacts={len(result.get('artifacts', []))})")

# ---------------- intake server (relay pushes here) ----------------

_job_queue: "queue.Queue[dict]" = queue.Queue()

# At-least-once delivery ⇒ duplicates WILL arrive (relay failover after an
# accept-but-lost-response; requeue of a claim that expired mid-run).
# Dedup scope is IN-FLIGHT only (enqueued or executing), never a permanent
# tombstone — a cell requeued after this worker lost it MUST be re-executed.
_inflight_job_ids: set = set()
_inflight_lock = threading.Lock()

class IntakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _authorized(self):
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {RUNNER_API_KEY}"

    def _send_json(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # access logs would echo payload sizes; keep CI logs clean

    def do_GET(self):
        t0 = time.time()
        path = self.path.rstrip("/")
        if path == "/health":
            if not self._authorized():
                log(f"trace <- GET /health :: 401 ({time.time()-t0:.3f}s)")
                return self._send_json(401, {"detail": "Unauthorized"})
            log(f"trace <- GET /health :: 200 ({time.time()-t0:.3f}s)")
            return self._send_json(200, {"ok": True, "draining": _draining.is_set()})
        log(f"trace <- GET {path} :: 404 ({time.time()-t0:.3f}s)")
        self._send_json(404, {"detail": "not found"})

    def do_POST(self):
        t0 = time.time()
        path = self.path.rstrip("/")
        if not self._authorized():
            log(f"trace <- POST {path} :: 401 ({time.time()-t0:.3f}s)")
            return self._send_json(401, {"detail": "Unauthorized"})
        if path == "/job":
            if _draining.is_set() or _shutdown_flag.is_set():
                log(f"trace <- POST /job :: 503 draining ({time.time()-t0:.3f}s)")
                return self._send_json(503, {"draining": True})
            length = self.headers.get("Content-Length")
            if length is None:
                return self._send_json(411, {"detail": "Content-Length required"})
            raw = self.rfile.read(int(length))   # no size cap — job files can be large
            try:
                job = json.loads(raw)
            except Exception:
                log(f"trace <- POST /job :: 422 invalid JSON bytes={len(raw)} ({time.time()-t0:.3f}s)")
                return self._send_json(422, {"detail": "invalid JSON"})
            jid = job.get("job_id")
            if jid:
                with _inflight_lock:
                    if jid in _inflight_job_ids:
                        log(f"duplicate delivery of in-flight cell {jid} — not enqueued again")
                        log(f"trace <- POST /job :: 202 duplicate bytes={len(raw)} ({time.time()-t0:.3f}s)")
                        return self._send_json(202, {"accepted": True, "job_id": jid,
                                                     "duplicate": True})
                    _inflight_job_ids.add(jid)
            _job_queue.put(job)
            log(f"trace <- POST /job :: 202 accepted bytes={len(raw)} ({time.time()-t0:.3f}s)")
            return self._send_json(202, {"accepted": True, "job_id": jid})
        if path == "/shutdown":
            _draining.set()
            log(f"trace <- POST /shutdown :: 200 ({time.time()-t0:.3f}s)")
            return self._send_json(200, {"draining": True})
        log(f"trace <- POST {path} :: 404 ({time.time()-t0:.3f}s)")
        self._send_json(404, {"detail": "not found"})

def start_intake_server(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), IntakeHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="intake", daemon=True).start()
    return server

def start_cloudflared(port: int):
    """Open a quick tunnel; returns (process, public_url). No account, no secrets."""
    proc = subprocess.Popen(
        [CLOUDFLARED_BIN, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    url_holder, got_url = [], threading.Event()
    tunnel_re = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

    def reader():
        for line in proc.stdout:
            m = tunnel_re.search(line)
            if m and not got_url.is_set():
                url_holder.append(m.group(0))
                got_url.set()

    threading.Thread(target=reader, name="cloudflared-reader", daemon=True).start()
    if not got_url.wait(timeout=90):
        proc.terminate()
        raise RuntimeError("cloudflared did not report a public URL within 90s "
                           "(is the cloudflared binary installed and the network open?)")
    url = url_holder[0]
    log(f"cloudflare quick tunnel established: {url}")
    return proc, url

# ---------------- main loop ----------------

def free_slots():
    with _activity_lock:
        inflight = _inflight
    return max(0, MAX_CONCURRENT - inflight - _job_queue.qsize())

def _note_activity():
    global _last_activity
    with _activity_lock:
        _last_activity = time.time()

def _reset_idle_clock():
    """Idle clock starts at registration, not at import. Tunnel setup can take
    minutes (failed tunnels, retries); that is setup time, not 'no work
    received' — otherwise the runner exits seconds after registering, before
    the agent can submit anything."""
    global _last_activity
    with _activity_lock:
        _last_activity = time.time()

def puller(deadline):
    """Pull mode: poll the relay for cells (no inbound tunnel at all)."""
    errors = 0
    while not _shutdown_flag.is_set():
        if _draining.is_set():
            return
        try:
            resp = relay("POST", "/worker/next",
                         {"worker_id": RUNNER_ID, "url": RUNNER_URL, "limit": free_slots()},
                         timeout=10)
            errors = 0
            cells = resp.get("cells", [])
            enqueued = 0
            for cell in cells:
                jid = cell.get("job_id")
                if jid:
                    with _inflight_lock:
                        if jid in _inflight_job_ids:
                            continue
                        _inflight_job_ids.add(jid)
                _job_queue.put(cell)
                enqueued += 1
            if enqueued:
                _note_activity()
        except urllib.error.HTTPError as e:
            if e.code == 409:
                log("url mismatch — superseded by a newer runner generation; draining")
                _draining.set()
                return
            errors += 1
            if errors in (1, 5, 20) or errors % 60 == 0:
                log(f"pull failed (HTTP {e.code}) — retrying")
        except Exception as e:
            errors += 1
            if errors in (1, 5, 20) or errors % 60 == 0:
                log(f"pull failed ({e.__class__.__name__}) — retrying")
        time.sleep(RUNNER_POLL_SECONDS)

def consumer(deadline: float):
    while True:
        if _shutdown_flag.is_set() and _job_queue.empty():
            return
        if _draining.is_set() and _job_queue.empty():
            return
        try:
            job = _job_queue.get(timeout=1.0)
        except queue.Empty:
            if time.time() > deadline + DRAIN_GRACE_SECONDS:
                return
            continue
        try:
            handle_cell(job)
        finally:
            jid = (job or {}).get("job_id")
            if jid:
                with _inflight_lock:
                    _inflight_job_ids.discard(jid)

def main():
    global RUNNER_URL
    if not RELAY_URL or not RUNNER_API_KEY:
        sys.exit("RELAY_URL and RUNNER_API_KEY are required")
    started = time.time()
    deadline = started + LIFETIME
    env_desc = {"platform": RUNNER_OS,
                "os_version": os.environ.get("RUNNER_OS_VERSION", RUNNER_OS),
                "runtimes": [t.strip() for t in os.environ.get("RUNTIME_TAGS", "python-3.12").split(",")],
                "max_concurrent_jobs": MAX_CONCURRENT,
                "notes": "v4-push"}

    def _sig_handler(signum, frame):
        _draining.set()
    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    servers = []
    tunnel_procs = []
    if RUNNER_MODE == "pull":
        RUNNER_URL = f"pull://{RUNNER_ID}/{secrets.token_hex(8)}"
        urls = None
        log("pull mode — no inbound tunnel; polling /worker/next (gentle)")
    elif RUNNER_LOCAL_URL:
        servers.append(start_intake_server(RUNNER_PORT))
        RUNNER_URL = RUNNER_LOCAL_URL
        urls = None
        log(f"intake listening on 127.0.0.1:{RUNNER_PORT}")
        log(f"DEV MODE — registering local URL {RUNNER_URL} (cloudflared skipped)")
    else:
        # ONE intake port PER tunnel: RUNNER_PORT, RUNNER_PORT+1, ... — never two
        # tunnels on one port
        urls = []
        for i in range(RUNNER_TUNNELS):
            port = RUNNER_PORT + i
            try:
                srv = start_intake_server(port)
            except OSError as e:
                log(f"intake on port {port} unavailable ({e.__class__.__name__}) — "
                    f"skipping tunnel {i + 1}")
                continue
            try:
                proc, u = start_cloudflared(port)
            except Exception as e:
                log(f"tunnel {i + 1} on port {port} did not come up "
                    f"({e.__class__.__name__}) — skipping")
                try:
                    srv.shutdown()
                except Exception:
                    pass
                continue
            servers.append(srv)
            tunnel_procs.append(proc)
            urls.append(u)
        log(f"intake on {len(servers)} port(s) starting at {RUNNER_PORT}; "
            f"opened {len(urls)} tunnel(s) — relay fails over across them")
        if urls:
            RUNNER_URL = urls[0]
        elif RUNNER_MODE == "hybrid":
            # graceful degradation: ride the gentle pull backstop with no tunnels
            RUNNER_URL = f"pull://{RUNNER_ID}/{secrets.token_hex(8)}"
            urls = None
            log("no tunnels came up — hybrid degrades to gentle pull backstop only")
        else:
            for srv in servers:
                try:
                    srv.shutdown()
                except Exception:
                    pass
            sys.exit("push mode: no tunnels came up — nothing can receive jobs")

    try:
        relay("POST", "/worker/register",
              {"worker_id": RUNNER_ID, "url": RUNNER_URL, "urls": urls,
               "environment": env_desc},
              timeout=30)
        if RUNNER_MODE == "pull":
            log(f"registered as worker {RUNNER_ID} (pull mode); lifetime {LIFETIME}s")
        else:
            log(f"registered {len(urls or [RUNNER_URL])} tunnel(s); lifetime {LIFETIME}s")
        if RUNNER_MODE in ("pull", "hybrid"):
            threading.Thread(target=puller, args=(deadline,), name="puller",
                             daemon=True).start()
            log(f"pull backstop active — every {RUNNER_POLL_SECONDS:.0f}s (gentle)")
    except Exception as e:
        for srv in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
        for p in tunnel_procs:
            try:
                p.terminate()
            except Exception:
                pass
        sys.exit(f"relay registration failed: {e.__class__.__name__}: {e}")

    # idle clock starts at registration — a slow tunnel setup must not count
    # as "no work received" (see _reset_idle_clock)
    _reset_idle_clock()

    consumers = [threading.Thread(target=consumer, args=(deadline,),
                                  name=f"cell-{i}", daemon=True)
                 for i in range(MAX_CONCURRENT)]
    for t in consumers:
        t.start()

    try:
        while time.time() < deadline and not (_draining.is_set() and _job_queue.empty()):
            with _activity_lock:
                idle_for = time.time() - _last_activity if _inflight == 0 else 0.0
            if _job_queue.empty() and idle_for > IDLE_TIMEOUT:
                log(f"no work received for {IDLE_TIMEOUT}s — exiting to save runner minutes "
                    f"(rerun via workflow_dispatch or next cron)")
                break
            time.sleep(1.0)
    finally:
        _shutdown_flag.set()
        log("lifetime/drain reached — finishing in-flight cells (grace "
            f"{DRAIN_GRACE_SECONDS}s), not accepting new ones")
        end = time.time() + DRAIN_GRACE_SECONDS
        while time.time() < end and any(t.is_alive() for t in consumers):
            time.sleep(1.0)
        try:
            relay("POST", "/worker/done", {"worker_id": RUNNER_ID, "url": RUNNER_URL},
                  timeout=30)
            log("reported done")
        except Exception:
            pass
        for srv in servers:
            try:
                srv.shutdown()
            except Exception:
                pass
        for p in tunnel_procs:
            try:
                p.terminate()
            except Exception:
                pass
    return 0

if __name__ == "__main__":
    sys.exit(main())
