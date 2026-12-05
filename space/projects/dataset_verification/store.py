"""Relay v4 store — SSD/disk-backed, batch-first, PUSH delivery.

No artificial caps: payloads/results/artifacts live on disk; RAM holds only the small
index. Disk full is the only size limit, surfaced as an error — never a silent 413.

Push model: every queued cell that matches a registered runner is claimed atomically
and POSTed to that runner's intake URL (a Cloudflare quick tunnel the runner opened
outbound). The runner answers 2xx => the claim stands (claim deadline applies).
Non-2xx/unreachable => the claim rolls back to `queued` with per-worker backoff;
after MAX_PUSH_FAILURES consecutive failures the worker is marked `unresponsive`
and stops receiving pushes. Runner or Space crash => claim deadline / boot-time
recovery requeues the cell.
"""
import hashlib
import json
import re
import logging
import os
import secrets
import threading
import time
import urllib.request
from collections import deque
from itertools import product
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import urlparse

from .models import (JobStep, ArtifactMeta, BatchSubmission, JobMeta, JobSubmission, ResultObject,
                     SCHEMA)

logger = logging.getLogger("archx_relay")

def now() -> float:
    return time.time()

def iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

def gen_batch_id() -> str:
    return "batch_" + secrets.token_hex(8)

def gen_job_id() -> str:
    return "job_" + secrets.token_hex(6)

def artifact_id() -> str:
    return "art_" + secrets.token_hex(8)

KIND_BY_EXT = {
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".gif": "image",
    ".webp": "image", ".bmp": "image", ".svg": "image", ".tiff": "image",
    ".mp3": "audio", ".wav": "audio", ".flac": "audio", ".ogg": "audio",
    ".m4a": "audio", ".aac": "audio", ".opus": "audio",
}
CT_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".svg": "image/svg+xml", ".tiff": "image/tiff",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".opus": "audio/opus",
}

def push_shutdown(url: str, bearer: str, timeout: float = 5.0):
    """Best-effort /shutdown push to a superseded runner generation. Never raises."""
    try:
        req = urllib.request.Request(
            url.rstrip("/") + "/shutdown", data=b'{"shutdown": true}', method="POST",
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except Exception:
        logger.info("shutdown push to superseded runner did not land (it will exit on lifetime)")

def _http_push_json(url: str, payload: dict, bearer: str, timeout: float = 8.0,
                    on_result=None) -> bool:
    def _report(ok, http_status, error):
        if on_result is not None:
            try:
                on_result(ok, http_status, error)
            except Exception:
                pass
    try:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ok = 200 <= resp.status < 300
            _report(ok, resp.status, None if ok else "http_status")
            return ok
    except urllib.error.HTTPError as e:
        logger.warning("push to %s failed: HTTPError: %s", url, e.code)
        _report(False, e.code, "HTTPError")
        return False
    except Exception as e:
        logger.warning("push to %s failed: %s: %s", url, e.__class__.__name__, str(e)[:120])
        _report(False, None, e.__class__.__name__)
        return False

class Store:
    def __init__(self, root: str, push_bearer: str = ""):
        self.root = Path(root)
        for sub in ("state", "jobs", "results", "artifacts", "ledger"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.retention_seconds = float(os.getenv("RETENTION_SECONDS", "10800"))  # 3h
        self.claim_buffer = float(os.getenv("CLAIM_TIMEOUT_BUFFER_SECONDS", "60"))
        self.max_retries = int(os.getenv("MAX_RETRIES", "3"))
        self.max_push_failures = int(os.getenv("MAX_PUSH_FAILURES", "3"))
        self.push_bearer = push_bearer

        self.lock = threading.RLock()
        self.state_changed = threading.Event()   # internal wake for the push/sweep loop
        self.workers: Dict[int, dict] = {}
        self.jobs: Dict[str, JobMeta] = {}
        self.batches: Dict[str, dict] = {}
        self.start_time = now()
        self.totals = {"batches": 0, "cells": 0, "completed": 0}
        self.push_failures: Dict[int, int] = {}
        self._push_next: Dict[str, float] = {}   # job_id -> earliest next push attempt
        # randomized heartbeat: one sparse ping per worker per window at an
        # os.urandom-backed random offset (never 2s polling — deliberately NOT
        # bot-like). Observational only: never affects push eligibility.
        self.heartbeat_window = float(os.getenv("HEARTBEAT_WINDOW_SECONDS", "1800"))   # 30 min; 0 = off
        self.heartbeat_timeout = float(os.getenv("HEARTBEAT_TIMEOUT_SECONDS", "5.0"))
        self.heartbeat_max_misses = int(os.getenv("HEARTBEAT_MAX_MISSES", "3"))         # consecutive misses -> reap
        self.reported_done_grace = float(os.getenv("REPORTED_DONE_GRACE_SECONDS", "600"))
        self.consumed_retention = float(os.getenv("CONSUMED_RETENTION_SECONDS", "1800"))  # keep results 30 min after consume
        # ---- RAM-only debug ring. Never logged, never written to disk, never
        # leaves the process except via the authenticated /desktop/debug route,
        # and every record expires after DEBUG_RING_TTL_SECONDS (default 10 min). ----
        self._debug_max = int(os.getenv("DEBUG_RING_MAX", "500"))
        self._debug_ttl = float(os.getenv("DEBUG_RING_TTL_SECONDS", "600"))
        self._debug_ring: deque = deque(maxlen=self._debug_max)
        self._heartbeat_window_start = 0.0
        self._heartbeat_due: Dict[int, float] = {}    # worker_id -> ping ts in current window
        self._heartbeat_done: set = set()             # pinged this window
        self._heartbeat_inflight: set = set()         # ping in progress

        self._load_state()
        # every queued cell (incl. crash-recovered) needs a push attempt
        for jid, meta in self.jobs.items():
            if meta.status == "queued":
                self._push_next[jid] = 0.0

        self._stop = threading.Event()
        self._bg = threading.Thread(target=self._bg_loop, name="relay-bg", daemon=True)
        self._bg.start()

    # ============ persistence ============
    def _p(self, rel) -> Path:
        return self.root / rel

    def _save_json(self, rel, obj):
        """Atomic write-through via tmp+replace."""
        p = self._p(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, separators=(",", ":")))
        os.replace(tmp, p)

    def _load_json(self, rel):
        p = self._p(rel)
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text())
        except Exception as e:
            logger.error("corrupt %s: %s", rel, e)
            return None

    def _event(self, kind: str, **fields):
        try:
            line = json.dumps({"ts": iso(now()), "event": kind, **fields}, separators=(",", ":")) + "\n"
            with open(self._p(f"ledger/events-{int(now())//3600}.jsonl"), "a") as fh:
                fh.write(line)
        except Exception:
            logger.exception("ledger write failed")

    def _flush_state_locked(self):
        self._save_json("state/workers.json", {"schema": SCHEMA, "workers": self.workers})
        self._save_json("state/index.json",
                        {"schema": SCHEMA,
                         "jobs": [m.model_dump() for m in self.jobs.values()],
                         "batches": self.batches,
                         "totals": self.totals})

    def _wake(self):
        self.state_changed.set()

    # ============ RAM-only debug ring ============
    @staticmethod
    def _hash_host(url) -> str:
        try:
            h = urlparse(str(url)).hostname or ""
        except Exception:
            h = ""
        return hashlib.sha256(h.encode()).hexdigest()[:8] if h else ""

    def _debug(self, kind: str, **fields):
        """Append a debug record to the in-memory ring.

        Hard rules: never logged, never persisted (RAM only), everything older
        than the TTL is dropped on every call, and URLs are host-hashed so
        ephemeral tunnel hostnames never appear anywhere off this process."""
        if self._debug_ttl <= 0:
            return
        try:
            t = now()
            rec = {"ts": t, "age_s": 0.0, "event": kind}
            for k, v in fields.items():
                if k in ("url", "urls", "claimed_worker_url", "old_url") and v:
                    if isinstance(v, list):
                        v = [f"<{self._hash_host(u)}.h>" for u in v]
                    else:
                        v = f"<{self._hash_host(v)}.h>"
                rec[k] = v
            self._debug_ring.append(rec)
            self._purge_debug(t)
        except Exception:
            pass   # the debug path must never break the relay

    def _purge_debug(self, t: Optional[float] = None):
        t = t if t is not None else now()
        while self._debug_ring and (t - self._debug_ring[0].get("ts", 0.0)) > self._debug_ttl:
            self._debug_ring.popleft()

    def get_debug(self, limit: int = 200):
        with self.lock:
            self._purge_debug()
            evts = list(self._debug_ring)[-max(1, min(int(limit), self._debug_max)):]
            t = now()
            out = []
            for e in evts:
                e = dict(e)
                e["age_s"] = round(t - e.get("ts", t), 1)
                e.pop("ts", None)
                out.append(e)
            return {"ttl_seconds": self._debug_ttl, "count": len(out),
                    "maxlen": self._debug_max, "events": out}

    def clear_debug(self):
        with self.lock:
            self._debug_ring.clear()

    # ============ crash recovery ============
    def _load_state(self):
        w = self._load_json("state/workers.json") or {}
        self.workers = w.get("workers", {}) if isinstance(w, dict) else {}
        for worker in self.workers.values():
            worker["last_seen_at"] = 0
            worker["reported_done"] = True   # stale generations never match after a reboot

        idx = self._load_json("state/index.json") or {}
        requeued = 0
        for m in idx.get("jobs", []):
            try:
                meta = JobMeta(**m)
            except Exception:
                continue
            if meta.status == "claimed":
                meta.status = "queued"
                meta.retry_count += 1
                meta.claimed_by = None
                meta.claimed_worker_url = None
                meta.claimed_at = None
                meta.claim_deadline = None
                meta.last_abandon_reason = "crash_recovery"
                requeued += 1
            self.jobs[meta.job_id] = meta
        self.batches = idx.get("batches", {}) if isinstance(idx.get("batches"), dict) else {}
        self.totals.update(idx.get("totals", {}))

        # reconcile orphan payloads
        for p in self._p("jobs").glob("*.json"):
            jid = p.name[:-5]
            if jid not in self.jobs:
                payload = self._load_json(f"jobs/{jid}.json")
                if payload:
                    self.jobs[jid] = JobMeta(
                        job_id=jid, base_job_id=payload.get("base_job_id", jid),
                        batch_id=payload.get("batch_id", "unknown"),
                        cell=payload.get("cell", "base"),
                        platform=payload.get("platform", "unknown"),
                        runtime=payload.get("runtime", "unknown"),
                        timeout=float(payload.get("timeout", 60)),
                        submitted_at=float(payload.get("submitted_at", now())),
                        last_abandon_reason="orphan_recovered")
                    requeued += 1
        if requeued:
            logger.warning("crash recovery requeued %d cell(s)", requeued)
        if self.workers or self.jobs:
            logger.info("recovered workers=%d cells=%d batches=%d",
                        len(self.workers), len(self.jobs), len(self.batches))
        self._sweep_locked(force=True)

    # ============ background sweep + push ============
    def _bg_loop(self):
        while not self._stop.wait(1.0):
            try:
                self._push_tick()                      # pushes are the critical path
            except Exception:
                logger.exception("background push tick error")
            try:
                with self.lock:
                    self._expire_claims_locked()
                    self._sweep_locked()
                    self._flush_state_locked()
            except Exception:
                logger.exception("background sweep error")
            try:
                self._heartbeat_tick()             # sparse + randomized; observational
            except Exception:
                logger.exception("background heartbeat tick error")

    def stop(self):
        self._stop.set()
        with self.lock:
            self._flush_state_locked()

    def _push_tick(self):
        """Claim matchable queued cells (under lock), then POST them to runners
        (outside the lock). One push attempt per cell per tick; backoff on failure."""
        with self.lock:
            claimed = self._claim_for_push_locked(max_claims=15)
        if not claimed:
            self._no_claim_streak = getattr(self, "_no_claim_streak", 0) + 1
            if self._no_claim_streak == 1 or self._no_claim_streak % 30 == 0:
                n_queued = sum(1 for j in self.jobs.values() if j.status == "queued")
                if n_queued:
                    logger.info("push tick: %d queued cell(s) but no claim formed (streak=%d)",
                                n_queued, self._no_claim_streak)
                    self._debug("push_no_claim", queued=n_queued, streak=self._no_claim_streak)
            return
        self._no_claim_streak = 0
        for job_id, worker_id, urls, payload in claimed:
            ok = False
            used_url = urls[0]
            for u in urls:                       # tunnel failover: first 2xx wins
                def _on_result(_ok, _status, _err, _u=u, _jid=job_id, _wid=worker_id):
                    self._debug("push_attempt", job_id=_jid, worker_id=_wid, url=_u,
                                ok=_ok, http_status=_status, error=_err)
                if _http_push_json(u.rstrip("/") + "/job", payload, self.push_bearer,
                                   timeout=8.0, on_result=_on_result):
                    ok = True
                    used_url = u
                    break
            self._settle_push(job_id, worker_id, used_url, ok)

    def _claim_for_push_locked(self, max_claims: int = 15):
        t = now()
        claimed = []
        for jid, earliest in list(self._push_next.items()):
            if len(claimed) >= max_claims:
                break
            if earliest > t:
                continue
            meta = self.jobs.get(jid)
            if meta is None or meta.status != "queued":
                del self._push_next[jid]
                continue
            w = self._pick_worker_locked(meta)
            if w is None:
                self._push_next[jid] = t + 5.0     # no eligible runner yet — retry soon
                self._debug("push_no_eligible_runner", job_id=jid, platform=meta.platform,
                            runtime=meta.runtime,
                            queued_ahead=sum(1 for m in self.jobs.values() if m.status == "queued"))
                continue
            self._debug("push_claim", job_id=jid, worker_id=w["worker_id"],
                        platform=meta.platform, runtime=meta.runtime)
            payload = self._load_json(f"jobs/{jid}.json")
            if payload is None:
                self._complete_cell_locked(meta, {
                    "job_id": meta.job_id, "exit_code": 1, "timed_out": False,
                    "category": "infra_failure", "steps": [], "filesystem_state": None,
                    "artifacts": [], "failure_reason": "payload missing"})
                del self._push_next[jid]
                continue
            meta.status = "claimed"
            meta.claimed_by = w["worker_id"]
            meta.claimed_worker_url = w["url"]
            meta.claimed_at = t
            meta.claim_deadline = t + meta.timeout + self.claim_buffer
            claimed.append((jid, w["worker_id"], self._worker_urls(w), payload))
            del self._push_next[jid]
        if claimed:
            self._flush_state_locked()
            self._event("cells_claimed", count=len(claimed))
        return claimed

    def _pick_worker_locked(self, meta: JobMeta):
        best = None
        best_inflight = None
        for wid, w in self.workers.items():
            if w.get("reported_done"):
                continue
            if self.push_failures.get(wid, 0) >= self.max_push_failures:
                continue
            if w.get("pull_mode"):
                continue   # polls /worker/next instead of receiving pushes
            env = w.get("environment", {})
            if str(env.get("platform", "")).lower() != str(meta.platform).lower():
                continue
            if meta.runtime not in set(env.get("runtimes", [])):
                continue
            inflight = sum(1 for j in self.jobs.values()
                           if j.status == "claimed" and j.claimed_by == wid)
            if inflight >= int(env.get("max_concurrent_jobs", 1)):
                continue
            if (best is None or inflight < best_inflight
                    or (inflight == best_inflight and wid < best["worker_id"])):
                best, best_inflight = w, inflight
            else:
                logger.info("push skip worker %s: platform=%s runtime=%s inflight=%d failed=%d done=%s",
                            wid, env.get("platform"), meta.runtime, inflight,
                            self.push_failures.get(wid, 0), w.get("reported_done"))
                self._debug("push_skip", worker_id=wid, platform=env.get("platform"),
                            runtime=meta.runtime, inflight=inflight,
                            failed=self.push_failures.get(wid, 0),
                            done=bool(w.get("reported_done")))
        if best is None:
            for wid, w in self.workers.items():
                if w.get("reported_done"):
                    self._debug("push_skip_all", worker_id=wid, reason="reported_done")
                elif self.push_failures.get(wid, 0) >= self.max_push_failures:
                    self._debug("push_skip_all", worker_id=wid, reason="push_failures",
                                failed=self.push_failures.get(wid, 0))
                elif str((w.get("environment") or {}).get("platform", "")).lower() != str(meta.platform).lower():
                    self._debug("push_skip_all", worker_id=wid, reason="platform",
                                worker_platform=(w.get("environment") or {}).get("platform"),
                                cell_platform=meta.platform)
                elif meta.runtime not in set((w.get("environment") or {}).get("runtimes", [])):
                    self._debug("push_skip_all", worker_id=wid, reason="runtime",
                                runtime=meta.runtime)
                else:
                    ifl = sum(1 for j in self.jobs.values()
                              if j.status == "claimed" and j.claimed_by == wid)
                    self._debug("push_skip_all", worker_id=wid, reason="inflight", inflight=ifl)
        return best

    def claim_next(self, worker_id: int, url: str, limit: int = 1):
        """Pull-mode claim: a registered worker asks for its next cell(s).
        Returns the payload list, or None when the (worker_id, url) pair is not
        the currently registered generation (router maps that to 409)."""
        with self.lock:
            w = self.workers.get(worker_id)
            if not w or w.get("url") != url:
                logger.info("claim_next worker %s: url mismatch or unknown generation (url_registered=%s)",
                            worker_id, bool(w and w.get("url")))
                self._debug("pull_url_mismatch", worker_id=worker_id,
                            known_worker=bool(w), url_match=bool(w and w.get("url") == url))
                return None
            if w.get("reported_done"):
                logger.info("claim_next worker %s: reported_done — returning []", worker_id)
                self._debug("pull_reported_done", worker_id=worker_id)
                return []
            self._expire_claims_locked()
            env = w.get("environment", {}) or {}
            runtimes = set(env.get("runtimes", []))
            inflight = sum(1 for j in self.jobs.values()
                           if j.status == "claimed" and j.claimed_by == worker_id)
            remaining = max(0, int(env.get("max_concurrent_jobs", 1)) - inflight)
            limit = max(0, min(int(limit), remaining))
            out = []
            if limit <= 0:
                logger.info("claim_next worker %s: limit=0 (inflight=%d, max=%s)",
                            worker_id, inflight, env.get("max_concurrent_jobs"))
                self._debug("pull_limit_zero", worker_id=worker_id, inflight=inflight,
                            max=env.get("max_concurrent_jobs"))
                return out
            t = now()
            candidates = [(m.submitted_at, jid, m) for jid, m in self.jobs.items()
                          if m.status == "queued"]
            candidates.sort(key=lambda x: x[0])
            for _, jid, meta in candidates:
                if len(out) >= limit:
                    break
                if str(env.get("platform", "")).lower() != str(meta.platform).lower():
                    continue
                if meta.runtime not in runtimes:
                    continue
                payload = self._load_json(f"jobs/{jid}.json")
                if payload is None:
                    self._complete_cell_locked(meta, {
                        "job_id": meta.job_id, "exit_code": 1, "timed_out": False,
                        "category": "infra_failure", "steps": [], "filesystem_state": None,
                        "artifacts": [], "failure_reason": "payload missing"})
                    self._push_next.pop(jid, None)
                    continue
                meta.status = "claimed"
                meta.claimed_by = worker_id
                meta.claimed_worker_url = url
                meta.claimed_at = t
                meta.claim_deadline = t + meta.timeout + self.claim_buffer
                self._push_next.pop(jid, None)
                out.append(payload)
            logger.info("claim_next worker %s: claimed=%d (remaining=%d)", worker_id, len(out), remaining)
            if out:
                self._flush_state_locked()
                self._event("cells_claimed", count=len(out), mode="pull", worker_id=worker_id)
                self._debug("pull_claimed", worker_id=worker_id, count=len(out), remaining=remaining)
            if not out:
                queued_total = sum(1 for m in self.jobs.values() if m.status == "queued")
                logger.info("claim_next worker %s: 0 matchable queued cells (queued_total=%d)",
                            worker_id, queued_total)
                claimed_other = sum(1 for m in self.jobs.values() if m.status == "claimed")
                self._debug("pull_no_matchable", worker_id=worker_id, queued_total=queued_total,
                            claimed_total=claimed_other)
            return out

    def _settle_push(self, job_id: str, worker_id: int, url: str, ok: bool):
        with self.lock:
            if ok:
                self.push_failures[worker_id] = 0
                w = self.workers.get(worker_id)
                if w and w.get("url") == url:
                    w["last_seen_at"] = now()
                self._flush_state_locked()
                return
            meta = self.jobs.get(job_id)
            if (meta is not None and meta.status == "claimed" and meta.claimed_by == worker_id
                    and meta.claimed_worker_url == url):
                meta.status = "queued"
                meta.claimed_by = None
                meta.claimed_worker_url = None
                meta.claimed_at = None
                meta.claim_deadline = None
            fails = self.push_failures.get(worker_id, 0) + 1
            self.push_failures[worker_id] = fails
            self._push_next[job_id] = now() + min(60.0, 5.0 * (2 ** (fails - 1)))
            self._debug("push_failed", job_id=job_id, worker_id=worker_id, fails=fails,
                        backoff_s=min(60.0, 5.0 * (2 ** (fails - 1))),
                        unresponsive=fails >= self.max_push_failures)
            if fails >= self.max_push_failures:
                logger.error("worker %d marked unresponsive after %d consecutive push failures",
                             worker_id, fails)
                self._event("worker_unresponsive", worker_id=worker_id, failures=fails)
            self._flush_state_locked()

    # ============ matrix expansion ============
    def _expand_job(self, job: JobSubmission, batch_id: str):
        """One JobSubmission -> N cells (cartesian of matrix dims). Returns payloads."""
        base_id = job.job_id or gen_job_id()
        platforms = (job.matrix.platforms if job.matrix and job.matrix.platforms else [job.platform])
        runtimes = (job.matrix.runtimes if job.matrix and job.matrix.runtimes else [job.runtime])
        case_list = (job.matrix.stdin_cases if job.matrix and job.matrix.stdin_cases else [job.stdin])
        expanded = []
        for platform, runtime, case in product(platforms, runtimes, case_list):
            cell_bits = [platform, runtime]
            case_idx = None
            if case is not None:
                case_idx = case_list.index(case) + 1
                cell_bits.append(f"case-{case_idx}")
            cell = "/".join(cell_bits)
            cell_id = f"{base_id}#{cell}".replace(" ", "-")
            files = dict(job.files)
            files.update(job.files_variants.get(platform, {}))   # OS-specific overlay wins
            expanded.append({
                "job_id": cell_id, "base_job_id": base_id, "batch_id": batch_id, "cell": cell,
                "platform": platform, "runtime": runtime, "files": files,
                "steps": [s.model_dump() for s in sorted(job.steps, key=lambda s: s.order)] if job.steps else None,
                "entry_point": job.entry_point,
                "observe_network": job.observe_network, "dependencies": job.dependencies, "network_required": job.network_required,
                "stdin": case, "stdin_case": case_idx, "timeout": job.timeout,
                "stop_on_failure": job.stop_on_failure,
                "submitted_at": now(),
            })
        return expanded

    # ============ env-group expansion (cross-example shared env) ============
    @staticmethod
    def _group_slug(name: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name)).strip("-")[:60]
        return slug or "group"

    def _expand_group(self, grp: List[JobSubmission], batch_id: str):
        """N member jobs with the same env_group -> ONE cell whose steps run
        sequentially in ONE workdir on ONE runner. Members are ordered by
        group_order (stable, submission order breaks ties). Per-example verdicts
        come from the per-step `example` tag in the result (see contract)."""
        ordered = [j for _, j in sorted(enumerate(grp), key=lambda p: (p[1].group_order, p[0]))]
        env_group = str(ordered[0].env_group)
        platforms = {str(j.platform).lower() for j in ordered}
        if len(platforms) != 1:
            raise ValueError(f"env_group '{env_group}': members must share one platform, got {sorted(platforms)}")
        runtimes = {str(j.runtime).lower() for j in ordered}
        if len(runtimes) != 1:
            raise ValueError(f"env_group '{env_group}': members must share one runtime, got {sorted(runtimes)}")
        platform = platforms.pop()
        runtime = runtimes.pop()
        for j in ordered:
            if j.matrix and (j.matrix.platforms or j.matrix.runtimes or j.matrix.stdin_cases):
                raise ValueError(f"env_group '{env_group}': member {j.job_id or '?'} carries a matrix — "
                                 f"matrix and env_group are mutually exclusive")
        files: Dict[str, str] = {}
        for j in ordered:
            platform_files = dict(j.files)
            platform_files.update((j.files_variants or {}).get(platform, {}))
            for rel, content in platform_files.items():
                if rel.startswith("/") or ".." in Path(rel).parts:
                    raise ValueError(f"env_group '{env_group}': unsafe path '{rel}'")
                if rel in files and files[rel] != content:
                    raise ValueError(f"env_group '{env_group}': conflicting file '{rel}' "
                                     f"supplied by more than one member")
                files[rel] = content
        steps = []
        members = []
        deps: List[str] = []
        seen = set()
        total_timeout = 60.0
        for j in ordered:
            base = j.job_id or gen_job_id()
            member_steps = j.steps
            if not member_steps and j.entry_point:
                member_steps = [JobStep(name="run", entry_point=j.entry_point, timeout=j.timeout)]
            if not member_steps:
                raise ValueError(f"env_group '{env_group}': member {base} has no steps and no entry_point")
            members.append(base)
            total_timeout += j.timeout
            for dep in (j.dependencies or []):
                if dep not in seen:
                    seen.add(dep)
                    deps.append(dep)
            for s in sorted(member_steps, key=lambda s: s.order):
                d = s.model_dump()
                d["example"] = base
                if d.get("stdin") is None and j.stdin is not None:
                    d["stdin"] = j.stdin
                steps.append(d)
        slug = self._group_slug(env_group)
        cell = f"group/{slug}"
        cell_id = f"group-{slug}#{platform}/{runtime}".replace(" ", "-")
        return [{
            "job_id": cell_id, "base_job_id": f"group:{env_group}", "batch_id": batch_id,
            "cell": cell, "platform": platform, "runtime": runtime, "files": files,
            "steps": steps, "entry_point": None,
            "dependencies": deps,
            "observe_network": any(j.observe_network for j in ordered),
            "network_required": any(j.network_required for j in ordered),
            "stdin": None, "stdin_case": None, "timeout": total_timeout,
            # always run every step: early exit would starve later examples of their verdict
            "stop_on_failure": False,
            "env_group": env_group, "examples": members,
            "submitted_at": now(),
        }]

    # ============ submission ============
    def submit_batch(self, batch: BatchSubmission) -> dict:
        with self.lock:
            if not batch.jobs:
                raise ValueError("batch must contain at least one job")
            batch_id = batch.batch_id or gen_batch_id()
            if batch_id in self.batches:
                raise ValueError(f"batch_id already exists: {batch_id}")
            groups: Dict[str, List[JobSubmission]] = {}
            payloads = []
            for job in batch.jobs:
                if job.env_group:
                    groups.setdefault(str(job.env_group), []).append(job)
                else:
                    payloads.extend(self._expand_job(job, batch_id))
            for grp in groups.values():
                payloads.extend(self._expand_group(grp, batch_id))
            cell_metas = []
            for payload in payloads:
                    if payload["job_id"] in self.jobs:
                        raise ValueError(f"job_id already exists: {payload['job_id']}")
                    self._save_json(f"jobs/{payload['job_id']}.json", payload)
                    meta = JobMeta(job_id=payload["job_id"], base_job_id=payload["base_job_id"],
                                   batch_id=batch_id, cell=payload["cell"],
                                   platform=payload["platform"], runtime=payload["runtime"],
                                   timeout=payload["timeout"], submitted_at=payload["submitted_at"],
                                   stdin_case=payload["stdin_case"])
                    self.jobs[meta.job_id] = meta
                    cell_metas.append(meta)
                    self.totals["cells"] += 1
            self.batches[batch_id] = {
                "batch_id": batch_id, "submitted_at": now(), "status": "pending",
                "completed_at": None, "job_ids": [m.job_id for m in cell_metas],
            }
            self.totals["batches"] += 1
            for m in cell_metas:
                self._push_next[m.job_id] = 0.0
            self._flush_state_locked()
            self._event("batch_submitted", batch_id=batch_id, cells=len(cell_metas))
            self._debug("batch_submitted", batch_id=batch_id, cells=len(cell_metas))
            self._wake()
            return self._batch_public_locked(batch_id)

    # ============ worker lifecycle ============
    @staticmethod
    def _worker_urls(w: dict) -> List[str]:
        urls = w.get("urls") or []
        if w.get("url") and w["url"] not in urls:
            urls = [w["url"]] + urls
        return urls or [w.get("url", "")]

    def register_worker(self, worker_id: int, url: str, environment: dict,
                        urls: Optional[List[str]] = None):
        """Returns (public_view, old_url_to_supersede|None)."""
        with self.lock:
            prev = self.workers.get(worker_id)
            old_url = prev.get("url") if prev else None
            superseded = bool(prev and prev.get("url") != url)
            all_urls = urls or [url]
            if url not in all_urls:
                all_urls = [url] + list(all_urls)
            self.workers[worker_id] = {
                "worker_id": worker_id, "url": url, "urls": all_urls,
                "environment": environment,
                "registered_at": now(), "last_seen_at": now(), "reported_done": False,
                "pull_mode": url.startswith("pull://")}
            self.push_failures[worker_id] = 0
            # a fresh runner may match everything queued so far
            for jid, meta in self.jobs.items():
                if meta.status == "queued":
                    self._push_next.setdefault(jid, 0.0)
            self._flush_state_locked()
            self._event("worker_register", worker_id=worker_id, superseded=superseded)
            self._debug("worker_register", worker_id=worker_id, urls=len(all_urls),
                        superseded=superseded, pull_mode=bool(url.startswith("pull://")),
                        platform=(environment or {}).get("platform"))
            self._wake()
            return self._worker_public(worker_id), (old_url if superseded else None)

    def _worker_public(self, worker_id: int):
        w = self.workers.get(worker_id)
        if not w:
            return None
        return {"worker_id": worker_id, "environment": w["environment"],
                "registered_at": iso(w["registered_at"]), "last_seen_at": iso(w["last_seen_at"]),
                "status": self._worker_status(worker_id),
                "last_heartbeat_at": iso(w.get("last_heartbeat_at")),
                "last_heartbeat_ok_at": iso(w.get("last_heartbeat_ok_at")),
                "last_heartbeat_ok": w.get("last_heartbeat_ok"),
                "heartbeat_failures": w.get("heartbeat_failures", 0)}

    def _worker_status(self, worker_id: int):
        w = self.workers.get(worker_id)
        if not w:
            return "unknown"
        if w.get("reported_done"):
            return "draining"
        if self.push_failures.get(worker_id, 0) >= self.max_push_failures:
            return "unresponsive"
        if any(j.status == "claimed" and j.claimed_by == worker_id for j in self.jobs.values()):
            return "busy"
        return "idle"

    def report_result(self, worker_id: int, url: str, result: ResultObject):
        with self.lock:
            meta = self.jobs.get(result.job_id)
            if meta is None:
                raise KeyError("cell not found")
            if meta.status == "complete":
                # duplicate delivery ⇒ duplicate report; the first result already
                # recorded and counted — swallow quietly, do not double-count
                self._event("result_duplicate_ignored", job_id=meta.job_id,
                            worker_id=worker_id)
                return {"already_recorded": True}
            w = self.workers.get(worker_id)
            known = set(self._worker_urls(w)) if w else set()
            if meta.claimed_by != worker_id or (url not in known and url != meta.claimed_worker_url):
                raise PermissionError("cell not claimed by this worker instance")
            self._complete_cell_locked(meta, result.model_dump())
            self.push_failures[worker_id] = 0
            w = self.workers.get(worker_id)
            if w and url in self._worker_urls(w):
                w["last_seen_at"] = now()
            return {"already_recorded": False}

    def _complete_cell_locked(self, meta: JobMeta, result: dict):
        if meta.status == "complete":
            # defensive: unreachable via report_result's pre-check, but blocks
            # any future path from double-counting totals/batch completion
            self._event("cell_complete_duplicate_ignored", job_id=meta.job_id)
            return
        self._save_json(f"results/{meta.job_id}.json", result)
        meta.status = "complete"
        meta.completed_at = now()
        meta.claimed_by = None
        meta.claimed_worker_url = None
        meta.claimed_at = None
        meta.claim_deadline = None
        self.totals["completed"] += 1
        self._finalize_batches_locked()
        self._debug("cell_complete", job_id=meta.job_id, category=(result or {}).get("category"),
                    batch_id=meta.batch_id)
        self._flush_state_locked()
        self._event("cell_completed", job_id=meta.job_id, category=result.get("category"))

    def report_done(self, worker_id: int, url: str):
        with self.lock:
            released = []
            w = self.workers.get(worker_id)
            if w and url in self._worker_urls(w):
                w["reported_done"] = True
                w["last_seen_at"] = now()
                for meta in self.jobs.values():
                    if meta.status == "claimed" and meta.claimed_by == worker_id:
                        self._abandon_cell_locked(meta, "worker reported done")
                        released.append(meta.job_id)
            self._flush_state_locked()
            self._debug("worker_done", worker_id=worker_id, released=len(released))
            self._wake()
            return released

    # ============ randomized heartbeat ============
    def _heartbeat_tick(self):
        if self.heartbeat_window <= 0:
            return
        t = now()
        if self._heartbeat_window_start == 0.0:
            self._heartbeat_window_start = (t // self.heartbeat_window) * self.heartbeat_window
        if t >= self._heartbeat_window_start + self.heartbeat_window:
            # roll to the CURRENT window (snap, don't step) — fresh dues, fresh offsets
            self._heartbeat_window_start = (t // self.heartbeat_window) * self.heartbeat_window
            self._heartbeat_due.clear()
            with self.lock:
                self._heartbeat_done.clear()
            logger.info("heartbeat: new window, %d worker(s) to schedule", len(self.workers))
        span = max(1, int(self.heartbeat_window))
        due_now = []
        with self.lock:
            for key, w in self.workers.items():
                try:
                    wid = int(w.get("worker_id", key))
                except (TypeError, ValueError):
                    continue
                if w.get("pull_mode") or w.get("reported_done"):
                    continue                              # pull workers check in by polling
                if wid in self._heartbeat_done or wid in self._heartbeat_inflight:
                    continue
                if wid not in self._heartbeat_due:
                    # os.urandom-backed (secrets) — every worker its own offset,
                    # every window different: irregular, never in lockstep
                    self._heartbeat_due[wid] = self._heartbeat_window_start + secrets.randbelow(span)
                elif t >= self._heartbeat_due[wid]:
                    due_now.append(wid)
            for wid in due_now:
                self._heartbeat_due.pop(wid, None)
                self._heartbeat_inflight.add(wid)
        for wid in due_now:
            w = self.workers.get(wid)
            urls = self._worker_urls(w) if w else []
            urls = [u for u in urls if u.startswith(("http://", "https://"))]
            if not urls:
                with self.lock:
                    self._heartbeat_inflight.discard(wid)
                    self._heartbeat_done.add(wid)
                continue
            threading.Thread(target=self._heartbeat_ping, args=(wid, urls),
                             name=f"hb-{wid}", daemon=True).start()

    def _heartbeat_ping(self, worker_id: int, urls: List[str]):
        ok = False
        for u in urls:                                # same tunnel order as pushes
            try:
                req = urllib.request.Request(u.rstrip("/") + "/health", method="GET")
                req.add_header("Authorization", f"Bearer {self.push_bearer}")
                with urllib.request.urlopen(req, timeout=self.heartbeat_timeout) as resp:
                    if resp.status == 200:
                        ok = True
                        break
            except Exception as e:
                # never log the URL; class name only
                logger.info("heartbeat to worker %d: %s", worker_id, e.__class__.__name__)
        with self.lock:
            w = self.workers.get(worker_id)
            if w is not None:
                w["last_heartbeat_at"] = now()
                w["last_heartbeat_ok"] = ok
                if ok:
                    w["last_heartbeat_ok_at"] = now()
                    w["heartbeat_failures"] = 0
                else:
                    w["heartbeat_failures"] = int(w.get("heartbeat_failures", 0)) + 1
                self._debug("heartbeat", worker_id=worker_id, ok=ok,
                            failures=int(w.get("heartbeat_failures", 0)))
            self._event("worker_heartbeat", worker_id=worker_id, ok=ok)
            self._flush_state_locked()
            self._heartbeat_inflight.discard(worker_id)
            self._heartbeat_done.add(worker_id)
        logger.info("heartbeat to worker %d: %s", worker_id, "ok" if ok else "FAILED")

    # ============ expiry / retention ============
    def _reap_worker_locked(self, worker_id, reason: str):
        """Failsafe: drop a stale worker record entirely.

        A worker that missed HEARTBEAT_MAX_MISSES consecutive heartbeats, or a
        reported_done worker whose grace period elapsed (or that was loaded from
        disk with last_seen_at == 0 after a reboot), is removed from the registry
        so it can never wedge claim eligibility again. Its in-flight cells are
        requeued for someone else. The runner re-registers fresh next boot."""
        w = self.workers.pop(worker_id, None)
        if w is None:
            return
        released = []
        for meta in self.jobs.values():
            if meta.status == "claimed" and meta.claimed_by == worker_id:
                self._abandon_cell_locked(meta, f"worker reaped ({reason})")
                released.append(meta.job_id)
        self.push_failures.pop(worker_id, None)
        self._heartbeat_due.pop(worker_id, None)
        self._heartbeat_done.discard(worker_id)
        self._heartbeat_inflight.discard(worker_id)
        logger.warning("reaped worker %s (%s); requeued %d claimed cell(s)",
                       worker_id, reason, len(released))
        self._event("worker_reaped", worker_id=worker_id, reason=reason, released=len(released))
        self._debug("worker_reaped", worker_id=worker_id, reason=reason, released=len(released))

    def _abandon_cell_locked(self, meta: JobMeta, reason: str):
        if meta.retry_count >= self.max_retries:
            self._complete_cell_locked(meta, {
                "job_id": meta.job_id, "exit_code": 1, "timed_out": False,
                "category": "infra_failure", "steps": [], "filesystem_state": None,
                "artifacts": [],
                "failure_reason": f"abandoned >{self.max_retries} times ({reason})"})
            return
        meta.retry_count += 1
        meta.status = "queued"
        meta.claimed_by = None
        meta.claimed_worker_url = None
        meta.claimed_at = None
        meta.claim_deadline = None
        meta.last_abandon_reason = reason
        self._push_next[meta.job_id] = now()
        self._wake()

    def _expire_claims_locked(self):
        t = now()
        changed = False
        for meta in self.jobs.values():
            if meta.status == "claimed" and meta.claim_deadline and t >= meta.claim_deadline:
                self._abandon_cell_locked(meta, "claim timeout")
                changed = True
        if changed:
            self._wake()

    def _sweep_locked(self, force: bool = False):
        t = now()
        for wid, w in list(self.workers.items()):
            fails = int(w.get("heartbeat_failures", 0))
            done = bool(w.get("reported_done"))
            ls = w.get("last_seen_at") or 0
            if fails >= self.heartbeat_max_misses:
                self._reap_worker_locked(wid, f"{fails} consecutive heartbeat misses")
            elif done and (ls == 0 or (t - ls) > self.reported_done_grace):
                self._reap_worker_locked(wid, "reported done")
        for jid, meta in list(self.jobs.items()):
            if meta.status == "complete" and meta.completed_at and (t - meta.completed_at) > self.retention_seconds:
                self._delete_cell_files(jid)
                del self.jobs[jid]
        for rid, b in list(self.batches.items()):
            consumed = b.get("consumed_at")
            if consumed:
                ref, ttl = consumed, self.consumed_retention
            else:
                ref, ttl = b.get("completed_at") or b["submitted_at"], self.retention_seconds
            if ref and (t - ref) > ttl:
                self._delete_batch_locked(rid)
        # artifacts
        adir = self._p("artifacts")
        for meta_path in adir.glob("*.json"):
            meta = self._load_json(f"artifacts/{meta_path.name}")
            if meta and (t - meta.get("created_at", t)) > self.retention_seconds:
                aid = meta["artifact_id"]
                self._p(f"artifacts/{aid}.bin").unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)

    def _delete_cell_files(self, jid):
        self._p(f"jobs/{jid}.json").unlink(missing_ok=True)
        self._p(f"results/{jid}.json").unlink(missing_ok=True)

    # ============ batches ============
    def _batch_public_locked(self, batch_id: str):
        b = self.batches[batch_id]
        results = []
        completed = 0
        for jid in b["job_ids"]:
            meta = self.jobs.get(jid)
            if meta is None:
                results.append({"job_id": jid, "status": "missing"})
                continue
            item = {"job_id": jid, "status": meta.status, "cell": meta.cell,
                    "platform": meta.platform, "runtime": meta.runtime,
                    "stdin_case": meta.stdin_case}
            if meta.status == "complete":
                completed += 1
                item["result"] = self._load_json(f"results/{jid}.json")
            results.append(item)
        return {
            "batch_id": batch_id, "status": b["status"],
            "submitted_at": iso(b["submitted_at"]),
            "completed_at": iso(b.get("completed_at")),
            "job_count": len(b["job_ids"]),
            "completed_job_count": completed,
            "remaining": len(b["job_ids"]) - completed,
            "results": results,
        }

    def _finalize_batches_locked(self):
        for rid, b in self.batches.items():
            if b["status"] == "pending":
                if all(self.jobs.get(jid) is not None and self.jobs[jid].status == "complete" for jid in b["job_ids"]):
                    b["status"] = "complete"
                    b["completed_at"] = now()
                    self._event("batch_complete", batch_id=rid)

    def get_batch(self, batch_id: str, consume: bool = False):
        with self.lock:
            if batch_id not in self.batches:
                return None
            self._finalize_batches_locked()
            public = self._batch_public_locked(batch_id)
            if consume and public["status"] == "complete":
                # give the result back but KEEP storing it for
                # CONSUMED_RETENTION_SECONDS (default 1800) afterwards;
                # the background sweep purges it once that window passes
                if not self.batches[batch_id].get("consumed_at"):
                    self.batches[batch_id]["consumed_at"] = now()
                    self._event("batch_consumed", batch_id=batch_id)
                    self._flush_state_locked()
                    self._wake()
            return public

    def cancel_batch(self, batch_id: str):
        with self.lock:
            if batch_id not in self.batches:
                return None
            b = self.batches[batch_id]
            released = []
            for jid in b["job_ids"]:
                meta = self.jobs.get(jid)
                if meta and meta.status == "queued":
                    self._delete_cell_files(jid)
                    del self.jobs[jid]
                    self._push_next.pop(jid, None)
                    released.append(jid)
            del self.batches[batch_id]
            self._flush_state_locked()
            self._wake()
            self._event("batch_cancelled", batch_id=batch_id, released=len(released))
            return {"status": "cancelled", "batch_id": batch_id, "released_job_ids": released,
                    "note": "claimed cells will fail claim-check on report and be discarded"}

    def _delete_batch_locked(self, batch_id: str):
        b = self.batches.pop(batch_id, None)
        if not b:
            return
        for jid in b["job_ids"]:
            self.jobs.pop(jid, None)
            self._push_next.pop(jid, None)
            self._delete_cell_files(jid)
        self._flush_state_locked()
        self._event("batch_consumed", batch_id=batch_id)

    # ============ artifacts ============
    def store_artifact(self, batch_hint: Optional[str], job_hint: Optional[str],
                       rel_path: str, kind: Optional[str], content_type: Optional[str],
                       data: bytes) -> dict:
        sha = hashlib.sha256(data).hexdigest()
        job = job_hint or "unknown"
        adir = self._p("artifacts")
        for meta_path in adir.glob("*.json"):
            m = self._load_json(f"artifacts/{meta_path.name}")
            if (m and m.get("job_id") == job and m.get("path") == rel_path
                    and m.get("sha256") == sha):
                self._event("artifact_deduped", artifact_id=m["artifact_id"],
                            job_id=job, size=m.get("size"))
                return m   # identical bytes already stored for this cell+path
        ext = Path(rel_path).suffix.lower()
        meta = ArtifactMeta(
            artifact_id=artifact_id(), batch_id=batch_hint or "unknown", job_id=job_hint or "unknown",
            path=rel_path, kind=kind or KIND_BY_EXT.get(ext, "file"),
            content_type=content_type or CT_BY_EXT.get(ext, "application/octet-stream"),
            size=len(data), sha256=hashlib.sha256(data).hexdigest(), created_at=now())
        (self.root / "artifacts" / f"{meta.artifact_id}.bin").write_bytes(data)
        self._save_json(f"artifacts/{meta.artifact_id}.json", meta.model_dump())
        self._event("artifact_stored", artifact_id=meta.artifact_id, job_id=meta.job_id, size=meta.size)
        return meta.model_dump()

    def get_artifact(self, artifact_id: str):
        meta = self._load_json(f"artifacts/{artifact_id}.json")
        if not meta:
            return None, None
        return meta, self.root / "artifacts" / f"{artifact_id}.bin"

    # ============ admin ============
    def get_status(self):
        with self.lock:
            self._finalize_batches_locked()
            queued = sum(1 for j in self.jobs.values() if j.status == "queued")
            claimed = sum(1 for j in self.jobs.values() if j.status == "claimed")
            complete = sum(1 for j in self.jobs.values() if j.status == "complete")
            pending = sum(1 for b in self.batches.values() if b["status"] == "pending")
            return {
                "uptime_seconds": now() - self.start_time,
                "schema": SCHEMA,
                "totals": self.totals,
                "jobs_by_status": {"queued": queued, "claimed": claimed, "complete": complete},
                "pending_batches": pending,
                "workers": [self._worker_public(wid) for wid in self.workers],
                "retention_seconds": self.retention_seconds,
            }
