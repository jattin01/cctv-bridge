"""Entry for the Android app (Python inside the app through Chaquopy): the bridge runs in the app's foreground
service, the same agent as on a PC. The app passes where to keep its data, the portal, what phone it is, its Wi-Fi
address and the FFmpeg program (OpenCV on Android has no FFmpeg, so RTSP goes through it)."""
from __future__ import annotations

import json
import os
import threading

_agent = None
_thread: threading.Thread | None = None
_lock = threading.Lock()


def start(home: str, server: str, os_name: str, host: str, ffmpeg: str = "", lan_ips: str = "", code: str = "",
          app_version: str = "") -> str:
    """Start the bridge (once). With a code: pair with it (first start pairs straight away, no claim code)."""
    global _agent, _thread
    with _lock:
        code = (code or "").strip()
        os.environ["CCTV_BRIDGE_HOME"] = home
        os.environ["CCTV_BRIDGE_OS"] = os_name
        os.environ["CCTV_BRIDGE_HOST"] = host
        os.environ["CCTV_BRIDGE_LAN_IPS"] = lan_ips
        if app_version:
            os.environ["CCTV_APP_VERSION"] = app_version
        if ffmpeg:
            os.environ["CCTV_FFMPEG"] = ffmpeg
        os.environ["CCTV_LAN_BIND"] = "1"
        from . import netbind
        netbind.setup_from_env()
        if _thread is not None and _thread.is_alive():
            if code:
                pair(code, server)
                return "paired"
            return "running"
        if code:
            os.environ["CCTV_PAIR_CODE"] = code
            from .state import Identity, home as home_dir
            ident = Identity.load(home_dir())
            if ident.paired:                         # paired before: the new code moves it to the new bridge
                ident.token = ident.bridge_id = ""
                ident.save(home_dir())
        else:
            os.environ.pop("CCTV_PAIR_CODE", None)
        from .agent import Agent
        _agent = Agent(server or None)
        _thread = threading.Thread(target=_agent.run, daemon=True, name="bridge")
        _thread.start()
        return "started"


def set_lan_ips(lan_ips: str) -> None:
    os.environ["CCTV_BRIDGE_LAN_IPS"] = lan_ips


def set_wifi(doc: str) -> str:
    """The phone's Wi-Fi as the app sees it (see netbind.set_state); answers what the bridge will use."""
    from . import netbind
    st = netbind.set_state(doc)
    return json.dumps({**st, "binding": netbind.active()})


def pair(code: str, server: str = "") -> str:
    """Pair with a 6-digit code from the portal. A phone paired before is moved to the new code's bridge."""
    ag = _agent
    if ag is None:
        raise RuntimeError("the bridge is not running")
    if ag.ident.paired:
        ag._unpair()
    d = ag.pair(code.strip(), server or None)
    return d.get("bridge_id", "")


def status() -> str:
    ag = _agent
    if ag is None:
        return json.dumps({"running": False})
    ok = sum(1 for w in list(ag.workers.values()) if w.ok)
    return json.dumps({"running": _thread is not None and _thread.is_alive(), "paired": ag.ident.paired,
                       "bridge_id": ag.ident.bridge_id, "site": ag.ident.site, "message": ag.message,
                       "cameras": len(ag.workers), "cameras_ok": ok, "backlog": ag.buffer.stats()["frames"]})


def stop() -> None:
    ag = _agent
    if ag is not None:
        ag.shutdown(0)
