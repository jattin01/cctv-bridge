"""Local page on the bridge machine: http://localhost:47652 (this machine only).

Shows the pairing code / status, the cameras being sent, devices found on the network and the log. Protected
against other websites: only answers Host localhost/127.0.0.1 (DNS rebinding) and changes need a custom header
that a browser never sends cross-site without the bridge's permission (it gives none).
"""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from . import logs as logmod

log = logging.getLogger("cctv-bridge")
PORT = 47652

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>CCTV Bridge</title><style>
:root{color-scheme:light dark;--bg:#0f1419;--p:#161c23;--l:#26303a;--fg:#e6eaee;--m:#9aa6b2;--a:#f5b83d;--ok:#4cc38a;--bad:#f0766b}
@media (prefers-color-scheme:light){:root{--bg:#f6f7f9;--p:#fff;--l:#d0d5da;--fg:#111;--m:#5b6670;--a:#b7791f;--ok:#1f8a5a;--bad:#c0392b}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:860px;margin:0 auto;padding:24px 16px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 10px}
.card{background:var(--p);border:1px solid var(--l);border-radius:12px;padding:18px;margin:14px 0}.m{color:var(--m);font-size:13px}
.code{font:600 40px/1.2 ui-monospace,Menlo,Consolas,monospace;letter-spacing:.15em;color:var(--a)}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{text-align:left;padding:7px 6px;border-top:1px solid var(--l)}
.ok{color:var(--ok)}.bad{color:var(--bad)}input{font:inherit;padding:9px 11px;border-radius:8px;border:1px solid var(--l);background:var(--bg);color:var(--fg)}
button{font:inherit;padding:9px 16px;border-radius:8px;border:0;background:var(--a);color:#1a1300;font-weight:600;cursor:pointer;min-height:40px}
pre{white-space:pre-wrap;font-size:12px;max-height:320px;overflow:auto;background:var(--bg);padding:10px;border-radius:8px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end}</style></head><body><main>
<h1>CCTV Bridge</h1><div class="m" id="ver"></div>
<div class="card" id="status"></div>
<div class="card" id="pair" hidden><h2>Pair with a code from the portal</h2>
<p class="m">Portal → Bridges → Add bridge shows a 6-digit code. Or give the portal the code shown above.</p>
<div class="row"><label>Code<br><input id="code" inputmode="numeric" maxlength="12" placeholder="123456"></label>
<label>Portal<br><input id="server" size="34"></label><button onclick="pair()">Pair</button></div><p id="pmsg" class="m"></p></div>
<div class="card"><h2>Cameras being sent</h2><table id="cams"></table></div>
<div class="card"><h2>Found on this network</h2><p class="m">Add them in the portal: Devices → Add device → through this bridge.</p>
<button onclick="post('/api/scan').then(load)">Scan now</button><p id="diag" class="m"></p><table id="found"></table></div>
<div class="card"><h2>Log</h2><pre id="log"></pre></div></main><script>
const H={'X-CCTV-Bridge':'1','Content-Type':'application/json'};
const post=(u,b)=>fetch(u,{method:'POST',headers:H,body:JSON.stringify(b||{})}).then(r=>r.json());
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function pair(){post('/api/pair',{code:code.value,server:server.value}).then(d=>{pmsg.textContent=d.error||'Paired with '+d.site;load()})}
async function load(){const d=await (await fetch('/api/status')).json();ver.textContent='Version '+d.version+' · data in '+d.home;
status.innerHTML=d.paired?`<h2>${esc(d.bridge_id)} · site “${esc(d.site)}”</h2><div>${esc(d.message)}</div><div class="m">Portal ${esc(d.server)} · last heartbeat ${d.heartbeat_ago??'–'} s ago</div>`
:`<h2>Not paired yet</h2>${d.claim_code?`<div class="m">In the portal: Bridges → Add bridge → “I have a code from the bridge”:</div><div class="code">${esc(d.claim_code)}</div>`:''}<div class="m">${esc(d.message)}</div>`;
pair.hidden=d.paired;if(!server.value)server.value=d.server;
cams.innerHTML='<tr><th>Camera</th><th>State</th><th>fps</th><th>sent</th></tr>'+d.cameras.map(c=>`<tr><td>${esc(c.name)}</td><td class="${c.ok?'ok':'bad'}">${c.ok?'sending':esc(c.error)}</td><td>${c.fps}</td><td>${c.sent}</td></tr>`).join('');
found.innerHTML=d.scanning?'<tr><td>Scanning…</td></tr>':'<tr><th>Address</th><th>Type</th><th>Make (guess)</th><th>Ports</th></tr>'+d.found.map(f=>`<tr><td>${esc(f.host)}</td><td>${esc(f.kind)}${f.onvif?' · ONVIF':''}</td><td>${esc((f.guess||[]).join(', ')||f.hardware)}</td><td>${esc((f.ports||[]).join(' '))}</td></tr>`).join('');
diag.textContent=d.scanning?'':[(d.diag||{}).summary,...((d.diag||{}).problems||[]).map(p=>p.text)].filter(Boolean).join(' ');
log.textContent=d.log.join('\\n');}
load();setInterval(load,4000);</script></body></html>"""


def start(agent) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"cctv-bridge/{__version__}"

        def log_message(self, *a):  # quiet
            pass

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0].lower()
            return host in ("localhost", "127.0.0.1", "[::1]")

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, d: dict) -> None:
            self._send(code, json.dumps(d).encode(), "application/json")

        def do_GET(self):  # noqa: N802
            if not self._host_ok():
                return self._send(403, b"forbidden", "text/plain")
            if self.path == "/":
                return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            if self.path == "/api/status":
                import time
                ag = agent
                return self._json(200, {
                    "version": __version__, "home": str(ag.home), "paired": ag.ident.paired, "bridge_id": ag.ident.bridge_id,
                    "site": ag.ident.site, "server": ag.ident.server, "message": ag.message,
                    "claim_code": "" if ag.ident.paired else ag.ident.claim_code,
                    "heartbeat_ago": int(time.time() - ag.last_heartbeat) if ag.last_heartbeat else None,
                    "cameras": ag.camera_report(), "found": ag.local.found, "scanning": ag.scanning,
                    "diag": getattr(ag, "last_diag", {}),
                    "log": logmod.tail(ag.log_path, 60)})
            self._send(404, b"not found", "text/plain")

        def do_POST(self):  # noqa: N802
            if not self._host_ok() or self.headers.get("X-CCTV-Bridge") != "1":
                return self._send(403, b"forbidden", "text/plain")
            n = min(int(self.headers.get("Content-Length") or 0), 10_000)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = {}
            if self.path == "/api/pair":
                if agent.ident.paired:
                    return self._json(409, {"error": "already paired - remove the bridge in the portal first"})
                try:
                    d = agent.pair(str(body.get("code", "")), str(body.get("server") or "") or None)
                    return self._json(200, {"ok": True, "site": d.get("site")})
                except Exception as e:  # noqa: BLE001
                    return self._json(400, {"error": str(e)})
            if self.path == "/api/scan":
                if agent.ident.paired and not agent.scanning:
                    threading.Thread(target=agent.scan, daemon=True).start()
                return self._json(200, {"ok": True})
            self._send(404, b"not found", "text/plain")

    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="local-ui").start()
    log.info("Local page: http://localhost:%d", PORT)
    return srv
