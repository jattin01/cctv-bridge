"""A small stand-in for the CCTV portal for the emulator test (bridge API v2 only, plain HTTP on 127.0.0.1).

    python android/test/mock_portal.py 8765 /tmp/mock-state.json

Pairing code 123456 -> bridge BR-TEST-0001 with three cameras on the host's MediaMTX (seen from the emulator as
10.0.2.2:8554): "open" (no login), "locked" (admin + the right password, sealed to the bridge like the real portal
does) and "wrong" (wrong password: must fail with a login error, never be retried forever). The state file says
what the bridge did (pairings, heartbeats, pictures per camera, Wi-Fi state) for the test script.

Also (app 1.0.18 / bridge 2.5.0): /bridge/latest.json announces a version one above $APP_CODE whose file is $NEW_APK
(the app must find it, download it and check its SHA-256), and POST /test/still queues a "still" command for the
"open" camera; the bridge's multipart upload to /api/bridge/stills/<id> and the command result are recorded."""
import hashlib
import json
import os
import sys
from email.parser import BytesParser
from email.policy import HTTP
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cctvbridge import crypto  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
STATE = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/mock-state.json")
CAM_HOST = "10.0.2.2"
KEY = Ed25519PrivateKey.generate()
PUB = crypto.public_b64(KEY)
BID, TOKEN = "BR-TEST-0001", "test-token-" + str(int(time.time()))
lock = threading.Lock()
st = {"pairs": 0, "box_pub": "", "heartbeats": 0, "started_at": [], "frames": {}, "last": {}, "wifi": [], "versions": [],
      "manifest_gets": 0, "apk_gets": 0, "stills": [], "still_results": [], "app_versions": []}
APK = os.environ.get("NEW_APK", "")
APP_CODE = int(os.environ.get("APP_CODE") or 0)
COMMANDS: list = []
_next_cmd = [900]
_apk_sha = None


def apk_sha() -> str:
    global _apk_sha
    if _apk_sha is None:
        h = hashlib.sha256()
        with open(APK, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _apk_sha = h.hexdigest()
    return _apk_sha


def save():
    STATE.write_text(json.dumps(st, indent=1, default=str))


def config() -> dict:
    devs = []
    for i, (name, tpl, user, pwd) in enumerate([
            ("open", "rtsp://{host}:{port}/open", "", ""),
            ("locked", "rtsp://{user}:{password}@{host}:{port}/locked", "admin", "secret"),
            ("wrong", "rtsp://{user}:{password}@{host}:{port}/locked", "admin", "not-the-password")], start=1):
        devs.append({"id": i, "name": name, "kind": "ipcam", "profile": "custom", "host": CAM_HOST, "rtsp_port": 8554,
                     "http_port": 80, "onvif_port": None, "username": user,
                     "secret": crypto.seal(st["box_pub"], pwd, BID) if pwd else "", "rtsp_template": tpl, "options": {},
                     "channels": [{"channel": 1, "camera_id": f"cam-{name}", "stream": "sub", "enabled": True, "name": name}]})
    doc = {"type": "cctv-bridge-config", "bridge_id": BID, "version": 1, "issued_at": int(time.time()),
           "server": f"http://127.0.0.1:{PORT}", "site": {"id": 1, "name": "Emulator"},
           "settings": {"fps": 2, "height": 360, "heartbeat_sec": 5, "discovery": {"enabled": False}},
           "profiles": [], "devices": devs, "update": {"channel": "stable", "auto": False}}
    return crypto.sign(KEY, doc)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _authed(self):
        if self.headers.get("X-Bridge-Token") != TOKEN:
            self._json(401, {"detail": "unknown bridge"})
            return False
        return True

    def do_GET(self):
        if self.path == "/bridge/latest.json" and APK and APP_CODE:
            n = APP_CODE + 1
            with lock:
                st["manifest_gets"] += 1
                save()
            return self._json(200, {"version_code": n, "version_name": f"1.0.{n}", "bridge_version": "test",
                                    "url": f"http://127.0.0.1:{PORT}/bridge/android/CCTV-Android-1.0.{n}.apk",
                                    "sha256": apk_sha(), "size": os.path.getsize(APK), "min_supported_code": 0,
                                    "changelog": "emulator test"})
        if self.path.startswith("/bridge/android/") and APK:
            with lock:
                st["apk_gets"] += 1
                save()
            size = os.path.getsize(APK)
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.android.package-archive")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(APK, "rb") as f:
                while True:
                    chunk = f.read(1 << 16)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        if self.path.startswith("/api/bridge/v2/config"):
            if self._authed():
                self._json(200, config())
        elif self.path.startswith("/api/bridge/v2/commands"):
            if self._authed():
                for _ in range(30):
                    if COMMANDS:
                        break
                    time.sleep(0.1)
                with lock:
                    out, COMMANDS[:] = list(COMMANDS), []
                self._json(200, {"commands": out})
        elif self.path.startswith("/api/bridge/v2/update"):
            self.send_response(204); self.end_headers()
        else:
            self._json(404, {"detail": "not found"})

    def do_POST(self):
        raw = self._body()
        p = self.path
        if p == "/test/still":                           # the test script asks for one still of the "open" camera
            d = json.loads(raw or b"{}")
            with lock:
                _next_cmd[0] += 1
                COMMANDS.append({"id": _next_cmd[0], "kind": "still", "args": {
                    "request_id": d.get("rid") or f"emu{int(time.time())}", "camera_id": "cam-open",
                    "boxes": [{"track_ref": d.get("track") or "t1", "x1": 0.25, "y1": 0.25, "x2": 0.75, "y2": 0.75}],
                    "pad": 0.15, "deadline_ms": int(d.get("deadline_ms") or 8000), "mode": "crop"}})
            return self._json(200, {"ok": True})
        if p == "/api/bridge/v2/pair":
            d = json.loads(raw or b"{}")
            if d.get("code") != "123456":
                return self._json(400, {"detail": "wrong code"})
            with lock:
                st["pairs"] += 1
                st["box_pub"] = d.get("box_pub", "")
                save()
            return self._json(200, {"bridge_id": BID, "token": TOKEN, "signing_pub": PUB, "site": "Emulator",
                                    "site_id": 1, "name": "Emulator phone"})
        if p == "/api/bridge/v2/claim/start":
            return self._json(200, {"poll": "x", "claim_code": "ABC-123", "expires_in": 1800})
        if p == "/api/bridge/v2/claim/poll":
            self.send_response(202); self.end_headers(); return
        if not self._authed():
            return
        if p == "/api/bridge/v2/heartbeat":
            d = json.loads(raw or b"{}")
            with lock:
                st["heartbeats"] += 1
                if d.get("started_at") not in st["started_at"]:
                    st["started_at"].append(d.get("started_at"))
                st["versions"] = sorted(set(st["versions"]) | {d.get("version")})
                if d.get("app_version"):
                    st["app_versions"] = sorted(set(st["app_versions"]) | {d.get("app_version")})
                m = d.get("metrics") or {}
                st["last"] = {"t": time.time(), "cameras": d.get("cameras"), "wifi_state": m.get("wifi_state"),
                              "wifi_ssid": m.get("wifi_ssid"), "os": d.get("os")}
                if m.get("wifi_state") and (not st["wifi"] or st["wifi"][-1] != m.get("wifi_state")):
                    st["wifi"].append(m.get("wifi_state"))
                save()
            return self._json(200, {"bridge_id": BID, "site": "Emulator", "name": "Emulator phone",
                                    "cameras": {f"dev:{i}:1": f"cam-{n}" for i, n in ((1, "open"), (2, "locked"), (3, "wrong"))},
                                    "enabled": [], "removed": [], "config_version": 1, "commands": [], "update": None,
                                    "server_time": int(time.time()), "server_time_ms": int(time.time() * 1000)})
        if p.startswith("/api/bridge/push/"):
            cam = p.rsplit("/", 1)[1]
            with lock:
                st["frames"][cam] = st["frames"].get(cam, 0) + 1
                if st["frames"][cam] % 10 == 1:
                    save()
            return self._json(200, {"ok": True})
        if p.startswith("/api/bridge/stills/"):
            msg = BytesParser(policy=HTTP).parsebytes(b"Content-Type: " + self.headers["Content-Type"].encode()
                                                     + b"\r\n\r\n" + raw)
            meta, pics = None, []
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                data = part.get_payload(decode=True) or b""
                if name == "meta":
                    meta = json.loads(data)
                else:
                    pics.append({"name": name, "bytes": len(data), "sha_ok": hashlib.sha256(data).hexdigest()
                                 in [s.get("sha256") for s in (meta or {}).get("stills") or []]})
            with lock:
                st["stills"].append({"t": time.time(), "meta": meta, "pictures": pics})
                save()
            return self._json(200, {"ok": True, "saved": len(pics)})
        if p.startswith("/api/bridge/v2/commands/"):
            d = json.loads(raw or b"{}")
            with lock:
                st["still_results"].append(d.get("result"))
                save()
            return self._json(200, {"ok": True})
        if p.startswith("/api/bridge/v2/logs"):
            return self._json(200, {"ok": True})
        self._json(404, {"detail": "not found"})


if __name__ == "__main__":
    save()
    print(f"mock portal on 127.0.0.1:{PORT}, state {STATE}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
