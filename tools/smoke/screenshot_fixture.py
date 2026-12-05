"""Synthetic hosted-runner screenshot check. Copied into an isolated test cell."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

paths = [shutil.which('google-chrome'), '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome']
for root in ('ProgramFiles', 'ProgramFiles(x86)'):
    if os.environ.get(root):
        paths.append(Path(os.environ[root])/'Google/Chrome/Application/chrome.exe')
        paths.append(Path(os.environ[root])/'Microsoft/Edge/Application/msedge.exe')
browser = next(str(p) for p in paths if p and Path(p).is_file())
port = int(Path('port').read_text())
output = Path('outputs/page.png').resolve()
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
    subprocess.run([browser, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                    f'--user-data-dir={profile}', '--window-size=320,240', f'--screenshot={output}',
                    f'http://127.0.0.1:{port}/index.html'], timeout=90, check=True)
assert output.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
