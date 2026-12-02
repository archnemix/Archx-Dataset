# Round-trip smoke (agent → HF relay → macOS runner → agent)

Live proof that the whole pipeline works end to end.

- `trigger.txt` — edit + push to auto-run both workflows:
  - `runner-macos` (`.github/workflows/runner_macos.yml`) — boots a macOS runner,
    registers with the relay as an online worker (RUNNER_API_KEY), waits for pushes.
  - `relay-smoke` (`.github/workflows/relay_smoke.yml`) — agent side: waits for the
    macOS worker to come online, submits the custom example
    (`tools/smoke/relay_roundtrip.py`), polls for the verdict, downloads + verifies
    the artifact, consumes the batch.
- `results/` — run logs committed back to the repository by the workflows
  (`relay-smoke-<run_id>.log`, `macos-runner-<run_id>.log`, `preflight-runner-<run_id>.log`).
  Scrubbed of secrets by construction: timestamps, statuses, hashes, the relay host only.
  Never samples, never keys.

Re-running the round-trip = bump `trigger.txt` and push. Each run costs macOS
minutes (10× multiplier) — don't run it in a loop.
