#!/usr/bin/env python3
"""Local selftest for the relay/runner env-group + multi-file path.

No network, no HF/relay traffic: builds a Store in a temp persist dir, submits a
batch (env-group pair + solo multi-file job), then executes the persisted job
payloads directly with the runner's execute_cell(). Prints counts/hashes only —
never file contents.

Run: python tools/selftest/group_env.py
"""
import hashlib
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "space" / "projects"))

from dataset_verification.models import BatchSubmission  # noqa: E402
from dataset_verification.store import Store  # noqa: E402

spec = importlib.util.spec_from_file_location("archx_worker", ROOT / "tools" / "runner" / "worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

PY = sys.executable
fails = []

def check(name, cond):
    print(f"  {'PASS' if cond else 'FAIL'}  {name}")
    if not cond:
        fails.append(name)

persist = tempfile.mkdtemp(prefix="archx-selftest-")
store = Store(persist)

make_py = (
    "import pathlib\n"
    "pathlib.Path('seed.txt').write_text('SEED-' + 'x' * 16)\n"
    "pathlib.Path('token.txt').write_text('TOKEN-' + 'y' * 16)\n"
)
check_py = (
    "import hashlib, pathlib\n"
    "s = pathlib.Path('seed.txt').read_bytes()\n"
    "t = pathlib.Path('token.txt').read_bytes()\n"
    "assert s.startswith(b'SEED-') and t.startswith(b'TOKEN-')\n"
    "print('digest', hashlib.sha256(s + t).hexdigest()[:16])\n"
)
solo_lib = "def answer():\n    return 6 * 7\n"
solo_main = (
    "from lib import answer\n"
    "assert answer() == 42\n"
    "assert open('assets/note.txt').read() == 'asset-ok\\n'\n"
    "print('solo-multi-file ok')\n"
)

batch = {
    "batch_id": "selftest-group-batch",
    "jobs": [
        {"job_id": "crossA", "platform": "linux", "runtime": "python-3.12",
         "files": {"make.py": make_py}, "entry_point": f"{PY} make.py",
         "env_group": "cross", "group_order": 1, "timeout": 30},
        {"job_id": "crossB", "platform": "linux", "runtime": "python-3.12",
         "files": {"check.py": check_py}, "entry_point": f"{PY} check.py",
         "env_group": "cross", "group_order": 2, "timeout": 30},
        {"job_id": "soloC", "platform": "linux", "runtime": "python-3.12",
         "files": {"lib.py": solo_lib, "main.py": solo_main, "assets/note.txt": "asset-ok\n"},
         "entry_point": f"{PY} main.py", "timeout": 30},
    ],
}

print("== submit ==")
res = store.submit_batch(BatchSubmission(**batch))
cell_ids = [r["job_id"] for r in res["results"]]
print(f"  accepted cells: {len(cell_ids)}")
check("group pair bundles into ONE cell + solo cell", len(cell_ids) == 2)

payloads = {}
jobs_dir = Path(persist) / "jobs"
for jf in jobs_dir.rglob("*.json"):
    p = json.loads(jf.read_text())
    payloads[p.get("base_job_id")] = p

grp = payloads.get("group:cross")
check("group cell persisted", grp is not None)
if grp:
    check("group examples ordered [crossA, crossB]", grp.get("examples") == ["crossA", "crossB"])
    check("group files merged (make.py+check.py)", sorted(grp["files"]) == ["check.py", "make.py"])
    check("every step tagged with its example owner",
          [s.get("example") for s in grp["steps"]] == ["crossA", "crossB"])
    check("group runs to completion (stop_on_failure forced)", grp.get("stop_on_failure") is False)

print("== execute group cell (shared workdir) ==")
out = worker.execute_cell(grp)
print(f"  category={out['category']} exit_code={out['exit_code']} steps={len(out['steps'])}")
check("group cell exits 0", out["exit_code"] == 0)
check("both member steps ran and pass",
      [s["category"] for s in out["steps"]] == ["success", "success"])
check("per-step example attribution survives execution",
      [s.get("example") for s in out["steps"]] == ["crossA", "crossB"])
check("cross-example artifact visible in filesystem_state",
      any(k.endswith("seed.txt") for k in (out.get("filesystem_state") or {})))
check("second example could read the file the first created", "digest" in (out["steps"][1].get("stdout") or ""))

print("== execute solo multi-file cell ==")
out2 = worker.execute_cell(payloads["soloC"])
print(f"  category={out2['category']} exit_code={out2['exit_code']}")
check("solo multi-file exits 0", out2["exit_code"] == 0)
check("solo subdirectory file written and imported", out2["category"] == "success")

print("== negative controls ==")
try:
    store.submit_batch(BatchSubmission(batch_id="selftest-bad-1", jobs=[
        {"job_id": "badA", "platform": "linux", "runtime": "python-3.12",
         "files": {"a.py": "print(1)\n"}, "entry_point": f"{PY} a.py",
         "env_group": "bad", "group_order": 1,
         "matrix": {"platforms": ["linux"]}},
        {"job_id": "badB", "platform": "linux", "runtime": "python-3.12",
         "files": {"b.py": "print(2)\n"}, "entry_point": f"{PY} b.py",
         "env_group": "bad", "group_order": 2}]))
    check("matrix+env_group rejected", False)
except ValueError:
    check("matrix+env_group rejected", True)

try:
    store.submit_batch(BatchSubmission(batch_id="selftest-bad-2", jobs=[
        {"job_id": "confA", "platform": "linux", "runtime": "python-3.12",
         "files": {"same.py": "print('a')\n"}, "entry_point": f"{PY} same.py",
         "env_group": "conflict", "group_order": 1},
        {"job_id": "confB", "platform": "linux", "runtime": "python-3.12",
         "files": {"same.py": "print('b')\n"}, "entry_point": f"{PY} same.py",
         "env_group": "conflict", "group_order": 2}]))
    check("conflicting file across members rejected", False)
except ValueError:
    check("conflicting file across members rejected", True)

unsafe = dict(payloads["soloC"]); unsafe["job_id"] = "soloC#linux/python-3.12-unsafe"
unsafe["files"] = {"../escape.py": "print('nope')\n"}
out3 = worker.execute_cell(unsafe)
check("path traversal rejected", out3["exit_code"] == 1 and out3.get("failure_reason") == "unsafe path in files")

store.stop()
print()
if fails:
    print(f"selftest FAIL — {len(fails)} check(s) failed: {fails}")
    sys.exit(1)
print("selftest PASS — group env, multi-file, attribution and rejections all verified")
