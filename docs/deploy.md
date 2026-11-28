# Deploy Runbook — Archx Relay v4 (secrets reset from scratch)

Everything you need to wipe/reset every credential and deploy from zero. Do the
steps **in order**. Total new secrets/variables: **4 GitHub secrets, 2 GitHub
variables, 2 Space secrets** — and Cloudflare needs **nothing** (quick tunnels).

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

Then **delete** any stale secrets you find there: `RELAY_RUNNER_KEY`,
`RELAY_CLIENT_KEY`, `GITHUB_SHARED_SECRET`, `DESKTOP_API_KEY`, `ARCHX_PERSIST_TOKEN`.
Nothing reads them anymore.

## 4. Deploy the relay code

Merge this branch to `main` (or run **Actions → deploy-space-relay → Run workflow**
from this branch once it's on the default branch). The workflow clones the Space
repo, wipes it, copies `space/` over, and pushes. The Space rebuilds (~2–4 min).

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

## 6. Pilot runner + smoke batch

1. **Actions → runner-linux → Run workflow**. In the log you should see, in order:
   `cloudflare quick tunnel established: https://....trycloudflare.com` →
   `intake listening on 127.0.0.1:8788` → `registered as https://....trycloudflare.com`.
2. Check registration from your machine:
   ```bash
   curl -s -H "Authorization: Bearer $AGENT_API_KEY" $RELAY_URL/desktop/status
   # workers: [{worker_id: 1, status: "idle", ...}]  ← url intentionally hidden
   ```
3. Submit a smoke batch (one trivial linux cell):
   ```bash
   curl -s -X POST $RELAY_URL/desktop/batch -H "Authorization: Bearer $AGENT_API_KEY" \
     -H "Content-Type: application/json" \
     -d '{"jobs":[{"platform":"linux","runtime":"python-3.12","files":{"main.py":"print(\"smoke-ok\")"},"entry_point":"python main.py","timeout":120}]}'
   ```
   Wait ~1–2 minutes (pip venv copy + execution), then:
   ```bash
   curl -s -H "Authorization: Bearer $AGENT_API_KEY" "$RELAY_URL/desktop/batch/<batch_id>?consume=true"
   # expect status=complete, one result, category=success, stdout "smoke-ok"
   ```
   Note: while the runner works through queued cells, pushed jobs arrive within
   seconds — there is nothing to poll except the batch result itself.
4. Let the pilot batch (and its artifacts) expire naturally (3 h TTL) or consume them.
5. First real work: merge a category manifest with `control/upload_request.json`
   only after a runner pilot is green — the `upload_verified` lane is unchanged.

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

