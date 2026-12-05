"""Build a base for each advertised interpreter, never substitute another minor."""
import os
from pathlib import Path
import subprocess
import sys

root = Path(sys.argv[1])
cache = Path(os.environ['RUNNER_TOOL_CACHE']) / 'Python'
for minor in range(10, 15):
    version = f'3.{minor}'
    candidates = sorted(cache.glob(f'{version}.*/*/' + ('python.exe' if os.name == 'nt' else 'bin/python3')), reverse=True)
    for exe in candidates:
        probe = subprocess.run([exe, '-c', 'import platform; print(platform.python_version())'], capture_output=True, text=True)
        if probe.returncode == 0 and probe.stdout.strip().startswith(version + '.'):
            break
    else:
        raise SystemExit(f'Missing Python {version} in setup-python cache')
    subprocess.run([exe, '-m', 'venv', '--copies', root / f'venv-{version}'], check=True)
