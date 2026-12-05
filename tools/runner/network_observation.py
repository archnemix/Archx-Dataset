"""Opt-in phase telemetry. No packet capture, URLs, addresses or process output."""
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time

import psutil

# CPython audit events catch short calls which may fall between socket samples.
# Never inspect the request, address, or other audit arguments except socket family.
_HOOK = '''import sys, os, socket
_root = os.path.dirname(__file__)
_seen = set()
def _mark(name):
    if name not in _seen:
        _seen.add(name)
        try:
            with open(os.path.join(_root, name), 'ab'): pass
        except OSError: pass

def _audit(event, args):
    if event == 'http.client.send': _mark('http_send')
    elif event in ('socket.connect','socket.sendto') and args[0].family in (socket.AF_INET, socket.AF_INET6): _mark('inet_attempt')
sys.addaudithook(_audit)
_mark('hook_loaded')
'''


class Observation:
    def __init__(self, phase):
        self.dir = tempfile.TemporaryDirectory(prefix='archx-observe-')
        self.path = Path(self.dir.name)
        (self.path / 'sitecustomize.py').write_text(_HOOK)
        self.stop = threading.Event()
        self.thread = None
        self.start = time.monotonic()
        self.report = dict(version=1, phase=phase, elapsed_ms=0, process_samples=0,
                           inspection_errors=0, peer_socket_observed=False)

    def environment(self, env):
        inherited = env.get('PYTHONPATH')
        return dict(env, PYTHONPATH=str(self.path) + (os.pathsep + inherited if inherited else ''))

    def watch(self, proc):
        def sample():
            try:
                root = psutil.Process(proc.pid)
                while root.is_running() and not self.stop.is_set():
                    for child in [root, *root.children(recursive=True)]:
                        try:
                            if child.is_running():
                                sockets = child.net_connections(kind='inet')
                                self.report['process_samples'] += 1
                                if any(s.raddr for s in sockets):
                                    self.report['peer_socket_observed'] = True
                        except psutil.NoSuchProcess:
                            pass
                        except (psutil.Error, OSError):
                            self.report['inspection_errors'] += 1
                    self.stop.wait(.05)
            except psutil.NoSuchProcess:
                pass
            except (psutil.Error, OSError):
                self.report['inspection_errors'] += 1
        self.thread = threading.Thread(target=sample, daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
        r = self.report
        for key in ('hook_loaded', 'http_send', 'inet_attempt'):
            r[key] = (self.path / key).exists()
        observed = r['peer_socket_observed'] or r['http_send'] or r['inet_attempt']
        r['status'] = ('observed' if observed else 'not_observed' if r['hook_loaded'] or r['process_samples'] else 'unavailable')
        r['elapsed_ms'] = round((time.monotonic() - self.start)*1000)
        self.dir.cleanup()


def observed_run(reports, phase, argv, *, capture_output, env, timeout, input=None, **kwargs):
    obs = Observation(phase)
    reports.append(obs.report)
    try:
        with subprocess.Popen(argv, env=obs.environment(env), stdin=subprocess.PIPE if input is not None else None,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs) as p:
            obs.watch(p)
            try:
                out, err = p.communicate(input=input, timeout=timeout)
            except BaseException:
                p.kill()
                p.wait()
                raise
            return subprocess.CompletedProcess(argv, p.returncode, out, err)
    finally:
        obs.close()
