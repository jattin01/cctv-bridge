"""Connection watchdog (2.7.0): a bridge that cannot reach the portal for a while restarts itself.

On 16 Dec 2026 a school bridge stopped talking to the portal at 20:34 and never tried again, although the computer
was on; somebody had to go there and restart it. Now a separate thread watches the last successful heartbeat:

* no successful heartbeat for `watchdog_min` minutes (default 5; 0 = off) -> a quick network check (name lookup,
  TCP connect, HTTPS to the portal's health page, each with a short timeout) is written to <home>/watchdog.json and
  the bridge exits with code 3; the launcher starts it again (the same way an update restarts it);
* if the clean exit hangs (a stuck thread), the process is ended hard after STOP_GRACE_SEC;
* when the internet itself is down a restart does not help, so the wait doubles after each restart in a row
  (5, 10, 20, 40, 60 min ...), capped at MAX_WAIT_SEC; it is reset by the first good heartbeat;
* after the bridge is back, one warning line ("was offline N min, restarted K times, reason ...") goes to the
  portal log, so the service team can see why it was offline.

Only bridges started by the launcher (installed ones) restart; a bridge run from source only logs.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("cctv-bridge")

DEFAULT_MIN = 5
CHECK_SEC = 15
STOP_GRACE_SEC = 30
MAX_WAIT_SEC = 3600


def limit_sec(settings: dict, restarts: int) -> float:
    """Seconds without a good heartbeat before the next restart (0 = watchdog off)."""
    try:
        mins = float(settings.get("watchdog_min", DEFAULT_MIN))
    except (TypeError, ValueError):
        mins = DEFAULT_MIN
    if mins <= 0:
        return 0.0
    return min(MAX_WAIT_SEC, max(60.0, mins * 60) * (2 ** max(0, min(restarts, 6))))


def net_check(server: str, timeout: float = 5.0) -> dict:
    """Why the portal is not reachable: dns / tcp / https, each True, False or an error text. Never raises."""
    out: dict = {"dns": None, "tcp": None, "https": None}
    try:
        u = urlparse(server)
        host, port = u.hostname or "", u.port or (443 if u.scheme == "https" else 80)
        ip = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)[0][4][0]
        out["dns"] = True
    except Exception as e:  # noqa: BLE001
        out["dns"] = f"{type(e).__name__}: {e}"[:120]
        return out
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            out["tcp"] = True
    except Exception as e:  # noqa: BLE001
        out["tcp"] = f"{type(e).__name__}: {e}"[:120]
        return out
    try:
        req = urllib.request.Request(server.rstrip("/") + "/api/health", headers={"User-Agent": "cctv-bridge-watchdog"})
        with urllib.request.urlopen(req, timeout=timeout * 2) as r:
            out["https"] = r.status
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        out["https"] = code if code else f"{type(e).__name__}: {e}"[:120]
    return out


def reason(diag: dict) -> str:
    if diag.get("dns") is not True:
        return "no internet or name lookup failing on this computer"
    if diag.get("tcp") is not True:
        return "the portal cannot be reached from this network (firewall / internet)"
    h = diag.get("https")
    if h == 200:
        return "the portal was reachable but the bridge was stuck"
    return f"the portal answered {h}"


class Watchdog:
    def __init__(self, agent, clock=time.time, exit_fn=os._exit, app_dir_fn=None) -> None:
        from . import updater
        self.ag = agent
        self.clock = clock
        self.exit_fn = exit_fn
        self.app_dir_fn = app_dir_fn or updater.app_dir
        self.file = Path(agent.home) / "watchdog.json"
        self.state = self._load()
        self.started = clock()
        self.fired = False
        self._thread: threading.Thread | None = None

    def _load(self) -> dict:
        try:
            d = json.loads(self.file.read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.state))
            os.replace(tmp, self.file)
        except OSError as e:
            log.warning("Watchdog state not saved: %s", e)

    def report(self) -> dict:
        """For the heartbeat metrics and the local page."""
        return {"watchdog_restarts": int(self.state.get("restarts") or 0),
                "watchdog_last": (self.state.get("last") or {}).get("at")}

    def check(self) -> str:
        """One look. Returns what it did: '', 'back' or 'restart' (tests call this directly)."""
        ag = self.ag
        if self.fired or not ag.ident.paired:
            return ""
        now = self.clock()
        last_ok = ag.last_heartbeat or 0.0
        restarts = int(self.state.get("restarts") or 0)
        if last_ok > self.started - 1 and restarts and self.state.get("down_since"):
            down = max(0, int(last_ok - float(self.state["down_since"])))
            why = (self.state.get("last") or {}).get("reason", "")
            log.warning("Back online after %d min without the portal; the watchdog restarted the bridge %d time(s) (%s)",
                        down // 60, restarts, why)
            self.state.update(restarts=0, down_since=None)
            self._save()
            return "back"
        limit = limit_sec(ag.settings, restarts)
        if not limit:
            return ""
        quiet = now - max(last_ok, self.started)
        if quiet < limit:
            return ""
        diag = net_check(ag.ident.server)
        why = reason(diag)
        self.state["down_since"] = self.state.get("down_since") or (last_ok or self.started)
        self.state["restarts"] = restarts + 1
        self.state["last"] = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                              "quiet_sec": int(quiet), "diag": diag, "reason": why}
        self._save()
        if self.app_dir_fn() is None:
            log.error("No contact with the portal for %d min (%s). Not installed by the installer: restart it by hand.",
                      quiet // 60, why)
            self.started = now                      # log again only after another full wait
            return ""
        log.error("No contact with the portal for %d min (%s) - restarting the bridge (restart %d in a row)",
                  quiet // 60, why, restarts + 1)
        self.fired = True
        from .updater import RESTART_CODE
        threading.Thread(target=self._hard_stop, args=(RESTART_CODE,), daemon=True, name="watchdog-stop").start()
        ag.shutdown(RESTART_CODE)
        return "restart"

    def _hard_stop(self, code: int) -> None:
        time.sleep(STOP_GRACE_SEC)
        log.error("Bridge did not stop within %d s - ending it hard", STOP_GRACE_SEC)
        for h in logging.getLogger("cctv-bridge").handlers:
            try:
                h.flush()
            except Exception:  # noqa: BLE001
                pass
        self.exit_fn(code)

    def start(self) -> None:
        def run() -> None:
            while not self.ag.stop.wait(CHECK_SEC):
                try:
                    self.check()
                except Exception:  # noqa: BLE001 - the watchdog must never stop the bridge by mistake
                    log.exception("Watchdog check failed")
        self._thread = threading.Thread(target=run, daemon=True, name="watchdog")
        self._thread.start()
