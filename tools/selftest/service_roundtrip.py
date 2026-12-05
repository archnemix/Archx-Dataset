"""Run the synthetic app/library/artifact round trip against a private loopback relay."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.request import urlopen

import platform
import re

full = '--all-runtimes' in sys.argv
os_name = {'Linux':'linux','Windows':'windows','Darwin':'macos'}[platform.system()]
ROOT = Path(__file__).resolve().parents[2]
with tempfile.TemporaryDirectory() as tmp:
    workflow = (ROOT/f'.github/workflows/runner_{os_name}.yml').read_text()
    tags = re.search(r'^ +RUNTIME_TAGS: (.+)$', workflow, re.M)[1]
    relay = 'http://127.0.0.1:8797/dataset_verification'
    env = dict(os.environ, RELAY_URL=relay, RUNNER_API_KEY='fixture-runner', AGENT_API_KEY='fixture-agent',
               PERSIST_DIR=tmp, PUSH_URL_HOST_SUFFIX='*', RUNNER_MODE='push', RUNNER_ID={'linux':'1','macos':'21','windows':'41'}[os_name], RUNNER_OS=os_name,
               RUNTIME_TAGS=tags, MAX_CONCURRENT_JOBS='15',
               RUNNER_PORT='8798', RUNNER_LOCAL_URL='http://127.0.0.1:8798', BASE_VENV_DIR=(r'C:\venvs' if os_name == 'windows' else '/opt/venvs') if full else tmp,
               SMOKE_WORKER_PLATFORM=os_name, SMOKE_SCOPE='full' if full else 'service-only', SMOKE_BATCH_DEADLINE_SECONDS='780' if full else '120')
    children = []
    def launch(argv, cwd):
        children.append(subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.DEVNULL))
    try:
        launch([sys.executable,'-m','uvicorn','main:app','--port','8797'], ROOT/'space')
        for _ in range(40):
            try:
                with urlopen(relay+'/health', timeout=1): break
            except OSError: time.sleep(.25)
        launch([sys.executable,'tools/runner/worker.py'],ROOT)
        subprocess.run([sys.executable,'tools/smoke/relay_roundtrip.py'], env=env, cwd=ROOT, check=True)
    finally:
        for p in reversed(children):
            p.kill()
            p.wait()
