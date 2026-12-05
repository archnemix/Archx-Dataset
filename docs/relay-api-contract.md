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

**Steps** — `steps[]` execute sequentially in ONE workdir + ONE environment.
Per-step `timeout`, `dependencies`. `stop_on_failure` (default true) stops the chain
on first non-success. Single-step jobs can just set `entry_point`.

**Ordered entry points.** Give each command its own `steps[]` entry. Optional integer
`order` sorts within a member (ascending, default zero, stable ties); `group_order`
sorts the examples. For a long-running app set `service_ready_file: "port.txt"`
on its launch step. Bind to loopback port 0, then publish the chosen port in that
new file (atomically) once ready. Later steps can run tests or a screenshot tool;
write deliverables under `outputs/`. Startup waits at most the step timeout; the
runner cleans up the service at the end. A successful launch is not a passing app test.

**Network evidence (all three OSes).** Opt in with `observe_network: true` on a job
(including its job-level installs) or a step. In a shared group a job-wide opt-in
covers the shared cell. `steps[].network_report` has one record per command invocation,
with phase `install`, `execute`, or `service` (monitored through cleanup);
`result.install_network_report` covers `job_install`. Each record includes schema
version, elapsed milliseconds, successful process samples, inspection errors,
and three independent flags: a peer socket was sampled, CPython attempted an
INET connect/sendto, or CPython's HTTP client attempted a send. The private pilot
ledger joins these reports to the sample/cell ID and platform; Git receipts remain
counts and hashes. No endpoints, request data, packet contents, or command lines.

The portable backend samples [psutil process trees and INET sockets](https://github.com/giampaolo/psutil/blob/master/docs/api.rst)
and supplements them with [CPython audit events](https://docs.python.org/3/library/audit_events.html)
via a temporary, per-invocation `sitecustomize`. `observed` is positive evidence,
**not** proof of a successful HTTP exchange: sockets can be loopback or inbound.
`not_observed` is not proof of offline execution; native short-lived sockets,
unconnected UDP, detached children and Python ignoring site initialization can be
missed. `unavailable` means neither backend collected evidence. These are diagnostics
for cooperative jobs, not tamper-proof security labels. Linux additionally retains
the existing `connect_syscalls` summary for foreground steps. Never sum socket
samples as request counts; no global packet capture or egress enforcement is used.

**Env groups (cross-example compatibility)** — jobs carrying the SAME
`env_group` string are bundled by the relay at submit time into ONE cell
(`group/<slug>#<platform>/<runtime>`) executed on ONE runner in ONE shared
workdir. Members are ordered by `group_order` (ascending; submission order
breaks ties). Files are MERGED (a relpath supplied twice with different content
⇒ `409`); steps are CONCATENATED in member order with per-step `example` set to
the owning member's `job_id`; dependencies are the ordered union; every member
contributes its own verdict via its steps. Members must share ONE `platform` and
ONE `runtime` and may NOT carry a `matrix` (mutually exclusive). The group cell
always runs to completion (`stop_on_failure` forced off) so no member is starved
of its verdict. A member's artifacts land under `outputs/` as usual; the result's
per-step `example` tags attribute stdout/stderr/exit code to each example.
Example results are NOT auto-split per example — the integrator groups steps by
their `example` key when scoring (a member passes iff ALL its steps pass).
Use this for: example A creates a file that example B reads, or any N-way
co-execution you need to verify in one environment.

**Dependencies** — job-level (`dependencies[]`) and per-step (`steps[].dependencies[]`)
are installed **inside the cell's own environment**, never into shared base images:
`pip` (Python), `npm install --no-save` (Node), `go get` (Go, initializes `go.mod` if
absent), `cargo add` (Rust, initializes `Cargo.toml` if absent). Java, .NET, Swift and
Kotlin resolve through the project's build file (`pom.xml` / `build.gradle` / `*.csproj` /
`Package.swift`) — submit the build file and a restore/build step; an unsupported dependency list fails instead of silently succeeding.

**Environment identity** — every cell executes in a **fresh temporary directory**.
Steps of one cell SHARE that environment (workdir + copied base venv). If two sets of
files must run in **different** environments, they belong in **different cells** —
separate jobs, or one job with a `matrix:` (`platforms × runtimes × stdin_cases`),
each cell getting its own fresh copy. Same-environment and different-environment
selection is expressed purely at the job/matrix level; there is no per-file switch.

**Runtime selection** — the `runtime` field is OPTIONAL. Resolution order:
1. explicit `runtime` tag on the job (case-insensitive, lowercased);
2. inference from file extensions in `files{}` (+ `files_variants{}`):
   `.py`→`python-3.12` · `.js/.mjs/.cjs/.jsx/.ts/.mts/.cts/.tsx/.html/.css/.scss`→`node-22` ·
   `.java`→`java-21` · `.c/.h/.cc/.cpp/.cxx/.hpp/.hh/.s`→`gcc-14` · `.cs`→`dotnet-8` ·
   `.asm`→`nasm` · `.rs`→`rust-stable` · `.go`→`go-1.23` · `.swift`→`swift-6` ·
   `.kt/.kts`→`kotlin-2` · `.rb`→`ruby-3.3` · `.php`→`php-8.3`
   (majority wins; a tie among languages ⇒ ambiguous ⇒ 422);
3. the relay's `DEFAULT_RUNTIME` environment variable, if configured — otherwise the
   job is rejected `422` (mixed/unrecognizable files are never silently executed as
   the wrong language).
Availability per OS: every tag above is wired on **linux**. On **macOS** every tag works
too (`swift-6` via Xcode, `gcc-14` via brew, `nasm` via brew — nasm emits x86-64/macho64
only; on Apple Silicon prefer `.s`+`gcc-14` for native arm64 output). Windows installs WinLibs GCC/G++ 14, Swift.Toolchain 6, NASM and FFmpeg before advertising them.
The common default inventory on **each OS** is Python 3.10–3.14, Node 22 (JS; TS/JSX/web assets need their project tooling), Java 21, Kotlin 2, .NET 6/8 (C#), Go 1.23, Rust stable, Swift 6, Ruby 3.3, PHP 8.3, C/C++/GAS (GCC 14), NASM and FFmpeg (media tool).
Select via `runtime`, not a filename or an OS-specific runner ID.

Inference lives in ONE place: `space/projects/dataset_verification/languages.py`;
the runner workflows (`RUNTIME_TAGS`), `config/runner_budget.yaml` and this table
must stay in sync with it. Explicit tags always win and are not rewritten.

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
   409 duplicate batch_id · 422 malformed body, unresolvable/ambiguous runtime
```
`runtime` may be omitted — see **Runtime selection** in §1. Matrix cells all carry
the (explicit or inferred) runtime.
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
                   "max_concurrent_jobs": 15, "notes": "v4-push"}}
← 200 {"worker_id": 1, "environment": {…}, "registered_at": "…",
       "last_seen_at": "…", "status": "idle|busy|draining|unresponsive"}
   422 url fails validation or worker_id outside linux 1-20 / macOS 21-40 / Windows 41-50 · 401 wrong key
```
- `url` must be `https://` with a host ending in `.trycloudflare.com`
  (override/disable via Space env `PUSH_URL_HOST_SUFFIX`; `*` disables for dev).
  A direct/non-tunnel URL may be registered only by narrowing `PUSH_URL_HOST_SUFFIX`
  to that host's suffix — arbitrary host/port exposure is not possible by design.
- `worker_id` is bound to an OS **permanently** once submitted: the relay rejects
  `422` any registration whose ID falls outside the reserved ranges —
  **linux 1–20 · macOS 21–40 · Windows 41–50** — or whose claimed platform is not
  the one the range is reserved for. Re-registering an ID for a different OS is a 422.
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

**`entry_point` is split into argv — there is NO shell.** `a && b` is parsed as one
invalid argv, not two commands. Multi-command work = multiple `steps[]` entries
(they run sequentially in the same workdir). Assembly: 3 steps, e.g.
`nasm -f elf64 x.asm -o x.o` → `ld x.o -o x` → `./x` on linux;
`nasm -f win64 x.asm -o x.o` → `gcc x.o -nostdlib -lkernel32 -o x.exe` → `x.exe` on Windows;
`clang x.s -o x` → `./x` for arm64 GAS on macOS. Single-file vs multi-file is invisible
to the runner — `files{}` maps relpaths (subdirectories included) into the workdir.

**Env-group payload** (see §1) additionally carries: `env_group`, `examples`
(ordered member base job_ids), `"base_job_id": "group:<env_group>"`, and each step in
`steps[]` carries `"example": "<member_job_id>"`. Results therefore attribute
stdout/stderr/exit/timed_out per example.

### Relay → Runner: POST {url}/shutdown   (best effort)
Tells a superseded generation to stop accepting work and drain. Runner replies 200.

### POST /worker/result?worker_id&url
Body = `ResultObject`: `{job_id, exit_code, timed_out, category, steps[], filesystem_state?,
artifacts[], failure_reason?}`. `steps[]` entries are `{name, stdout, stderr, exit_code,
timed_out, category}` plus `"example": "<member_job_id>"` inside env-group cells.
- `404` unknown cell · `409` not claimed by this instance (e.g. after supersede/cancel).
- `category`: `success | timeout | dependency_install_failed | infra_failure | checker_error | not_applicable`.
  (`dependency_install_failed` covers all dependency ecosystems now — pip, npm, go get, cargo add.)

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
     -d '{"jobs":[{"platform":"linux","files":{"main.py":"print(1)"},"entry_point":"python main.py","timeout":60}]}'   # runtime inferred: python-3.12
curl "$RELAY/desktop/batch/<batch_id>?consume=true" -H "Authorization: Bearer $AGENT_API_KEY"
curl "$RELAY/desktop/artifact/<art_id>" -H "Authorization: Bearer $AGENT_API_KEY" --output out.png
# runner (normally automated by .github/workflows/runner_*.yml)
curl -X POST $RELAY/worker/register -H "Authorization: Bearer $RUNNER_API_KEY" \
     -d '{"worker_id":1,"url":"https://<rand>.trycloudflare.com","environment":{"platform":"linux","os_version":"ubuntu-latest","runtimes":["python-3.10","python-3.11","python-3.12","python-3.13","python-3.14"],"max_concurrent_jobs":4}}'
# linux runner IDs live in 1-20; macOS 21-40; Windows 41-50 (permanent per ID)
```

### Example: app, then a check in the same cell

```json
{"platform":"linux","runtime":"python-3.12","files":{"app.py":"...","check.py":"..."},"steps":[{"name":"app","order":1,"entry_point":"python app.py","service_ready_file":"port.txt"},{"name":"check","order":2,"entry_point":"python check.py","dependencies":["httpx==0.28.1"],"observe_network":true}]}
```

`app.py` publishes the chosen port; `check.py` reads it. To submit these as two
examples instead, use the same `env_group` in the **same batch**, with `group_order`
1 and 2 respectively. For direct package lists use pip, npm, Go modules, Cargo,
RubyGems or Composer package specifications. Ruby gems install into the cell's
`.gems`; Composer writes the project's `vendor/`. For Maven/Gradle, SwiftPM,
NuGet and native libraries, supply the project's manifest and explicit restore/build
commands. Package availability and platform-specific native dependencies still matter.
