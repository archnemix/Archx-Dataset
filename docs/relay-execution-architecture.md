# Relay Execution Architecture v4 — hybrid push (Cloudflare quick tunnels) + gentle pull backstop, batch-first

Status: Implemented & tested · 2026-12-02 · Supersedes v3 (long-poll/SSE) per owner decision,
and the pure-push default of 2026-11-28 (see §9). Tunnels are the default first choice for
delivery, with a rare, deterministic backstop — not routine polling.

---

## 1. Shape of the system

```
        agents (any LLM/worker)                        runners (≤5, GitHub Actions)
              │                                                ▲
   POST /desktop/batch ─────►  Archx Relay (HF Space)  ──POST──►  https://<rand>.trycloudflare.com/job
   GET  /desktop/batch/{id}      FastAPI · disk-backed              runner intake (127.0.0.1 via cloudflared)
   GET  /desktop/artifact/{id}   queue = disk + RAM index           execute → POST /worker/result
```

The runner dials **out**: on start it launches `cloudflared tunnel --url
http://127.0.0.1:8788` (Cloudflare **quick tunnel** — no Cloudflare account, no
certificates, no new secrets). cloudflared prints a public
`https://<random-words>.trycloudflare.com` URL. The runner registers that URL with
the relay (`POST /worker/register`, `url =` tunnel URL). From then on the relay
**pushes** executable cells straight to the runner; the runner only answers — no held
requests anywhere, and (since the hybrid model, §9) only a 60 s backstop poll behind push.

Every tunnel gets its own randomly-named URL (and Cloudflare its own edge IP behind it) —
**a URL is just a way to connect, not an identity**. The tunnel is the default choice because
GitHub-hosted runners have no inbound address; the same model also admits a **direct URL**
and a **pull** path — all three are mutually-safe siblings under one auth rule:

- **Tunnel (default, first choice)** — as described above. Nothing needs to be reachable
  on any host port.
- **Direct URL (allowed, owner-confirmed 2026-12-02)** — `RUNNER_MODE=push` with
  `RUNNER_LOCAL_URL=https://<host>:<port>` or an ingress URL in front of the runner
  (e.g. a Kaggle-published URL, or a self-hosted box with a public address). The relay
  registers it only if the host matches `PUSH_URL_HOST_SUFFIX` (set on the Space); the
  suffix allowlist is the guard that arbitrary host:port exposure can never happen —
  narrowing it to exactly the direct host is how direct is enabled. `RUNNER_API_KEY`
  is required on every call in both directions (relay→runner pushes and
  runner→relay results), so the URL alone confers nothing.
- **Pull (backstop / no-exposure fallback)** — `RUNNER_MODE=pull|hybrid`, registered as
  `pull://<id>/<token>`; the runner polls `/worker/next` at a gentle cadence
  (default 60 s; never 2 s). Kaggle notebooks work here with zero network exposure, or
  behind Kaggle's own machine-access URL generation when the owner enables it — again
  only behind the same bearer auth.

Why the tunnel is the right default:
- **GitHub-hosted runners have no inbound address.** Nothing on the internet can
  dial a GitHub Actions runner directly. A quick tunnel inverts exactly one hop:
  `runner → Cloudflare edge` is outbound (allowed); `relay → Cloudflare edge` is an
  ordinary HTTPS call (HF Spaces have outbound internet).
- **Zero new secrets.** Quick tunnels are anonymous and ephemeral — the URL dies
  with the process. The runner's intake authenticates every request with
  `RUNNER_API_KEY`, so a leaked/guessed tunnel URL alone cannot execute anything.
- **Wake semantics are trivial.** The relay already knows which runners are
  registered per generation; a submitted batch is pushed within seconds. The
  hourly `.github/workflows/keepalive.yml` still applies (HF free tier sleeps; a sleeping
  Space cannot push anything).

Two keys, two audiences, unchanged in spirit: `AGENT_API_KEY` (agents) and
`RUNNER_API_KEY` (runners) — same values live in the Space secrets and in GitHub
repository secrets (runners need it; agents/desktop tooling need the other).
Runners never receive `HF_TOKEN` or `ARCHX_PERSIST_TOKEN`; agents never receive the
runner key. Untrusted job code runs in scrubbed envs (only `PATH`/`HOME` + OS
essentials), disposable venvs, per-cell workdirs.

## 2. Delivery mechanics (claim → push → execute)

1. Agent submits a batch → cells expand (matrix) and land `queued` on disk.
2. Background loop (1 s cadence) claims matchable cells **atomically**: matching =
   platform + `runtime` ∈ runner's tags, worker not draining, consecutive push
   failures < 3, in-flight < `max_concurrent_jobs` (least-loaded first).
   Claim deadline = `timeout + 60 s` as before.
3. Claimed cell is POSTed to `<tunnel>/job` with `Authorization: Bearer
   RUNNER_API_KEY`. Runner answers **202** → claim stands. Non-2xx / refused /
   timeout (8 s) → claim rolls back to `queued` with exponential backoff
   (5 s, 10, 20, 40, cap 60). 3 consecutive failures → worker marked
   `unresponsive`, skipped until re-registered.
4. Runner executes (shared venv/workdir steps, scrubbed env), then reports via
   `POST /worker/result` and uploads any `outputs/` files as artifacts.
5. Supersede: a new generation registers with the same `worker_id` and a new tunnel
   URL → the old URL is forgotten for scheduling **and** receives a best-effort
   `POST /shutdown` (it stops accepting new work, drains in-flight cells, calls
   `/worker/done`, exits).
6. Crash (relay or runner): claimed cells whose deadline passes are requeued
   (≤3 retries); on relay reboot all previously-claimed cells requeue immediately;
   orphan payloads reconcile. Verified end-to-end
   (`space/tests/e2e_test.py` — SIGKILL mid-claim → reboot → requeue → completed).

## 3. Batch-first contract (unchanged)

- Every submission is a **batch** → one `batch_id`, one entry; cells expand under it.
- A job may carry a **matrix**: `platforms[] × runtimes[] × stdin_cases[]` (cartesian).
  3 OS × 3 CPython minors × 2 stdin cases = 18 cells, still one batch.
- **Versions are first-class**: `python-3.10 … python-3.14`, `node-22`,
  `java-21`, `dotnet-6/8`, `rust-stable`, `go-1.23`, `swift-6`, `kotlin-2`,
  `ruby-3.3`, `php-8.3`, `gcc-14` (Linux + macOS), `nasm`, `ffmpeg`, pinned at runner
  level and advertised in `RUNTIME_TAGS`; cells the fleet cannot satisfy stay
  `queued` (never fake-passed) until a matching runner exists. Not wired yet
  (Haskell, Elixir, Lua, R, Julia, SQL): deliberately absent from `RUNTIME_TAGS`,
  so they cannot be silently accepted either.
- **Same vs different environments** — a *job* (or one matrix cell of it) is the unit
  of environment identity. Steps of a job/cell SHARE one fresh temp workdir and one
  copied base venv (create → read → write …). Files that must run in **different**
  environments belong in **different jobs**, or in one job with a `matrix:` (each
  platform/runtime/stdin cell gets its own fresh copy). There is deliberately no
  per-file environment switch: environment identity is explicit at the job boundary.
- **Fresh temp environments, ≥5 recreatable sets per runner** — every cell executes in
  a fresh `mktemp`-style directory. Each runner workflow pre-builds **five** disposable
  Python base venvs from scratch every generation (3.10, 3.11, 3.12, 3.13, 3.14 —
  Linux and Windows via setup-python/`venv --copies`, macOS same); each cell gets a
  byte-identical fresh copy. `RUNNER`-level toolchains (Go, Swift, Kotlin, …) are
  pinned tool installs, rebuilt identically on every generation from the workflow —
  i.e. the *environment set is recreatable* by re-running the workflow.
- **Dependencies, installed per cell** — `dependencies[]` (job-level) or
  `steps[].dependencies[]` are installed inside the cell's own environment:
  `pip` (Python), `npm install --no-save` (Node), `go get` (Go, auto-inits `go.mod`),
  `cargo add` (Rust, auto-inits `Cargo.toml`). Java, .NET, Swift and Kotlin resolve
  dependencies through the project's build file (`pom.xml` / `build.gradle` /
  `*.csproj` / `Package.swift`) and the runner notes this instead of silently
  dropping them. Node/java/dotnet/swift/kotlin stdlib is always present.
  Sending a library to be installed = adding it to `dependencies[]` of the job (or
  step) that needs it; it is installed fresh into that cell, every time.
- **OS variants**: `files_variants: {windows: {…}, linux: {…}}` overlay base files
  per platform cell — handles path-separator and shell differences.
- **Exact file changes**: `filesystem_state` returns sha256 or base64 of every
  new/modified file (capped at 200 files / 256 KB each).
- **stdin matrices**: `stdin_cases` produce named cells (`case-1…`), each reporting
  its own verdict.
- **Artifacts**: anything written under `outputs/` by the job is uploaded by the
  runner (`POST /worker/artifact`, streamed) and downloaded by the agent byte-exact
  (`GET /desktop/artifact/{id}` + `X-Artifact-SHA256`). That is how generated images
  reach a vision-capable agent, and generated audio reaches ASR evals. Artifacts
  inherit the 3-hour TTL.
- **No caps**: no request-size middleware; artifact bytes stream to disk; unlimited
  cells per batch. Constraints: Space disk, claim deadlines, 3-hour retention, and
  step timeouts. Failure modes are loud (`infra_failure`), never silent truncation.

## 4. Multi-file examples & single example

`files{}` is arbitrary size and depth (relative POSIX paths, `..` rejected). Multi-
file project cells (repos) and single-file cells are the same code path; the relay
never inspects content beyond path validation.

## 5. Runner fleet (budget unchanged; ID reservation + wiring, 2026-12-02)

- **Runner IDs are tied to an OS forever.** The relay rejects (422) any registration
  outside the reserved ranges — **linux 1–20, macOS 21–40, Windows 41–50** — or whose
  claimed platform is not the one its range is reserved for. Once a runner submits with
  an ID, that ID is that OS's, always; re-registering it for another OS is rejected.
  Current production IDs: linux `1`, macOS `21`, Windows `41`.
- `runner_linux.yml` / `runner_windows.yml` — start **every 5 h 30 m** via a cron pair
  (linux: `0 */11 * * *` + `30 5,16 * * *`; windows: `10 */11 * * *` +
  `40 5,16 * * *`). 24 h doesn't divide by 5.5 h, so the wrap is a 2 h gap hidden by
  overlapping ~6 h generations. `RUNNER_LIFETIME_SECONDS=21000` (5 h 50 m, self-drains
  before GitHub's 6 h hard kill; job `timeout-minutes: 359` as backstop) **plus
  `RUNNER_IDLE_TIMEOUT_SECONDS=600`** — GitHub bills wall-clock, so a runner with no
  pushed work exits after 10 idle minutes. `runner_macos.yml` has **no
  cron** — it fires on manual dispatch or on a push touching
  `control/roundtrip/trigger.txt` (10× minutes; 5-minute idle exit,
  `RUNNER_IDLE_TIMEOUT_SECONDS=300`) until macOS cells are routine.
  Each generation opens fresh quick tunnels; supersede via relay (same
  `worker_id`, new URL) + a `/shutdown` push to the old tunnels.
- **15 concurrent cells per generation** (`MAX_CONCURRENT_JOBS=15` on all three OSes;
  15 consumer threads, each cell isolated in its own `archxcell_*` temp dir). The relay
  push tick claims up to 15 cells per tick (`_claim_for_push_locked(max_claims=15)`) and
  `/worker/next` fills only free slots (`limit = free_slots()`), so a generation never
  executes more than 15 or more than the remaining claimable cells — any category, any
  wired language. HF hosts the bucket/data only; **the relay is the scheduler** and
  assigns each cell to the eligible same-OS worker with the fewest in-flight cells
  (runtime-tag match; ties → lowest worker_id).
- GitHub hard-kill at 6h ≫ 5h50m self-stop. Cron every 5h30m ⇒ overlap = one
  superseded generation draining its in-flight cells within the claim buffer.
- ≤5 concurrent runners (linux ×2, windows ×2, macos ×1 on dispatch) enforced by
  `config/runner_budget.yaml` + review discipline.
- Toolchains per runner prebuilt (and `cloudflared`, pinned to `2026.11.2`):
  - linux: Python 3.10–3.14 base venvs (≥5 sets, rebuilt per generation), node-22,
    java-21, dotnet-6/8, rust-stable, gcc-14 (apt), nasm, ffmpeg, **go-1.23**
    (setup-go), **swift-6** (official Swift 6.0.3 Ubuntu 24.04 tarball; the
    swift-actions/setup-swift path was dropped after it failed in CI),
    **kotlin-2.1.10** (JetBrains zip), **ruby-3.3** (setup-ruby), **php-8.3** (setup-php)
  - macos: same set (Swift via system Xcode, Go/Kotlin/GCC via brew, gcc@14 →
    `gcc-14`, .NET via setup-dotnet)
  - windows: Python venvs, node-22, java-21, dotnet-6/8, rust-stable, go-1.23,
    kotlin-2.1.10 (JetBrains zip), ruby-3.3, php-8.3, **nasm + MinGW GCC** (choco;
    `runtime: nasm` win64 cells: assemble + `gcc -nostdlib -lkernel32` link),
    **no swift-6 and no gcc-14** (no trustworthy toolchain source — route
    swift/C/C++ cells to linux/macOS)
  - Native-execution proof per OS: `.github/workflows/toolchain_matrix.yml`
    (hello-world in every wired language; NOT the relay path).
- **macOS**: 10× minute multiplier — cells should be OS-specific; linux is the
  default target for everything portable.

## 6. Storage & durability

- Layout on disk: `jobs/<cell>.json` (payload), `results/<cell>.json`,
  `artifacts/<id>.{bin,json}`, `state/{index,workers}.json`, `ledger/events-N.jsonl`.
- Atomic writes (tmp+rename). Boot reconciles: workers→stale (`reported_done=true`);
  claimed→queued with `retry_count+1`; orphan payloads→requeued; complete batches
  with pending cells→finalized. Queued cells are marked for push immediately.
- Retention sweep deletes results/payloads/artifacts older than `RETENTION_SECONDS`
  (default 3h) — privacy by expiry.
- For durability across Space rebuilds attach Space Persistent Storage at `/data`
  (`PERSIST_DIR=/data/relay`). Without it, pending batches must be resubmitted
  after a rebuild (agents get a 404 and resubmit; content-addressed dedup at
  upload makes resubmission safe).

## 7. Client pattern (agents)

```python
jobs = [build_cell(...) for sample in batch_of_samples]      # matrix if multi-OS/version
out  = rc.submit_batch(jobs, batch_id="batch_<category>_<yyyymmdd>_<seq>")
while True:
    got = rc.get_batch(out["batch_id"])
    if got["status"] == "complete": break
    time.sleep(10)
for cell in got["results"]:
    verdict = parse_verdict(cell["result"]["steps"])          # your profile's verdict JSON
    promote(cell, verdict)
rc.download_artifact(art_id, "plot.png")                       # if the job made images
```
After acceptance: write to `staging/` (ephemeral) → `control/upload_request.json`
→ `upload_verified` workflow → private bucket → scrubbed receipt in Git.

## 8. Breaking changes from v3 → v4

- **No poll/stream transports remain.** `GET /worker/poll` and `GET /worker/stream`
  are gone; runners expose `POST /job` + `POST /shutdown` + `GET /health` on their
  quick-tunnel URL; the relay pushes.
- **Secrets renamed to clear, single-vocabulary names**: `GITHUB_SHARED_SECRET` →
  `RUNNER_API_KEY`; `DESKTOP_API_KEY` → `AGENT_API_KEY` (same value in the Space and
  in GitHub secrets/variables). No legacy aliases are read anywhere.
- Schema is now **4** (`GET /dataset_verification/health`).
- `callback_url`/`callback_secret` removed (never implemented — aspirational only).
- Admin conveniences removed: `GET /desktop/batches`, `GET /desktop/workers`
  (`GET /desktop/status` already carries redacted per-worker liveness — tunnel URLs
  are **never** returned to callers, only to the push engine).
- `tools/agent/relay_client.py` reads `AGENT_API_KEY`; worker reads `RUNNER_API_KEY`
  and `RELAY_URL` only.

## 9. Hybrid transport (default since 2026-11-29) — push primary, pull backstop

Production evidence (2026-11-28, macOS runner, batch_smoke_1795871817): the relay
accepted registration, then every push to the runner's Cloudflare quick tunnel
landed as nothing — the runner saw zero jobs, its cells sat queued, the worker
flipped unresponsive, and the batch stalled until the agent timed out. The
runner→HF direction (register, poll, health) was proven healthy in the same run.

A pull-based fix was shipped (v5, commit `8cb4321`) and worked locally, but on
2026-11-29 the user rejected routine polling: the HF Space may flag bot-like
polling, and 2-second polling is unnecessary anyway. **Hybrid mode is now the
default everywhere** (worker + all three runner workflows):

- Runner opens `RUNNER_TUNNELS` cloudflared quick tunnels (default 2, max 5;
  workflows set linux/windows/macOS 3), **each forwarding to its OWN intake
  port** (`127.0.0.1:RUNNER_PORT`, `RUNNER_PORT+1`, … — one tunnel per port, per
  operator requirement), and registers `url` (primary, first tunnel) plus `urls`
  (all). A tunnel or port that fails to come up is skipped (the rest still
  register); if ALL fail, push mode exits and hybrid degrades to the pull
  backstop with `pull://` registration (register_worker tags it pull-mode, so the
  relay never pushes into the void).
- The relay claims atomically under the same lock as before, then in `_push_tick`
  POSTs `{worker_url}/job` to each registered URL **in order** — the first 2xx
  wins. Total failure ⇒ cell requeued with the usual claim-deadline semantics.
  `/worker/result` and `/worker/done` are accepted from ANY registered URL of the
  worker (not just the primary), so a cell claimed via tunnel #1 can report via #2.
- Background loop: push tick runs FIRST each 1s cycle and maintenance (claim
  expiry / sweep / state flush) runs in isolated steps after it — a sweep bug can
  never starve dispatch again, and failures are logged separately.
- Push failures now log the exception class + first 120 chars of the message
  (tunnel URLs are ephemeral; still no secrets) to make the HF→tunnel hop
  diagnosable from committed logs.
- **Pull backstop**: in hybrid mode a puller thread also polls
  `POST /worker/next {worker_id, url, limit}` every `RUNNER_POLL_SECONDS`
  (default **60** — deliberately gentle; never set this to 2 in production).
  It shares the atomic `claim_next` path, so push and backstop can never
  double-claim. A 409 means superseded ⇒ drain and exit. If pushes work, the
  backstop is a no-op (queue is empty when it polls).
- `RUNNER_MODE`: `hybrid` (default) | `pull` (no tunnels at all — opt-in only,
  requires user approval to use in CI) | `push` (tunnels only, no backstop).

Verification (2026-11-29, local e2e FULL PASS): leg 9 hybrid coexist (push + pull
backstop in one worker, batch complete), leg 10 multi-tunnel failover (relay
registered `urls=[dead, blackhole]`, push landed on the 2nd tunnel, result accepted
from the 2nd URL), plus all previous legs.

**Standing risk**: if HF blocks the trycloudflare.com egress class categorically,
tunnel redundancy does not cure it — the live round-trip run is the arbiter.
Alternatives (other tunnel providers, or pull-only as an approved fallback) need
explicit user sign-off.

## 10. Idempotency & duplicate delivery (added 2026-11-29)

Delivery is **at-least-once** by design (relay failover after an accept-but-lost-
response; claim-timeout requeue while the original worker is still running). The
system guarantees each cell is **recorded** exactly once and **executed** at
most once per delivery — never three half-done outputs:

- **Runner intake** dedups `job_id` for the IN-FLIGHT window only (atomic
  check-and-add when the job is accepted; marker released when the cell
  finishes). A duplicate delivered while the first copy is queued/executing is
  answered 202 `{duplicate: true}` and NOT enqueued — independent of which
  tunnel/port it arrived on (all intake ports share the process-local set).
  No permanent tombstones: a cell legitimately requeued later is re-executed.
- **Relay `report_result`**: if the cell is already `complete`, the report is
  answered 200 `{"status": "already_recorded"}` and NOTHING is re-counted —
  `totals["completed"]`, batch `completed_job_count`, and the batch-finalize
  check all settle exactly once. (Previously the late report got a 409, which
  was safe but noisy; totals were already correct.)
- **Claim-timeout requeue while original still runs**: first report wins; the
  loser gets 409 (cell re-claimed) or 200 already-recorded (cell completed).
  Its artifacts, if uploaded pre-report, are content-deduped (next bullet) and
  otherwise expire via the 3h retention sweep.
- **Artifacts**: `store_artifact` dedups on (job_id, path, sha256) — an
  identical re-upload for the same cell+path returns the SAME `artifact_id`
  and stores no second `.bin`. Different content or different job ⇒ stored
  separately (provenance kept).
- **`_complete_cell_locked`** carries a defensive `status == "complete"` guard
  so no future code path can double-count totals or batch completion.
- **Not deduped, deliberately**: batch submission (agents resubmitting after a
  Space rebuild create the batch they asked for; cells are content-addressed
  nowhere, but batch_id is caller-chosen and unique per attempt) and execution
  of a cell that was genuinely requeued after losing its worker (must re-run —
  discarding it would deadlock the batch).

## 11. Randomized heartbeat (added 2026-11-29)

One sparse, irregular ping per worker per window — deliberately NOT bot-like
(contrast: 2s polling, which the relay would flag as bot traffic):

- **Window model.** `HEARTBEAT_WINDOW_SECONDS` (default **1800** = 30 min; 0 = off).
  Inside each window every eligible worker gets exactly ONE ping, at an
  **os.urandom-backed random offset** (`secrets.randbelow`) relative to the
  window start. When the window finishes, the next window is created fresh —
  "wait for the window to finish, then create a new one"; windows never overlap,
  and no two windows reuse the same offsets.
- **Eligibility.** Push-mode workers only (HTTP(S) tunnel URLs). Pull-mode
  (`pull://`) workers are never pinged — they check in by polling `/worker/next`.
  Reported-done/stale generations are skipped. Pings go to ALL registered tunnel
  URLs of the worker in the same order as job pushes, but succeed on the first
  2xx. GET `{tunnel}/health` with the runner bearer; 5s timeout
  (`HEARTBEAT_TIMEOUT_SECONDS`).
- **Observational only.** The heartbeat NEVER changes push eligibility or worker
  status — if HF's egress to trycloudflare.com is blocked, that's a signal, not
  the workers' fault, and the push path already has its own eviction
  (`max_push_failures`). It only updates per-worker `last_heartbeat_at` /
  `last_heartbeat_ok_at` / `heartbeat_failures` (persisted, shown redacted in
  `/desktop/status`) and a `worker_heartbeat` ledger event.
- **Anti-bot.** Sparse (1 ping / worker / 30 min), irregular (random offset per
  worker per window), uncorrelated across workers and windows (secrets/os.urandom),
  and one-directional (the runner never initiates contact with HF — it only
  answers). The runner needs NO changes: it already answers authenticated
  GET `/health`.
- **Doubles as an egress canary.** A heartbeat to a trycloudflare tunnel tests
  exactly the hop that killed every push attempt in 2026-11-28 production. After
  redeploy: healthy heartbeat ⇒ HF→tunnel egress works (and pushes will succeed);
  failing heartbeat ⇒ egress blocked — trycloudflare tunnel redundancy will NOT
  save us and we move to alternatives (needs user sign-off).
- Verification: `space/tests/heartbeat_test.py` (2s window; healthy stub pings OK,
  unreachable stub accrues failures, pull-mode worker never pinged, eligibility
  untouched) — PASS. Main e2e (13 legs) unaffected — PASS.


## 12. Language inference & default runtime (added 2026-12-02)

Submissions no longer require `runtime`. Resolution order: **explicit tag > file-extension
inference > `DEFAULT_RUNTIME` (relay env) > 422** — the relay never silently executes a
job as the wrong language.

- `space/projects/dataset_verification/languages.py` is the single source of truth for
  extension→tag mapping; it is imported by the relay at submit time. Adding a language
  = update `languages.py`, the runner workflows' `RUNTIME_TAGS`,
  `config/runner_budget.yaml`, both language tables in the docs, and the manifests.
- Matrix cells all carry the resolved tag (inference or explicit).
- Explicit tags win and are never rewritten (matched case-insensitively, stored
  lowercase).
- When nothing matches: `422` with the supported-extension list — or, if the relay
  operator configures `DEFAULT_RUNTIME` (e.g. `python-3.12`), that tag is applied.
  The default is **unset in this repo's deployments**: mixed or extensionless files are
  rejected, not guessed.
- Verification: `space/tests/languages_test.py` (inference across the default set,
  ambiguity ⇒ 422, explicit-wins, matrix composition, 16-case runner-ID reservation
  matrix) — PASS on every CI run of `detailed-test.yml`.
