"""15 simultaneously live Node children; only eight may report connected sockets."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'runner'))
from network_observation import observed_run

class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.recv(1)  # hold connection until peer closes

class Server(socketserver.ThreadingTCPServer):
    request_queue_size = 32

with tempfile.TemporaryDirectory() as tmp, Server(('127.0.0.1', 0), Handler) as server:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = Path(tmp)
    (path/'child.js').write_text('''const fs=require('fs'), net=require('net');
const [id, port]=process.argv.slice(2);
fs.writeFileSync('ready'+id,'');
const timer=setInterval(()=>{if (!fs.existsSync('go'))return; clearInterval(timer);
if(+id%2===0){const s=net.connect(+port,'127.0.0.1',()=>setTimeout(()=>s.end(),3000));}
else setTimeout(()=>{},3000);},25);''')
    def run(i):
        reports = []
        # Spawn through a parent: a sampler watching only the root would miss Node.
        proc = observed_run(reports, 'execute', [sys.executable, '-c',
            'import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))',
            'node', 'child.js', str(i), str(server.server_address[1])],
            cwd=tmp, env=os.environ.copy(), capture_output=True, timeout=65)
        r, = reports
        assert proc.returncode == 0 and r['process_samples'] > 0
        assert r['peer_socket_observed'] == (i%2 == 0), (i, r)
        assert r['status'] == ('observed' if i%2 == 0 else 'not_observed'), (i,r)
    with ThreadPoolExecutor(max_workers=15) as pool:
        futures = [pool.submit(run,i) for i in range(15)]
        deadline = time.monotonic()+50
        while len(list(path.glob('ready*'))) != 15 and time.monotonic()<deadline:
            time.sleep(.05)
        (path/'go').touch()
        assert len(list(path.glob('ready*'))) == 15
        for f in futures: f.result()
    server.shutdown()
print('PASS: 15 concurrent process trees, 8 connected, 7 quiet')
