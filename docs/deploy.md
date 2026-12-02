# Deploy Runbook — Archx Relay v4 (secrets reset from scratch)

Everything you need to wipe/reset every credential and deploy from zero. Do the
steps **in order**. Total new secrets/variables: **4 GitHub secrets, 2 GitHub
variables, 2 Space secrets** — and Cloudflare needs **nothing** (quick tunnels).

Runner ID reservation (permanent per ID): **linux 1–20, macOS 21–40, Windows 41–50**.
Production runners use linux `1`, macOS `21`, Windows `41`; the relay rejects any other
OS/ID pairing with 422.

> After this reset there are no usable legacy credentials anywhere: the repo no
> longer reads `GITHUB_SHARED_SECRET`, `DESKTOP_API_KEY`, `RELAY_RUNNER_KEY`,
> `RELAY_CLIENT_KEY`, or `ARCHX_PERSIST_TOKEN` — the files that did are deleted.

---

## 0. The two relay keys (generate once per reset)

Run twice locally (e.g. in any shell with `openssl`):

```bash
openssl rand -hex 32   # → AGENT_API_KEY
openssl rand -hex 32   # → RUNNER_API_KEY
```

Keep them in your password manager until step 3. Same values go **identically**
into three places: the Space (2 entries) and GitHub (2 entries).

| Key | Purpose | Set in Space? | Set in GitHub? |
|---|---|---|---|
| `AGENT_API_KEY` | agents/desktop tooling submit & read batches | ✅ Space secret | ✅ GitHub secret |
| `RUNNER_API_KEY` | runners register & accept pushed jobs; also the relay→runner bearer | ✅ Space secret | ✅ GitHub secret |

## 1. Hugging Face — api-relay account (relay Space)

1. Go to the `api-relay/api_relay` Space (create it first if it doesn't exist:
   SDK = **Docker**, private hardware of your choice; GPU not needed).
2. **Settings → Persistent Storage** → attach the smallest tier, mount path **`/data`**.
   Without this the queue is disk-backed but wiped on every Space rebuild.
3. **Settings → Variables and secrets → New secret** — add exactly:
   - `AGENT_API_KEY` = value from step 0
   - `RUNNER_API_KEY` = value from step 0

   Nothing else. `PERSIST_DIR=/data/relay` and `RETENTION_SECONDS=10800` are already
   in the Dockerfile (you can override them here only if you want different values).

## 2. Hugging Face — Archnemix account (dataset bucket, unchanged)

The upload lane is independent of the relay:
- `Archnemix/Archx-Dataset` — private bucket holding the dataset. Token used by
  GitHub only in step 3 (`HF_TOKEN`). No changes needed to the bucket itself.
- Do **not** recreate `api-relay/job-persist` — relay v4 has no bucket backend
  (disk + Persistent Storage only). You may delete that bucket from the api-relay
  account if it exists from the v2 era.

## 3. GitHub — repository `Archnemix/Archx-Dataset`

**Settings → Secrets and variables → Actions → Secrets** (create/update):

| Name | Value | Used by |
|---|---|---|
| `AGENT_API_KEY` | from step 0 | agent tooling/tests (manual dispatch) |
| `RUNNER_API_KEY` | from step 0 | `runner_linux.yml`, `runner_windows.yml`, `runner_macos.yml` |
| `HF_TOKEN` | **NEW fine-grained token** (Archnemix account): scope = *write to bucket `Archnemix/Archx-Dataset` only*, no other access | `upload_verified.yml` only |
| `HF_SPACES_TOKEN` | **NEW fine-grained token** (api-relay account): scope = *write to Space `api-relay/api_relay` only* | `deploy_space.yml` only |

**Settings → Secrets and variables → Actions → Variables** (create/update):

| Name | Value |
|---|---|
| `RELAY_URL` | `https://<your-space-subdomain>.hf.space/dataset_verification` (subdomain: Space page → `···` → *Embed this Space*, or from the space URL `huggingface.co/spaces/api-relay/api_relay` → `https://api-relay-api-relay.hf.space/...`. Example: `https://api-relay-api-relay.hf.space/dataset_verification`) |
| `ARCHNEMIX_BUCKET` | `Archnemix/Archx-Dataset` |

Note: these two are also honoured as **secrets** (the workflows everywhere use
`vars.X || secrets.X` — this repo currently sets them as **secrets**).

Then **delete** any stale secrets you find there: `RELAY_RUNNER_KEY`,
`RELAY_CLIENT_KEY`, `GITHUB_SHARED_SECRET`, `DESKTOP_API_KEY`, `ARCHX_PERSIST_TOKEN`.
Nothing reads them anymore.

## 4. Deploy the relay code

Pushing `space/**` or the deploy workflow itself to `main` deploys automatically:
`space_deploy.yml` (branch filter `main`) runs the three relay test suites plus the
languages suite, then publishes `space/` to the Space **keyless** via Trusted
Publishers (no `HF_SPACES_TOKEN` involved). The Space rebuilds (~2–4 min).

**Trusted Publishers pin.** The Space must trust the ref that deploys it:
`api-relay/api_relay` → *Settings → Trusted Publishers → GitHub Actions* → repo
`archnemix/Archx-Dataset`, ref `refs/heads/main`. It was previously pinned to the
retired `arena/b91f5e74-archx-dataset` branch; with that branch deleted, the OIDC
exchange fails with 403 until the owner updates the pin. Until then, use the legacy
**Actions → deploy-space → Run workflow** (`deploy_space.yml`, needs
`HF_SPACES_TOKEN` in the `api-relay` account) as the fallback.

## 5. Verify the deployment (4 curls)

```bash
# 1) Space is up (root health — no auth)
curl -s https://<your-space-subdomain>.hf.space/health
#    expect: {"online":"yes","projects":["dataset_verification"]}

# 2) Relay health, schema 4 (no auth)
curl -s https://<your-space-subdomain>.hf.space/dataset_verification/health
#    expect: {"online":"yes","schema":4,"pending_batches":0,"queued":0,"workers_online":0}

# 3) Wrong key is rejected
curl -s -o /dev/null -w "%{http_code}\n" \
  -H "Authorization: Bearer wrong" https://<your-space-subdomain>.hf.space/dataset_verification/desktop/status
#    expect: 401

# 4) Agent key works
curl -s -H "Authorization: Bearer $AGENT_API_KEY" \
  https://<your-space-subdomain>.hf.space/dataset_verification/desktop/status
#    expect: {"uptime_seconds":…,"schema":4,"totals":{…},"workers":[],"retention_seconds":10800}
```

## 6. Pilot runner + smoke batch + upload-lane pilot

1. **Actions → runner-linux → Run workflow**. In the log you should see, in order:
   `cloudflare quick tunnel established: https://....trycloudflare.com` →
   `intake listening on 127.0.0.1:8788` → `registered as https://....trycloudflare.com`.
2. Check registration from your machine:
   ```bash
   curl -s -H "Authorization: Bearer $AGENT_API_KEY" $RELAY_URL/desktop/status
   # workers: [{worker_id: 1, status: "idle", ...}]  ← url intentionally hidden
   # (IDs are reserved: linux 1-20, macOS 21-40, Windows 41-50 — the relay 422s anything else)
   ```
3. Submit a smoke batch (one trivial linux cell — note `runtime` may be omitted and
   is inferred from `.py`):
   ```bash
   curl -s -X POST $RELAY_URL/desktop/batch -H "Authorization: Bearer $AGENT_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"jobs":[{"platform":"linux","files":{"main.py":"print(\"smoke-ok\")"},"entry_point":"python main.py","timeout":120}]}'
   ```
   Wait ~1–2 minutes (pip venv copy + execution), then:
   ```bash
   curl -s -H "Authorization: Bearer $AGENT_API_KEY" "$RELAY_URL/desktop/batch/<batch_id>?consume=true"
   # expect status=complete, one result, category=success, stdout "smoke-ok"
   ```
   Note: while the runner works through queued cells, pushed jobs arrive within
   seconds — there is nothing to poll except the batch result itself.
4. Let the pilot batch (and its artifacts) expire naturally (3 h TTL) or consume them.

### 6a. Upload-lane pilot (`upload_verified.yml`)

What it does: reads a **content-free** request file `control/upload_request.json`
committed to the branch, scrubs it, mirrors the staged batch under `staging/` into the
private bucket `ARCHNEMIX_BUCKET` via `tools/sync/hf_sync.py` (SHA-256 streaming, hard
caps: 2 GiB, 2000 files, allowed extensions only), scrubs the receipt, and commits a
**content-free** `receipts/<run_id>.json` back to the branch. It never executes job
code and never writes sample content into Git.

Why you probably have to run it yourself: the repo contains **no
legitimate staged dataset content** — `staging/` is git-ignored by rule — and the upload
lane needs two repo secrets only you control: `HF_TOKEN` (write to the Archnemix bucket
only) and `ARCHNEMIX_BUCKET` (`Archnemix/Archx-Dataset`). Until a real verified batch exists
in staging, a "pilot" with fabricated samples would put fake data in the private bucket.

Run it like this, when (and only when) a real verified batch is staged:

1. Produce a verified batch and place it under `staging/<category>/<batch_id>/`
   (the pipeline output — e.g. `staging/code.bug_solving/batch_20261202_0001/` with
   `.jsonl/.parquet/.json/.gz/.txt/.md` files). `staging/` never enters Git.
2. Commit a content-free request:
   `git add control/upload_request.json && git commit -m "control: upload request <run_id>" && git push`
   with `{"run_id": "<6–81 chars [A-Za-z0-9._-]>", "category": "<category>",
   "batch_dir": "<staging/…-relative path>", "hf_path": "Archnemix/Archx-Dataset/<dest>"}`
   (schema enforced by `tools/sync/hf_sync.py`; mismatch fails the run closed).
3. The push triggers `upload_verified.yml`. Watch: the log prints
   counts/hashes only. On success a `receipts/<run_id>.json` is committed to the
   branch (that is the only commit the lane makes).
4. Verify: check the workflow run is green and `receipts/<run_id>.json` shows the
   expected `files`/`bytes`/`sha256` entries with no content fields; then (optionally)
   spot-check the bucket path with the HF CLI from a machine holding `HF_TOKEN`.
5. If it fails: read the failing step — `scrub` (request file carries content or an
   unexpected key), `hf_sync` (caps/extensions/path/run_id validation), or `receipt push`.
   Nothing is uploaded before all validations pass, and a failed upload leaves no
   partial state in the bucket (the upload is a single staged mirror; the receipt is
   written last).

If you'd rather have me run it: I can push a **dry-run-style request** only with your
caller-supplied staging batch and your go-ahead, using the same workflow — but I will
not fabricate a dataset batch to satisfy the lane.

### 6b. End-to-end corpus pilot (`pilot-generate` workflow)

A self-contained proof of the whole generation protocol with a **deterministic**
corpus (no content is ever committed; the generators are the committed code):

1. `tools/pilot/generate_corpus.py` (seeded) emits 5 Python tasks
   (prompt + canonical solution + `check.py`) to `staging/code.generation_scratch/<run_id>/`.
2. `tools/pilot/run_pilot.py` dispatches `runner-linux`, `runner-windows` and
   `runner-macos`, waits until one worker per OS is online on the relay, submits
   **one** batch (5 jobs × matrix `[linux, windows, macos]` = 15 cells,
   runtime `python-3.12`), waits for completion and requires **every cell exit 0**
   (fail-closed — nothing uploads on any failing cell).
3. The staging dir (corpus + content-free `ledger.json`) is mirrored to the
   **private Archnemix bucket** at `Textual/coding/Python/custom_projects/
   pilot_generation_scratch/<run_id>/` via `tools/sync/hf_sync.py`.
4. A scrubbed, content-free `receipts/<run_id>.json` is committed back to `main`.

Prerequisites (one-time): the Space already trusts `refs/heads/main` (step 4);
repo secrets `AGENT_API_KEY`, `HF_TOKEN`, `RELAY_URL` and `ARCHNEMIX_BUCKET`
(see the note in step 3 — variables work too; the workflows fall back
`vars → secrets`). The dispatching job needs `actions: write` — granted in the
workflow itself.

Run it (only when you're ready; nothing runs on push except the trigger file):

```bash
# commit-as-trigger: bump the version line and push to main
printf 'version: 2\n' >> /dev/null && sed -i 's/^version: .*/version: 2/' control/pilot-generate.txt
git commit -am "control: trigger pilot-generate v2" && git push
# or dispatch manually:
gh workflow run pilot-generate.yml --ref main
```

Watch (repo-visible, per the house workaround): the job tees everything into
`control/pilot/results/pilot-<run_id>.log` and `-generate.log`, and commits them
back even on failure. Read them locally:

```bash
git pull
cat control/pilot/results/pilot-<run_id>*.log
```

Stages: corpus generation (seconds) → runner dispatch → worker registration
(linux/windows usually 1–10 min; macOS depends on capacity) → cells (~2–5 min)
→ bucket mirror → receipt commit. Failure at any stage fails the run **before**
anything reaches the bucket. Budget: this workflow + 3 runners = 4 of the
5-runner cap.

What this pilot does NOT prove (yet): scale, LLM-written (rather than template)
samples, `matrix_3os` for the real `exec_3os` depth profiles, or the §6a
`upload_verified` lane on real curated batches. Treat it as the gate that the
generation protocol works end-to-end — not as a dataset release.

## 7. If something breaks

| Symptom | Likely cause / fix |
|---|---|
| `/health` works but Space shows "no logs"/restarting | `RUNNER_API_KEY`/`AGENT_API_KEY` contain stray whitespace/quotes — reset them in the Space secrets UI |
| Runner log: `cloudflared did not report a public URL within 90s` | binary blocked by network policy or cloudflared version drift — check the workflow's `Install cloudflared` step; version pinned to `2026.11.2` |
| Runner registers (status shows idle) but cells stay `queued` | runner's runtime tags don't include the cell's `runtime`, or platform mismatch — check `RUNTIME_TAGS` in the workflow vs the manifest matrix |
| `workers: [{… status: "unresponsive"}]` | 3 consecutive push failures (tunnel dead, 401, or runner superseded) — the relay skips it; new generation cron (every 5 h) or `Run workflow` re-registers |
| Cells completed but artifacts 404 | 3 h TTL expired — agents must consume within 3 h |
| Space rebuilt, batch 404 afterwards | Persistent Storage missing at `/data` — attach it (step 1.2) and re-register runners |
| 401 on everything from GitHub workflows | GitHub secret name typo — names must match exactly (`RUNNER_API_KEY`, `AGENT_API_KEY`, `HF_TOKEN`, `HF_SPACES_TOKEN`) |

Rollback: revert the Space to the previous `space/` state via
`git revert` + merge to main, or redeploy an older Space commit from the HF UI
(Files → history). No state migration is needed (schema lives in the `SCHEMA`
constant = 4; v4 readers ignore anything extra).

## 8. Cost notes (the part that actually bites)

GitHub bills Actions runners **wall-clock**, not per pushed job — and private-repo
minutes are capped by your plan (Free = 2,000 included minute-units/month). OS
multipliers on *included* minutes: **Linux 1×, Windows 2×, macOS 10×**.

Worst case per cron generation (idles → exits via `RUNNER_IDLE_TIMEOUT_SECONDS`):

| Runner | Idle exit | Generations/mo (cron */5h) | Minute-units/mo idle |
|---|---|---|---|
| Linux | 600 s | ~144 | ~1,440 |
| Windows | 600 s | ~144 | ~2,880 |
| macOS | 300 s | manual only (no cron) | ~0 idle |

Rules baked into this repo:
- Every runner exits after its idle timeout (nothing pushed + nothing in flight);
  the queue is safe meanwhile — the Space holds all state and the runner re-registers
  on the next cron/dispatch.
- **macOS is `workflow_dispatch`-only** until the pipeline routinely produces macOS
  cells. One idle macOS cron at 5-min exit ≈ 7,200 minute-units/month — the whole
  Free allowance and then some.
- **Windows cron (~2,880/mo idle worst case) also exceeds Free.** If you're on Free
  and lanes aren't running daily yet, switch `runner_windows.yml` to
  `workflow_dispatch` too (delete the `schedule:` block) — or self-host (below).
- Linux cron (~1,440/mo idle worst case) is fine on Pro/Team; on Free, expect to
  dispatch manually too, or accept topping up with the $0 spending limit at your own
  discretion (if you never set one, Actions simply stops — no surprise bills).
- **Real cells consume real minutes on top of this** — a 10-minute verified build is
  ~10 (Linux) / ~20 (Windows) / ~100 (macOS) minute-units regardless of queueing style.
- If you outgrow this, a **self-hosted runner on hardware you own** (any Linux box,
  any Windows PC, any Mac) costs **0 GitHub minutes** on private repos and runs the
  identical `tools/runner/worker.py`. That is the recommended path once lanes run daily,
  and the only sensible path if you ever need sustained macOS capacity.
- GitHub's macOS runners are real Apple-silicon Macs (see `docs/deploy.md` history) —
  using them is the licensed, normal route; no emulation is involved anywhere.

