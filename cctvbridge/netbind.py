"""Android: keep the camera traffic on the Wi-Fi when the phone prefers mobile data.

Android sends a new connection out of the *default* network. When the phone decides the Wi-Fi is "poor" (or has no
internet) it makes mobile data the default, and every connection to 192.168.x.x then goes to the mobile network and
times out - all cameras stop although the Wi-Fi is still connected. The app keeps the Wi-Fi up (a network request)
and tells the bridge about it here; then:

* sockets of the bridge itself (requests, ONVIF, scans, channel queries) that go to a private / multicast address
  are bound to the Wi-Fi network before they connect (`install()` wraps socket.connect / connect_ex / sendto);
* FFmpeg is a separate program and cannot be bound from here, so its camera connection goes through a small relay
  inside the bridge (`relay_for()`): FFmpeg connects to 127.0.0.1, the relay connects to the camera over the Wi-Fi.

Nothing changes while the Wi-Fi is the default network (the normal case) or on a PC: `active()` is then False.
The binder is the app's `LanNet.bindFd(fd)` (Network.bindSocket); tests pass their own.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
import socket
import threading
import weakref
from urllib.parse import urlsplit, urlunsplit

log = logging.getLogger("cctv-bridge")

_lock = threading.Lock()
_binder = None                         # callable(fd) -> bool
_state: dict = {"wifi": False, "default": "", "state": "", "ssid": "", "camera_ssid": ""}
_installed = False
_bound_udp: "weakref.WeakSet" = weakref.WeakSet()
CGNAT = ipaddress.ip_network("100.64.0.0/10")


# ---------------------------------------------------------------- state from the app
def set_binder(fn) -> None:
    global _binder
    _binder = fn


def set_state(doc: str | dict) -> dict:
    """From the app: {"wifi": bool (a Wi-Fi network is connected), "default": "wifi|cellular|ethernet|none|other",
    "state": "ok|left|off", "ssid": current Wi-Fi name, "camera_ssid": the Wi-Fi the cameras worked on}."""
    d = json.loads(doc) if isinstance(doc, str) else dict(doc or {})
    with _lock:
        _state.update({"wifi": bool(d.get("wifi")), "default": str(d.get("default") or "")[:12],
                       "state": str(d.get("state") or "")[:8], "ssid": _clean_ssid(d.get("ssid")),
                       "camera_ssid": _clean_ssid(d.get("camera_ssid"))})
        return dict(_state)


def _clean_ssid(s) -> str:
    s = str(s or "").strip().strip('"')
    if s in ("<unknown ssid>", "0x"):
        return ""
    return "".join(ch for ch in s if ch.isprintable())[:64]


def state() -> dict:
    with _lock:
        return dict(_state)


def active() -> bool:
    """Bind LAN traffic to the Wi-Fi: only when a Wi-Fi is connected but is NOT the default network."""
    with _lock:
        return _binder is not None and _state["wifi"] and _state["default"] not in ("wifi", "ethernet", "")


def wifi_report() -> dict:
    """For the heartbeat: wifi_state ok|left|off and the Wi-Fi name to come back to (when known)."""
    s = state()
    if not s["state"]:
        return {}
    out = {"wifi_state": s["state"]}
    name = s["camera_ssid"] if s["state"] != "ok" else (s["ssid"] or s["camera_ssid"])
    if name:
        out["wifi_ssid"] = name
    return out


# ---------------------------------------------------------------- which addresses are "the LAN"
def is_lan(host) -> bool:
    try:
        a = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    if a.version != 4 or a.is_loopback or a in CGNAT:
        return False
    return a.is_private or a.is_link_local or a.is_multicast or str(a) == "255.255.255.255"


def _bind(sock) -> bool:
    fn = _binder
    if fn is None:
        return False
    try:
        return bool(fn(sock.fileno()))
    except Exception as e:  # noqa: BLE001 - Wi-Fi gone meanwhile: connect normally
        log.debug("bind to Wi-Fi failed: %s", type(e).__name__)
        return False


def _wants(sock, address) -> bool:
    return (sock.family == socket.AF_INET and isinstance(address, tuple) and len(address) >= 2
            and is_lan(address[0]) and active())


# ---------------------------------------------------------------- socket wrappers
def install() -> None:
    """Wrap socket.socket.connect / connect_ex / sendto once (only the bridge process on Android calls this)."""
    global _installed
    if _installed:
        return
    _installed = True
    cls = socket.socket
    orig_connect, orig_connect_ex, orig_sendto = cls.connect, cls.connect_ex, cls.sendto

    def connect(self, address):
        if _wants(self, address):
            _bind(self)
        return orig_connect(self, address)

    def connect_ex(self, address):
        if _wants(self, address):
            _bind(self)
        return orig_connect_ex(self, address)

    def sendto(self, data, *args):
        address = args[-1] if args else None
        if self not in _bound_udp and _wants(self, address):
            if _bind(self):
                _bound_udp.add(self)
        return orig_sendto(self, data, *args)

    cls.connect, cls.connect_ex, cls.sendto = connect, connect_ex, sendto


def setup_from_env() -> None:
    """The Android app: CCTV_LAN_BIND=1 -> use its LanNet class through Chaquopy."""
    if os.environ.get("CCTV_LAN_BIND") != "1" or _binder is not None:
        return
    try:
        from java import jclass  # type: ignore  # Chaquopy
        lan = jclass("ai.welovegoogle.cctv.LanNet")
        set_binder(lambda fd: lan.bindFd(int(fd)))
        install()
        log.info("Camera traffic follows the Wi-Fi (also when mobile data is the default)")
    except Exception as e:  # noqa: BLE001
        log.warning("Wi-Fi binding not available: %s", e)


# ---------------------------------------------------------------- relay for FFmpeg
class Relay:
    """127.0.0.1:<port> -> camera host:port, each upstream connection bound to the Wi-Fi."""

    def __init__(self, host: str, port: int, connect_timeout: float = 8.0) -> None:
        self.host, self.port, self.timeout = host, int(port), connect_timeout
        self.lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.lsock.bind(("127.0.0.1", 0))
        self.lsock.listen(8)
        self.lsock.settimeout(1.0)
        self.local_port = self.lsock.getsockname()[1]
        self._stop = threading.Event()
        self._socks: list[socket.socket] = []
        threading.Thread(target=self._accept, daemon=True, name="lan-relay").start()

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                c, _ = self.lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                up = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                up.settimeout(self.timeout)
                _bind(up)                                   # always over the Wi-Fi (that is why the relay exists)
                up.connect((self.host, self.port))
                up.settimeout(None)
            except OSError:
                c.close()
                continue
            c.settimeout(None)
            self._socks += [c, up]
            for a, b in ((c, up), (up, c)):
                threading.Thread(target=_pump, args=(a, b), daemon=True, name="lan-relay-pump").start()

    def close(self) -> None:
        self._stop.set()
        for s in [self.lsock, *self._socks]:
            try:
                s.close()
            except OSError:
                pass


def _pump(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


DEFAULT_PORTS = {"rtsp": 554, "rtsps": 322, "http": 80, "https": 443}


def relay_for(url: str) -> tuple[str, Relay | None]:
    """(address FFmpeg should open, relay to close afterwards). The same address and None when not needed."""
    try:
        u = urlsplit(url)
        host = u.hostname or ""
    except ValueError:
        return url, None
    if not active() or not is_lan(host) or u.scheme not in ("rtsp", "http"):
        return url, None
    port = u.port or DEFAULT_PORTS.get(u.scheme, 80)
    r = Relay(host, port)
    login = u.netloc.rsplit("@", 1)[0] + "@" if "@" in u.netloc else ""
    return urlunsplit((u.scheme, f"{login}127.0.0.1:{r.local_port}", u.path, u.query, u.fragment)), r
