"""On-demand live view of a switched-off recorder channel (bridge 2.6.0+, 14 Dec 2026).

A channel that is switched off in the portal is not read at all. When somebody opens its live view in the portal,
the portal sends the command

    ondemand_start {camera_id, device_id, channel, lease_sec, fps, height, quality, cap, max_sec}

and the bridge reads that channel's SUB-stream at a low rate and posts the pictures like a normal camera, with the
header X-CCTV-OnDemand: 1. The portal only shows them to the people watching: they are never recorded, searched,
analysed or kept in the offline buffer.

It stops by itself - the portal does not have to be reachable for that:

* lease: every picture the portal takes is answered {"ondemand": {"sec": N}} (N <= MAX_LEASE). Nothing renewed
  for N seconds (nobody watching, portal unreachable or restarted) = stop. Before the first picture the lease is
  lease_sec + START_GRACE (the camera needs a few seconds to answer).
* the portal answers 410 (nobody watches any more), or sends "ondemand_stop" = stop at once.
* hard limit max_sec from the start (default 1800 s, at most 3600 s), whatever the portal says.
* the channel is switched on meanwhile (then it is sent normally), or is no longer in the config.

At most `cap` sessions (the site's limit from the portal, default 4) and never more than HARD_CAP on one bridge;
one more is answered {"status": "skipped", "reason": "cap"}. Device passwords stay sealed to this bridge as always.
"""
from __future__ import annotations

import logging
import threading
import time

from . import crypto, devices
from .camera import CameraWorker

log = logging.getLogger("cctv-bridge")

HARD_CAP = 8                      # never more on-demand streams than this on one bridge, whatever the portal says
DEFAULT_CAP = 4
DEFAULT_LEASE, MIN_LEASE, MAX_LEASE = 60, 5, 120
START_GRACE = 20                  # extra seconds for the first picture (RTSP connect + first key frame)
DEFAULT_MAX_SEC, MIN_MAX_SEC, MAX_MAX_SEC = 1800, 30, 3600
REASONS = ("cap", "no_channel", "on", "error")


def _num(v, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(float(v), hi))
    except (TypeError, ValueError):
        return default


class OnDemandWorker(CameraWorker):
    """A CameraWorker for one switched-off channel while somebody watches it: no offline buffer, no sharp view,
    pictures marked as on-demand, stops on its own (lease / hard limit / portal says 410)."""

    def __init__(self, key: str, name: str, kind: str, source: str, registry, portal, settings: dict,
                 camera_id: str, lease: float, max_sec: float, on_end=None) -> None:
        super().__init__(key, name, kind, source, registry, portal, settings, None, buffer=None)
        self.camera_id = camera_id
        self.lease = lease
        self.started = time.time()
        self.until = self.started + lease + START_GRACE
        self.hard_until = self.started + max_sec
        self.end_reason = ""
        self._on_end = on_end
        self._ended = threading.Event()

    # -- CameraWorker hooks
    def _push(self, data: bytes):
        return self.portal.push(self.camera_id, data, ondemand=True)

    def _refused(self, r) -> bool:
        if r.status_code in (404, 409, 410):           # nobody watches / switched on / camera gone: stop now
            self.end(f"portal answered {r.status_code}")
            return True
        return False

    def _answer(self, r) -> None:
        try:
            d = (r.json() or {}).get("ondemand")
        except ValueError:
            return
        if isinstance(d, dict):
            self.until = time.time() + _num(d.get("sec"), MIN_LEASE, MAX_LEASE, self.lease)

    def want_view(self, want: dict) -> None:         # the sharp big view is for switched-on cameras only
        return

    # -- own
    def renew(self, lease: float) -> None:
        self.until = max(self.until, time.time() + lease)

    def expired(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if now >= self.hard_until:
            return "hard time limit"
        if now >= self.until:
            return "nobody watching (lease ran out)"
        return ""

    def start(self) -> None:
        super().start()
        threading.Thread(target=self._watch, daemon=True, name=f"od-watch-{self.key[:20]}").start()

    def _watch(self) -> None:
        while not self._stop.is_set():
            why = self.expired()
            if why:
                self.end(why)
                return
            self._stop.wait(1.0)

    def end(self, reason: str) -> None:
        if self._ended.is_set():
            return
        self._ended.set()
        self.end_reason = reason
        self.stop()
        log.info("%s: on-demand view stopped (%s, %.0f s)", self.name, reason, time.time() - self.started,
                 extra={"ship": True})
        if self._on_end:
            try:
                self._on_end(self)
            except Exception:  # noqa: BLE001
                pass


class OnDemand:
    """The bridge's on-demand sessions (camera_id -> OnDemandWorker)."""

    def __init__(self, agent) -> None:
        self.agent = agent
        self.sessions: dict[str, OnDemandWorker] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ commands
    def handle(self, kind: str, args: dict) -> tuple[bool, dict]:
        if kind == "ondemand_stop":
            return True, self.stop(str(args.get("camera_id") or ""), "portal asked")
        return self.start(args)

    def _channel(self, device_id: int, channel: int, camera_id: str) -> tuple[dict | None, dict | None]:
        for dev in self.agent.config.get("devices") or []:
            if int(dev.get("id") or 0) != device_id:
                continue
            for ch in dev.get("channels") or []:
                if int(ch.get("channel") or 0) == channel and (not camera_id or ch.get("camera_id") == camera_id):
                    return dev, ch
            return dev, None
        return None, None

    def start(self, args: dict) -> tuple[bool, dict]:
        def skip(reason: str, message: str) -> tuple[bool, dict]:
            return True, {"status": "skipped", "reason": reason, "message": message}

        camera_id = str(args.get("camera_id") or "")[:60]
        try:
            device_id, channel = int(args.get("device_id") or 0), int(args.get("channel") or 0)
        except (TypeError, ValueError):
            return skip("no_channel", "bad device / channel")
        lease = _num(args.get("lease_sec"), MIN_LEASE, MAX_LEASE, DEFAULT_LEASE)
        max_sec = _num(args.get("max_sec"), MIN_MAX_SEC, MAX_MAX_SEC, DEFAULT_MAX_SEC)
        cap = int(_num(args.get("cap"), 0, HARD_CAP, DEFAULT_CAP))
        if not camera_id or not device_id or not channel:
            return skip("no_channel", "camera, device and channel are needed")
        dev, ch = self._channel(device_id, channel, camera_id)
        if dev is None or ch is None:
            return skip("no_channel", "this bridge does not have that channel (settings not loaded yet?)")
        if ch.get("enabled"):
            return skip("on", "this camera is switched on - it is sent normally")
        with self._lock:
            w = self.sessions.get(camera_id)
            if w is not None and not w._ended.is_set():
                w.renew(lease)
                return True, {"status": "ok", "message": "already running", "running": len(self.sessions)}
            n = sum(1 for x in self.sessions.values() if not x._ended.is_set())
            if n >= cap:
                return skip("cap", f"{n} switched-off camera(s) are already being watched on this bridge (limit {cap})")
        try:
            pwd = self.agent.keys.open_sealed(dev.get("secret") or "", self.agent.ident.bridge_id)
        except crypto.CryptoError:
            return skip("error", "the device password cannot be opened on this bridge - type it again in the portal")
        extra = (self.agent.config.get("profiles") or []) + self.agent.registry.profiles
        try:
            src = devices.source_for(dev, channel, "sub", pwd, extra)     # always the small stream
        except Exception as e:  # noqa: BLE001
            return skip("error", str(e)[:200])
        hub = getattr(self.agent, "hik", None)
        guard = hub.guards.get(device_id) if hub is not None else None
        if guard is not None and guard.locked:          # lockout safety: no login while the device is stopped
            return skip("error", guard.reason)
        settings = {**self.agent.settings,
                    "fps": _num(args.get("fps"), 0.5, 5, 2), "height": int(_num(args.get("height"), 240, 720, 360)),
                    "quality": int(_num(args.get("quality"), 40, 90, 70))}
        name = ch.get("name") or f"{dev.get('name')} CH{channel}"
        w = OnDemandWorker(f"od:{device_id}:{channel}", name, dev.get("kind") or "dvr", src, self.agent.registry,
                           self.agent.portal, settings, camera_id, lease, max_sec, on_end=self._forget)
        w.guard = guard
        with self._lock:
            old = self.sessions.get(camera_id)
            if old is not None and not old._ended.is_set():        # started by a parallel command meanwhile
                old.renew(lease)
                return True, {"status": "ok", "message": "already running", "running": len(self.sessions)}
            if sum(1 for x in self.sessions.values() if not x._ended.is_set()) >= cap:
                return skip("cap", f"switched-off cameras already watched on this bridge (limit {cap})")
            self.sessions[camera_id] = w
        w.start()
        log.info("%s: on-demand view started (switched-off camera, %.1f pictures/s, not recorded)", name,
                 settings["fps"], extra={"ship": True})
        return True, {"status": "ok", "message": "started", "running": len(self.sessions)}

    def _forget(self, w: OnDemandWorker) -> None:
        with self._lock:
            if self.sessions.get(w.camera_id) is w:
                del self.sessions[w.camera_id]

    def stop(self, camera_id: str, reason: str) -> dict:
        with self._lock:
            w = self.sessions.get(camera_id)
        if w is None:
            return {"status": "ok", "message": "not running"}
        w.end(reason)
        return {"status": "ok", "message": "stopped"}

    # ------------------------------------------------------------ housekeeping
    def sync(self) -> None:
        """After a config change: stop sessions whose channel is now switched on (sent normally) or gone."""
        with self._lock:
            items = list(self.sessions.items())
        for cid, w in items:
            try:
                device_id, channel = (int(x) for x in w.key.split(":")[1:3])
            except ValueError:
                continue
            _, ch = self._channel(device_id, channel, cid)
            if ch is None:
                w.end("channel removed")
            elif ch.get("enabled"):
                w.end("camera switched on")

    def stop_all(self, reason: str = "bridge stopping") -> None:
        with self._lock:
            ws = list(self.sessions.values())
        for w in ws:
            w.end(reason)

    def running(self) -> list[str]:
        with self._lock:
            return sorted(c for c, w in self.sessions.items() if not w._ended.is_set())
