#!/usr/bin/env python3
"""Archx CI pilot driver: generate → relay round-trip (3 OS) → bucket → receipt.

Runs ENTIRELY inside GitHub Actions (workflow `pilot_generate.yml`). Steps:
  1. read the corpus produced by generate_corpus.py
  2. optionally dispatch the three runner workflows (needs actions: write)
  3. wait for a worker to register per platform (linux/windows/macos)
  4. submit ONE batch (one job per sample, matrix over the three OSes)
  5. wait for completion; every cell must be exit 0 (category success)
  6. write a content-free ledger into the staging dir
  7. mirror staging/ -> private HF bucket via tools/sync/hf_sync.py
  8. print the receipt path (the workflow commits it; it is content-free)

Content never touches Git outside staging/ (git-ignored) or receipts/ (scrubbed).
Requires env: RELAY_URL, AGENT_API_KEY. For the upload phase: HF_TOKEN,
ARCHNEMIX_BUCKET, and the 'hf' CLI on PATH (installed by the workflow).

CLI:
    python tools/pilot/run_pilot.py --run-id pilot-123 --staging staging/xxx \
        --dispatch-runners [--skip-upload]
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from tools.agent.relay_client import RelayClient, RelayError  # noqa: E402

PLATFORMS = ["linux", "windows", "macos"]


def log(msg):
    print(f"[pilot {time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


def gh_dispatch(workflow):
    env = dict(os.environ, GH_TOKEN=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    log(f"dispatching {workflow} via gh (ref main)")
    r = subprocess.run(["gh", "workflow", "run", workflow, "--ref", "main"],
                       capture_output=True, text=True, env=env, timeout=60)
    if r.returncode != 0:
        log(f"dispatch {workflow} failed: {(r.stderr or r.stdout).strip()[:200]}")
        return False
    return True


PLATFORM_ALIASES = {
    "linux": ("linux",),
    "windows": ("windows", "win32", "win"),
    "macos": ("macos", "darwin", "osx", "macosx"),
}


def _platform_of(w):
    # The relay nests the normalized platform under environment{} (the top-level
    # platform field is absent on some generations); lowercase either way.
    env = w.get("environment")
    if isinstance(env, dict) and env.get("platform"):
        return str(env["platform"]).lower()
    return str(w.get("platform") or "").lower()


def _status_of(w):
    return str(w.get("status") or "online").lower()


def wait_for_workers(rc, timeout_s):
    deadline = time.time() + timeout_s
    first_dump = False
    while time.time() < deadline:
        try:
            s = rc.status()
        except RelayError as e:
            log(f"status poll failed ({e}); retrying")
            time.sleep(10)
            continue
        if not first_dump:                     # one raw dump for shape certainty
            first_dump = True
            print("first /desktop/status body (tunnel URLs are never returned):")
            print(json.dumps(s)[:3000])
        workers = s.get("workers", []) or []
        have = {}
        for w in workers:
            plat = _platform_of(w)
            for name, aliases in PLATFORM_ALIASES.items():
                if plat in aliases and _status_of(w) in ("idle", "busy", "online"):
                    have[name] = have.get(name, 0) + 1
        missing = [p for p in PLATFORMS if p not in have]
        log(f"workers online: {dict((p, have.get(p, 0)) for p in PLATFORMS)}")
        if not missing:
            return True
        time.sleep(15)
    log("TIMED OUT waiting for workers; last raw /desktop/status dump follows "
        "(tunnel URLs are never returned by the relay):")
    try:
        print(json.dumps(rc.status(), indent=2)[:4000])
    except RelayError as e:
        print(f"final status dump failed: {e}")
    return False


def build_jobs(samples, batch_id):
    jobs = []
    for s in samples:
        jobs.append({
            "job_id": f"{batch_id}-{s['sample_id']}", "observe_network": True,
            "platform": "linux",          # base platform; matrix overrides per cell
            "runtime": "python-3.12",
            "files": {"impl.py": s["solution"], "check.py": s["check"]},
            "entry_point": "python check.py",
            "timeout": 60,
            "matrix": {"platforms": ["linux", "windows", "macos"]},
        })
    return jobs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--staging", required=True, help="staging dir holding corpus.jsonl")
    ap.add_argument("--dispatch-runners", action="store_true",
                    help="dispatch runner_{linux,windows,macos}.yml before starting")
    ap.add_argument("--wait-workers", type=int, default=1500, help="seconds to wait for 3-OS workers")
    ap.add_argument("--batch-timeout", type=int, default=2400, help="seconds to wait for cell completion")
    ap.add_argument("--skip-upload", action="store_true", help="verify only; do not upload to bucket")
    ap.add_argument("--hf-path", default="archnemix/textual/coding/python/custom_projects/pilot_generation_scratch")
    args = ap.parse_args()

    staging = (REPO / args.staging).resolve() if not os.path.isabs(args.staging) else Path(args.staging)
    if not staging.is_dir() or (REPO / "staging").resolve() not in staging.parents:
        print("run_pilot: --staging must be an existing dir under staging/", file=sys.stderr)
        return 2
    corpus_file = staging / "corpus.jsonl"
    samples = [json.loads(l) for l in corpus_file.read_text().splitlines() if l.strip()]
    if not samples:
        print("run_pilot: empty corpus", file=sys.stderr)
        return 2
    log(f"loaded {len(samples)} samples from {corpus_file}")

    rc = RelayClient()

    if args.dispatch_runners:
        for wf in ("runner_linux.yml", "runner_windows.yml", "runner_macos.yml"):
            if not gh_dispatch(wf):
                log(f"WARNING: could not dispatch {wf}; will rely on existing generations/cron")

    log("waiting for one online worker per platform ...")
    if not wait_for_workers(rc, args.wait_workers):
        print("run_pilot: FAIL — no worker appeared on all three platforms before timeout", file=sys.stderr)
        return 3

    batch_id = args.run_id if args.run_id.startswith("pilot-") else f"pilot-{args.run_id}"
    jobs = build_jobs(samples, batch_id)
    log(f"submitting batch {batch_id} ({len(jobs)} jobs x 3 platforms)")
    try:
        out = rc.submit_batch(jobs, batch_id=batch_id)
    except RelayError as e:
        print(f"run_pilot: FAIL — submit rejected: {e}", file=sys.stderr)
        return 4
    log(f"batch submitted: {json.dumps(out)[:300]}")

    try:
        res = rc.wait_batch(batch_id, timeout=args.batch_timeout, poll_interval=10.0, consume=True)
    except RelayError as e:
        print(f"run_pilot: FAIL — batch did not complete: {e}", file=sys.stderr)
        return 5

    results = res.get("results", [])
    expected = {f"{j['job_id']}#{os_name}/{j['runtime']}" for j in jobs for os_name in PLATFORMS}
    if {r.get('job_id') for r in results} != expected or len(results) != len(expected):
        log("incomplete or duplicate cell set: not publishing")
        return 6
    sample_ids = {j['job_id']: s['sample_id'] for j,s in zip(jobs,samples)}
    ok, bad = 0, []
    per_cell = []
    for row in results:
        plat = row.get("platform", "?")
        r0 = (row.get("result") or {})
        code = r0.get("exit_code")
        cat = r0.get("category")
        good = (row.get("status") == "complete" and code == 0 and cat == "success")
        reports = [step.get('network_report', []) for step in r0.get('steps', [])]
        good = good and bool(reports) and all(any(p.get('phase') == 'execute' and p.get('status') in ('observed', 'not_observed') for p in report) for report in reports)
        per_cell.append({"sample_id": sample_ids[row["job_id"].split("#")[0]], "job_id": row.get("job_id"), "platform": plat,
                         "exit_code": code, "category": cat, "step_network_reports": reports,
                         "install_network_report": r0.get("install_network_report", [])})
        ok += 1 if good else 0
        if not good:
            bad.append((row.get("job_id"), plat, code, cat))
    log(f"cells ok={ok}/{len(per_cell)}; failures={bad if bad else 'none'}")

    if bad:
        (staging / "ledger.json").write_text(json.dumps(
            {"run_id": args.run_id, "batch_id": batch_id, "uploaded": False,
             "cells": per_cell, "note": "fail-closed: nothing uploaded"}, indent=2))
        print("run_pilot: FAIL — at least one cell did not exit 0; nothing uploaded", file=sys.stderr)
        return 6

    corpus_sha = hashlib.sha256(corpus_file.read_bytes()).hexdigest()
    (staging / "ledger.json").write_text(json.dumps(
        {"run_id": args.run_id, "batch_id": batch_id, "uploaded": not args.skip_upload,
         "corpus_sha256": corpus_sha, "cells": per_cell}, indent=2))
    log("ledger written (content-free)")

    if args.skip_upload:
        log("skip-upload set; stopping before bucket mirror")
        return 0

    control = {"run_id": args.run_id, "category": samples[0]["category"],
               "batch_dir": str(staging.relative_to(REPO)), "hf_path": args.hf_path,
               "verifier_version": "pilot-templates-v1"}
    ctl = Path("/tmp") / f"pilot-control-{args.run_id}.json"
    ctl.write_text(json.dumps(control))
    log("mirroring staging -> private bucket via hf_sync.py (real run)")
    r = subprocess.run([sys.executable, str(REPO / "tools/sync/hf_sync.py"), "--control", str(ctl)],
                       env=dict(os.environ))
    if r.returncode != 0:
        print(f"run_pilot: FAIL — hf_sync exited {r.returncode}", file=sys.stderr)
        return 7
    log(f"done; receipt: receipts/{args.run_id}.json (content-free; workflow will commit it)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
