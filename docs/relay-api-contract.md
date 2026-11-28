# Relay v4 API Contract — complete reference

Base URL: `https://<your-space>.hf.space/dataset_verification`
Auth: `Authorization: Bearer <key>` on every endpoint except `GET /dataset_verification/health`.
Content type: `application/json` (except artifact upload/download, which are raw bytes).
Schema version: `4` (see `GET /dataset_verification/health` → `schema`).

---

## 0. Auth model — two keys, two audiences

| Key | Space secret | Holder | Can do | Can NOT do |
|---|---|---|---|---|
| **AGENT_API_KEY** | `AGENT_API_KEY` | Agents / desktop tooling / you | Submit batches, read batch results, download artifacts, view redacted worker status, cancel batches | Claim jobs, report results, act as a runner |
| **RUNNER_API_KEY** | `RUNNER_API_KEY` | Runner workflows ONLY (and the relay→runner hop) | Register, accept pushed jobs, report results, upload artifacts, request `/worker/done` | Submit jobs, read other agents' batches, see other batches |
| *(none)* | — | anyone | `GET /dataset_verification/health` | everything else (401) |

The **same** `AGENT_API_KEY` / `RUNNER_API_KEY` values must be set as Space secrets
(the relay) and as GitHub Actions secrets (runners) — see `docs/deploy.md`.

Rules, enforced by construction:
- Runners never get `HF_TOKEN` — job code can't reach the dataset bucket.
- Runners never see the agent key — job code can't read other batches.
- Agents never see the runner key — a buggy agent can't impersonate a runner.
- The relay also presents `RUNNER_API_KEY` *to* the runner when pushing a job
  (`POST <tunnel>/job`) and when signaling supersede (`POST <tunnel>/shutdown`) —
  the runner rejects anything else with 401.
- Each key is single-purpose and revocable independently.

## 1. Data model

**Batch** — one submission. `{batch_id, jobs[], status: pending|complete, submitted_at,
completed_at, job_count}`. Retention: 3 h after completion (then purged).

**Job → Cells** — a job with `matrix: {platforms[], runtimes[], stdin_cases[]}` expands
cartesian at submit into **cells**. Cell id: `<job_id>#<platform>/<runtime>[/case-N]`.
Plain jobs are cells with suffix `#<platform>/<runtime>`. Cells are the executable unit;
the scheduler never splits a job below cell granularity.

**Files** — `files{}` base + `files_variants{platform: {...}}` overlay (overlay wins).
Paths must be relative POSIX (`a/b.py`); absolute and `..` segments are rejected.

**Steps** — `steps[]` execute sequentially in ONE workdir + ONE venv. Per-step
`timeout`, `dependencies` (pip). `stop_on_failure` (default true) stops the chain on
first non-success. Single-step jobs can just set `entry_point`.

**Artifacts** — anything written by the job under `outputs/` is uploaded by the runner
(`POST /worker/artifact`) and fetched by agents byte-exact (`GET /desktop/artifact/{id}`,
`X-Artifact-SHA256` integrity). kinds: `image|audio|file`; TTL 3 h.

## 2. Endpoints — agent side

### POST /desktop/batch
Submit work. Whole batch gets ONE id.
```json
→ {"batch_id": "batch_9f…", "jobs": [{ "platform": "linux", "runtime": "python-3.12",
      "files": {"main.py": "print('hi')"}, "entry_point": "python main.py",
      "matrix": {"platforms": ["linux","windows"], "runtimes": ["python-3.12","python-3.13"],
                 "stdin_cases": ["1\n", "2\n"]},
      "timeout": 60 }]}
← 200 {"batch_id": "batch_e2e0001", "status": "pending", "job_count": 8,
        "completed_job_count": 0, "remaining": 8, "results": [ …one row per cell… ]}
   409 duplicate batch_id · 422 malformed body
```
`batch_id` is caller-supplied (idempotency: resubmitting the same id → 409, safe).

### GET /desktop/batch/{batch_id}
```
← 200 {"batch_id": "…", "status": "pending|complete",
       "job_count": 8, "completed_job_count": 5, "remaining": 3,
       "results": [{"job_id": "job_x#linux/python-3.12/case-1", "status": "complete",
                    "cell": "…", "platform": "linux", "runtime": "python-3.12",
                    "result": {"exit_code": 0, "timed_out": false, "category": "success",
                               "steps": [{"name": "run", "stdout": "…", "stderr": "",
                                          "exit_code": 0, "timed_out": false}],
                               "filesystem_state": {"outputs/x.png": "b64:…"},
                               "artifacts": [{"artifact_id": "art_…", "path": "outputs/x.png",
                                               "kind": "image", "size": 1234,
                                               "sha256": "…"}]}} …]}
   ?consume=true → after serving status=complete, relay DELETES the batch (preferred)
   404 unknown id (also: expired by TTL)
```

### GET /desktop/artifact/{artifact_id}
Raw bytes; `Content-Type`, `X-Artifact-Kind`, `X-Artifact-SHA256` headers. Agent verifies
sha256 against the value from the cell result. 404 = expired.

### GET /desktop/status
```
← 200 {"uptime_seconds": 42, "schema": 4,
       "totals": {"batches": …, "cells": …, "completed": …},
       "jobs_by_status": {"queued": n, "claimed": n, "complete": n},
       "pending_batches": n,
       "workers": [{"worker_id": 1, "environment": {…}, "registered_at": "…",
                    "last_seen_at": "…", "status": "idle|busy|draining|unresponsive"}],
       "retention_seconds": 10800}
```
Per-worker **tunnel URLs are never returned** — status is safe to read with the agent key.

### DELETE /desktop/batch/{batch_id}
Cancels queued cells and drops the batch. Claimed cells will fail the claim-check on
report (409) and be discarded. For stuck batches.

## 3. Endpoints — runner side (and the relay→runner hop)

### POST /worker/register
```json
→ {"worker_id": 1, "url": "https://<rand>.trycloudflare.com",
   "environment": {"platform": "linux", "os_version": "ubuntu-latest",
                   "runtimes": ["python-3.10","python-3.11","python-3.12","python-3.13", …],
                   "max_concurrent_jobs": 4, "notes": "v4-push"}}
← 200 {"worker_id": 1, "environment": {…}, "registered_at": "…",
       "last_seen_at": "…", "status": "idle|busy|draining|unresponsive"}
   422 url fails validation (see below) · 401 wrong key
```
- `url` must be `https://` with a host ending in `.trycloudflare.com`
  (override/disable via Space env `PUSH_URL_HOST_SUFFIX`; `*` disables for dev).
- Re-registration with the same `worker_id` but a NEW `url` **supersedes** the old
  generation: the old URL is forgotten for scheduling and receives a best-effort
  `POST /shutdown` so it drains immediately.

### Relay → Runner: POST {url}/job
The relay claims a cell atomically, then pushes the cell payload:
```json
→ 202 {"accepted": true, "job_id": "job_x#linux/python-3.12/case-1"}
→ 503 {"draining": true}        # runner is superseded/shutting down — claim rolls back
```
Payload: `{"job_id","batch_id","cell","platform","runtime","files","steps","stdin",…}`
(Auth: `Authorization: Bearer RUNNER_API_KEY` — the runner verifies it.)

### Relay → Runner: POST {url}/shutdown   (best effort)
Tells a superseded generation to stop accepting work and drain. Runner replies 200.

### POST /worker/result?worker_id&url
Body = `ResultObject`: `{job_id, exit_code, timed_out, category, steps[], filesystem_state?,
artifacts[], failure_reason?}`.
- `404` unknown cell · `409` not claimed by this instance (e.g. after supersede/cancel).
- `category`: `success | timeout | dependency_install_failed | infra_failure | checker_error | not_applicable`.

### POST /worker/artifact?job_id&batch_id&path&kind&content_type
Raw bytes body → stored on disk, returns `{artifact_id, size, sha256, kind, …}`.
Runner then includes the ref in its result. No size constants (streamed).

### POST /worker/done
`{worker_id, url}` → `{"released_job_ids": […]}` — marks the worker draining and
requeues its unfinished claims. Called by the runner in its `finally` block, and by
`/shutdown` handling indirectly.

## 4. Lifecycle & failure semantics

1. Agent submits batch → cells `queued` in the index (payload on disk).
2. Registered runner's tunnel URL is a push target; the relay claims matchable cells
   atomically and POSTs them.
3. Claimed cell runs in a disposable venv; `outputs/` → artifacts; filesystem diff computed.
4. On result: cell `complete`, batch counters move; at 100% → batch `complete`.
5. **Crash** (runner or Space dies): claimed cells past their deadline → requeued
   (≤3 retries, then `infra_failure` verdict). Space reboot requeues immediately.
6. **Push failure** (tunnel down / 202 never arrives): claim rolls back to `queued`,
   exponential backoff per worker; after 3 consecutive failures the worker is
   `unresponsive` and skipped until re-registered.
7. **Supersede** (new 6-hour generation registers): old URL forgotten for scheduling
   + best-effort `/shutdown`; in-flight cells finish or their deadline requeues.
8. **TTL**: 3 h after completion, batches/cells/artifacts/payloads are purged.
9. **Restart**: index rebuilt from disk; claimed→queued; orphans reconciled. Verified
   by `space/tests/e2e_test.py` (SIGKILL → reboot → requeue → completed).

## 5. Limits & guarantees

- No request-size or batch-size caps (disk is the limit; failure is loud).
- Cell claim deadline = `timeout + 60 s`; max 3 requeues.
- Step timeout default 60 s; batch verify jobs should use ≤ 900 s to fit runner buffers.
- Retention 3 h. The relay is NOT durable storage; agents must fetch results
  (consume=true) and artifacts within 3 h.
- Idempotency: caller-supplied `batch_id`/`job_id`; resubmission is safe (409).
- Ordering: FIFO by `submitted_at` among eligible cells; least-loaded runner wins ties.
- Exactly-once is *not* guaranteed across crashes — cells may re-execute; verdicts
  are content-checked by the agent, and idempotency keys (`batch_id`) prevent
  duplicate batches.

## 6. Cheat sheet

```bash
# agent
curl -X POST $RELAY/desktop/batch -H "Authorization: Bearer $AGENT_API_KEY" \
     -d '{"jobs":[{"platform":"linux","runtime":"python-3.12","files":{"main.py":"print(1)"},"entry_point":"python main.py","timeout":60}]}'
curl "$RELAY/desktop/batch/<batch_id>?consume=true" -H "Authorization: Bearer $AGENT_API_KEY"
curl "$RELAY/desktop/artifact/<art_id>" -H "Authorization: Bearer $AGENT_API_KEY" --output out.png
# runner (normally automated by .github/workflows/runner_*.yml)
curl -X POST $RELAY/worker/register -H "Authorization: Bearer $RUNNER_API_KEY" \
     -d '{"worker_id":1,"url":"https://<rand>.trycloudflare.com","environment":{"platform":"linux","os_version":"ubuntu-latest","runtimes":["python-3.12"],"max_concurrent_jobs":4}}'
```
