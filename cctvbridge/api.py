"""Talking to the portal: outgoing HTTPS only (no port is ever opened on the customer's router)."""
from __future__ import annotations

import logging
import platform
import socket
from urllib.parse import quote

from . import __version__

log = logging.getLogger("cctv-bridge")
PUSH_TIMEOUT = 8.0       # a live picture not taken within this: the portal counts as away (offline buffer)


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class Unauthorized(ApiError):
    pass


def system_info() -> dict:
    import os
    # the Android app says what it runs on (Python there only sees "Linux" and the host name "localhost")
    return {"host": (os.environ.get("CCTV_BRIDGE_HOST") or socket.gethostname())[:120],
            "os": (os.environ.get("CCTV_BRIDGE_OS") or f"{platform.system()} {platform.release()}")[:60],
            "arch": platform.machine()[:30], "version": __version__,
            # the Android app's own version ("1.0.18 (18)"), so the portal can tell which phones need the new app
            **({"app_version": os.environ["CCTV_APP_VERSION"][:40]} if os.environ.get("CCTV_APP_VERSION") else {})}


class Portal:
    def __init__(self, server: str, token: str = "") -> None:
        import requests
        from requests.adapters import HTTPAdapter
        if not server.startswith("https://") and not server.startswith(("http://127.0.0.1", "http://localhost")):
            raise ValueError("The portal address must start with https://")
        self.url = server.rstrip("/")
        self.s = requests.Session()
        self.s.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=32))
        osname = "Android" if "android" in system_info()["os"].lower() else platform.system()
        self.s.headers["User-Agent"] = f"cctv-bridge/{__version__} ({osname}; {platform.machine()})"
        if token:
            self.s.headers["X-Bridge-Token"] = token

    def _call(self, method: str, path: str, timeout: float = 20, ok=(200,), **kw):
        import requests
        try:
            r = self.s.request(method, self.url + path, timeout=timeout, **kw)
        except requests.RequestException as e:
            raise ApiError(0, f"portal not reachable ({type(e).__name__})") from e
        if r.status_code in ok:
            return r
        try:
            detail = r.json().get("detail") or r.reason
        except ValueError:
            detail = r.reason
        if r.status_code == 401:
            raise Unauthorized(401, str(detail))
        raise ApiError(r.status_code, str(detail))

    # pairing
    def pair(self, code: str, box_pub: str) -> dict:
        return self._call("POST", "/api/bridge/v2/pair", json={"code": code.strip(), "box_pub": box_pub,
                                                               **system_info()}).json()

    def claim_start(self, box_pub: str) -> dict:
        return self._call("POST", "/api/bridge/v2/claim/start", json={"box_pub": box_pub, **system_info()}).json()

    def claim_poll(self, poll: str) -> dict | None:
        r = self._call("POST", "/api/bridge/v2/claim/poll", json={"poll": poll}, ok=(200, 202))
        return r.json() if r.status_code == 200 else None

    # running
    def heartbeat(self, body: dict) -> dict:
        return self._call("POST", "/api/bridge/v2/heartbeat", json=body).json()

    def config(self) -> dict:
        return self._call("GET", "/api/bridge/v2/config").json()

    def commands(self, wait: int = 25) -> list[dict]:
        return self._call("GET", f"/api/bridge/v2/commands?wait={wait}", timeout=wait + 15).json().get("commands", [])

    def command_result(self, cmd_id: int, ok: bool, result: dict) -> None:
        self._call("POST", f"/api/bridge/v2/commands/{int(cmd_id)}", json={"ok": ok, "result": result}, timeout=60)

    def logs(self, lines: list[dict]) -> None:
        self._call("POST", "/api/bridge/v2/logs", json={"lines": lines}, timeout=30)

    def update(self) -> dict | None:
        r = self._call("GET", "/api/bridge/v2/update", ok=(200, 204))
        return r.json() if r.status_code == 200 else None

    def download(self, path: str, dest, max_bytes: int = 200_000_000) -> None:
        import requests
        try:
            with self.s.get(self.url + path, stream=True, timeout=60) as r:
                if r.status_code != 200:
                    raise ApiError(r.status_code, "download failed")
                n = 0
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        n += len(chunk)
                        if n > max_bytes:
                            raise ApiError(413, "download too large")
                        f.write(chunk)
        except requests.RequestException as e:
            raise ApiError(0, f"download failed ({type(e).__name__})") from e

    def push(self, camera_id: str, jpeg: bytes, view: bool = False, ondemand: bool = False):
        """One picture. view=True: a sharp picture for the portal's big live view only (not recorded).
        ondemand=True: a picture of a switched-off channel somebody watches (ondemand.py; shown only, never recorded)."""
        headers = {"Content-Type": "image/jpeg"}
        if view:
            headers["X-CCTV-View"] = "1"
        if ondemand:
            headers["X-CCTV-OnDemand"] = "1"
        return self.s.post(f"{self.url}/api/bridge/push/{quote(camera_id, safe='')}", data=jpeg, timeout=PUSH_TIMEOUT,
                           headers=headers)

    def stills(self, request_id: str, meta: dict, jpegs: list[bytes]) -> dict:
        """Hi-res stills asked for by the portal (stills.py): multipart, meta JSON + still0..n JPEGs."""
        import json
        files = [("meta", (None, json.dumps(meta, separators=(",", ":")), "application/json"))]
        files += [(f"still{i}", (f"still{i}.jpg", d, "image/jpeg")) for i, d in enumerate(jpegs)]
        return self._call("POST", f"/api/bridge/stills/{quote(request_id, safe='')}", files=files, timeout=15).json()

    def backfill(self, camera_id: str, body: bytes):
        """Pictures kept while the portal was away (buffer.pack records), oldest first. Recorded at their own time,
        never shown as live."""
        return self.s.post(f"{self.url}/api/bridge/v2/backfill/{quote(camera_id, safe='')}", data=body, timeout=60,
                           headers={"Content-Type": "application/x-cctv-frames"})
