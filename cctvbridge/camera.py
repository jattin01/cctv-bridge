"""One camera: a reader keeps only the newest picture; a sender posts it to the portal `fps` times a second.

While someone watches the camera big in the portal, the portal's answer to a picture says "view": a second
reader / sender pair then sends the camera's main stream sharper and faster, for the view only (recording and AI
keep the normal pictures). It stops by itself a few seconds after the portal stops asking, so a phone on a home
line only spends upload on the one camera somebody is looking at.

Portal not reachable (internet down, portal restarting) or not answering within api.PUSH_TIMEOUT: the camera is "offline"
and its pictures go to the offline buffer (buffer.py, 1 a second by default) instead of being lost; one live picture
is tried every PROBE_SEC. A picture is either sent live or kept, never both (the sender keeps them while offline;
the reader only while a live picture is stuck on its way, and then takes that picture out of the live slot). The first one the portal takes ends it; the BacklogUploader sends the kept pictures later.

Reconnects by itself with a growing wait (retry policy from the portal); never logs passwords."""
from __future__ import annotations

import logging
import threading
import time

from .connectors import SourceError, backoff_waits, sleep_until
from .hikcapture import AuthLocked, classify_rtsp_failure
from .profiles import mask

log = logging.getLogger("cctv-bridge")
ASPECTS = {"16:9": 16 / 9, "4:3": 4 / 3}
PROBE_SEC = 5.0          # while the portal is away: try one live picture this often
SLOW_PUSH_SEC = 2.0      # a picture on its way longer than this: the reader starts keeping pictures (buffer)
RETRY_STATUS = (500, 502, 503, 504)      # portal restarting / proxy without the app: like "not reachable"


def fit_size(w: int, h: int, height: int, aspect: str = "auto") -> tuple[int, int]:
    """(width, height) a w x h picture gets from fit() - without decoding it (snapshot JPEGs that already have the
    right size are sent as they are)."""
    th = min(int(height), h) // 2 * 2 or h
    if aspect in ASPECTS:
        a = ASPECTS[aspect]
    elif aspect != "keep" and 0.85 <= w / h <= 0.92:      # 960x1080 / 640x720 "lite" DVR streams are 16:9
        a = 16 / 9
    else:
        a = w / h
    tw = max(2, int(th * a) // 2 * 2)
    if (tw, th) == (w, h) or (aspect not in ASPECTS and th == h and abs(tw - w) <= 2):
        return w, h
    return tw, th


def fit(frame, height: int, aspect: str = "auto"):
    """A decoded picture at most `height` high with square pixels in the wanted shape (see connectors.builtin
    scale_filter, which does the same inside FFmpeg)."""
    import cv2
    h, w = frame.shape[:2]
    tw, th = fit_size(w, h, height, aspect)
    if (tw, th) == (w, h):
        return frame
    return cv2.resize(frame, (tw, th), interpolation=cv2.INTER_AREA if th < h else cv2.INTER_LINEAR)


def _encode(frame, height: int, quality: int, aspect: str) -> bytes | None:
    """JPEG bytes to send: FFmpeg's own JPEG as it is (already scaled), a decoded picture fitted + encoded."""
    if isinstance(frame, (bytes, bytearray)):
        return bytes(frame)
    import cv2
    good, buf = cv2.imencode(".jpg", fit(frame, height, aspect), [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes() if good else None


def _retry_after(r, default: float) -> float:
    try:
        return max(0.2, min(float(r.headers.get("Retry-After") or default), 30.0))
    except (TypeError, ValueError):
        return default


class CameraWorker:
    def __init__(self, key: str, name: str, kind: str, source: str, registry, portal, settings: dict,
                 view_source: str | None = None, buffer=None) -> None:
        self.key, self.name, self.kind, self.source = key, name, kind, source
        self.view_source = view_source                 # main stream for the big view (None: same as source)
        self.main_source: str | None = None            # main stream for hi-res stills (None: not known)
        self.peek = None                               # newest picture read (its size, for stills)
        self.registry, self.portal = registry, portal
        self.buffer = buffer                           # OfflineBuffer (None: pictures are lost while offline)
        self.camera_id: str | None = None
        self.offline_since = 0.0                       # portal not reachable since (0 = sending live)
        self._probe_at = 0.0
        self._push_started = 0.0                       # a live picture is on its way since (0 = none)
        self.push_ms: float | None = None              # time the portal takes per picture (moving average)
        self.kept = 0                                  # pictures put in the offline buffer
        self.opts: dict = {}
        self._gen = threading.Event()                  # set: the running reader starts again with new settings
        self.apply(settings)
        self._frame = None
        self._frame_at = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.ok, self.error, self.sent, self.real_fps = False, "starting", 0, 0.0
        self.reconnects, self.last_frame_at = 0, 0.0
        self._t, self._n = time.time(), 0
        self.view: ViewSender | None = None
        self.guard = None                              # the device's LoginGuard (hikcapture; None = local camera)
        self.capture_info: dict = {}                   # filled by the connector: {"capture": "snapshot" | ...}

    def apply(self, settings: dict) -> None:
        self.fps = max(0.2, min(float(settings.get("fps", 3)), 15.0))
        self.height = int(settings.get("height", 720))
        self.quality = max(40, min(int(settings.get("quality", 75)), 95))
        self.aspect = str(settings.get("aspect") or "auto")
        retry, to = settings.get("retry") or {}, settings.get("timeouts") or {}
        self.retry = (float(retry.get("initial_sec", 3)), float(retry.get("max_sec", 60)))
        opts = {"transport": settings.get("transport", "tcp"), "connect_sec": to.get("connect_sec", 8),
                "read_sec": to.get("read_sec", 8), "fps": self.fps, "jpeg": True, "height": self.height,
                "quality": self.quality, "aspect": self.aspect}
        if self.opts and opts != self.opts:
            self._gen.set()                            # the stream program runs with the old size / rate
        self.opts = opts

    def status(self) -> dict:
        st = {"key": self.key, "name": self.name, "kind": self.kind, "ok": self.ok, "fps": round(self.real_fps, 1),
              "sent": self.sent, "error": self.error, "reconnects": self.reconnects}
        if self.offline_since:
            st["offline_sec"] = round(time.time() - self.offline_since)
        if self.kept:
            st["kept"] = self.kept
        cap = self.capture_info.get("capture") or ("rtsp" if self.source.lower().startswith(("rtsp://", "rtsps://")) else "")
        if cap:
            st["capture"] = cap
            if self.capture_info.get("capture_why"):
                st["capture_why"] = self.capture_info["capture_why"]
        v = self.view
        if v is not None and v.alive:
            st["view_fps"] = round(v.real_fps, 1)
        return st

    def _reader(self) -> None:
        waits = backoff_waits(*self.retry)
        locked_msg = ""
        while not self._stop.is_set():
            started = time.time()
            gen = self._gen = threading.Event()
            if self._stop.is_set():
                return
            g = self.guard
            if g is not None:                          # lockout safety: may this channel log in to the recorder now?
                ok, why, wait = g.admit(self.key, connect=not self.source.startswith("hik://"))
                if not ok:
                    if g.locked:
                        self.ok, self.error, self.real_fps = False, why, 0.0
                        if why != locked_msg:
                            locked_msg = why
                            log.warning("%s: %s", self.name, why)
                    if sleep_until(self._stop, max(0.5, wait)):
                        return
                    continue
            got = False
            try:
                conn = self.registry.for_source(self.source)
                opts = {**self.opts, "report": self.capture_info, "who": self.key}
                for frame in conn.frames(self.source, opts, gen):
                    now = time.time()
                    if not got:
                        got, locked_msg = True, ""
                        if g is not None:
                            g.success(self.key)
                    with self._lock:
                        self._frame, self._frame_at = frame, now
                    self.peek = frame
                    self.last_frame_at = now
                    if not self.offline_since and self._push_started and now - self._push_started > SLOW_PUSH_SEC \
                            and self._keep(frame, now):
                        with self._lock:                   # kept: it must not also go live after the stuck one
                            if self._frame is frame:
                                self._frame = None
                    if gen.is_set():
                        break
                if self._stop.is_set():
                    if g is not None and not got:
                        g.release(self.key)
                    return
                if gen.is_set():                       # new settings: start again at once (not an error)
                    if g is not None and not got:
                        g.release(self.key)
                    continue
                raise SourceError("the stream ended")
            except AuthLocked as e:                    # login refused: every channel of the device stops (no retry)
                self.ok, self.error, self.real_fps = False, str(e), 0.0
                if str(e) != locked_msg:
                    locked_msg = str(e)
                    log.warning("%s: %s", self.name, e)
                if sleep_until(self._stop, max(1.0, min(e.wait, 30.0))):
                    return
                continue
            except SourceError as e:
                msg = str(e)
            except Exception as e:  # noqa: BLE001 - keep the camera alive whatever the library throws
                msg = f"{type(e).__name__}: {mask(str(e))[:150]}"
            if g is not None:
                if self._stop.is_set():                # stopped (removed / new address): no verdict, give the turn back
                    g.release(self.key)
                    return
                classify_rtsp_failure(g, self.key, msg, self.source, got)
                if g.locked:                           # this failure was the refused login: stop now, say why
                    self.ok, self.error, self.real_fps = False, g.reason, 0.0
                    locked_msg = g.reason
                    log.warning("%s: %s", self.name, g.reason)
                    continue
            if self._stop.is_set():
                return
            if gen.is_set():
                continue
            self.ok, self.error = False, msg
            if time.time() - started > 60:                    # it worked for a while: retry quickly again
                waits = backoff_waits(*self.retry)
            wait = next(waits)
            self.reconnects += 1
            log.warning("%s: %s - trying again in %.0f s (%s)", self.name, msg, wait, mask(self.source))
            if sleep_until(self._stop, wait):
                return

    def degraded(self, now: float | None = None) -> bool:
        """The portal cannot take live pictures right now (offline, or the last one is stuck on its way)."""
        now = time.time() if now is None else now
        return bool(self.offline_since or (self._push_started and now - self._push_started > SLOW_PUSH_SEC))

    def _keep(self, frame, at: float) -> bool:
        """Into the offline buffer (at the buffer's own rate). True = kept."""
        b, cid = self.buffer, self.camera_id
        if b is None or not cid or not b.wants(cid, at):
            return False
        try:
            data = _encode(frame, self.height, self.quality, self.aspect)
            if data and b.add(cid, at, data):
                self.kept += 1
                return True
        except Exception as e:  # noqa: BLE001 - keeping pictures must never stop the camera
            log.warning("%s: offline buffer: %s", self.name, e)
        return False

    def _went_offline(self, why: str) -> None:
        now = time.time()
        self.ok, self.error = False, why
        if not self.offline_since:
            self.offline_since = now
            if self.buffer is not None and self.buffer.cfg.get("enabled"):
                log.warning("%s: %s - keeping pictures on this device until it is back", self.name, why)
        self._probe_at = now + PROBE_SEC

    def _back_online(self) -> None:
        if self.offline_since:
            log.warning("%s: portal reachable again after %.0f s", self.name, time.time() - self.offline_since)
        self.offline_since = 0.0

    def _sender(self) -> None:
        import requests
        while not self._stop.is_set():
            t0 = time.time()
            if not self.camera_id:
                self.error = "waiting for the portal to accept this camera"
                self._stop.wait(2)
                continue
            with self._lock:
                frame, at, self._frame = self._frame, self._frame_at, None
            if frame is not None and self.offline_since and t0 < self._probe_at:
                self._keep(frame, at)              # portal away: keep it; one live try again at _probe_at
                frame = None
            if frame is not None:
                data = _encode(frame, self.height, self.quality, self.aspect)
                if data:
                    self._push_started = time.time()
                    try:
                        r = self._push(data)
                        took = time.time() - self._push_started
                        if r.status_code == 200:
                            self._back_online()
                            self.push_ms = round(took * 1000 if self.push_ms is None
                                                 else self.push_ms + 0.2 * (took * 1000 - self.push_ms))
                            self.sent += 1
                            self._n += 1
                            self.ok, self.error = True, ""
                            if time.time() - self._t >= 5:
                                self.real_fps, self._t, self._n = self._n / (time.time() - self._t), time.time(), 0
                            self._answer(r)
                        elif r.status_code == 429:         # portal busy: wait as long as it says (not 3 s)
                            self._back_online()
                            if r.headers.get("X-CCTV-Limit"):  # the site's upload limit: say so (camera error)
                                try:
                                    self.error = f"portal: {r.json().get('detail')}"
                                except ValueError:
                                    self.error = "portal: upload limit of this site reached"
                            self._stop.wait(_retry_after(r, 1.0))
                        elif r.status_code in RETRY_STATUS:
                            self._keep(frame, at)
                            self._went_offline(f"portal not answering (HTTP {r.status_code})")
                        elif self._refused(r):         # on-demand view: the portal does not want it any more
                            continue
                        else:
                            self._back_online()
                            self.ok = False
                            try:
                                self.error = f"portal: {r.json().get('detail')}"
                            except ValueError:
                                self.error = f"portal: HTTP {r.status_code}"
                            self._stop.wait(20 if r.status_code in (401, 404, 409) else 3)
                    except requests.RequestException as e:
                        self._keep(frame, at)
                        self._went_offline(f"portal not reachable ({type(e).__name__})")
                    finally:
                        self._push_started = 0.0
            elif self.ok and time.time() - self.last_frame_at > 20:
                self.ok, self.real_fps = False, 0.0
            self._stop.wait(max(0.0, 1.0 / self.fps - (time.time() - t0)))

    def _push(self, data: bytes):
        """Post one picture (OnDemandWorker sends it as an on-demand view picture)."""
        return self.portal.push(self.camera_id, data)

    def _refused(self, r) -> bool:
        """An answer that ends this worker (OnDemandWorker: 410 = nobody watches any more). True = handled."""
        return False

    def _answer(self, r) -> None:
        """The portal's answer to a picture: {"view": {...}} while someone watches this camera big."""
        try:
            want = (r.json() or {}).get("view")
        except ValueError:
            return
        if isinstance(want, dict):
            self.want_view(want)

    def want_view(self, want: dict) -> None:
        if self._stop.is_set():
            return
        v = self.view
        if v is None or not v.alive:
            v = self.view = ViewSender(self, self.view_source or self.source)
            v.renew(want)
            v.start()
            log.info("%s: someone is watching - sending the sharp view too", self.name)
        else:
            v.renew(want)

    def start(self) -> None:
        threading.Thread(target=self._reader, daemon=True, name=f"cam-read-{self.key[:20]}").start()
        threading.Thread(target=self._sender, daemon=True, name=f"cam-send-{self.key[:20]}").start()

    def stop(self) -> None:
        self._stop.set()
        self._gen.set()
        if self.view is not None:
            self.view.stop()


def guarded_connect(guard, who: str, stop) -> bool:
    """Extra readers of a device channel (sharp view, stills): False = not now (the device's login is stopped or
    another channel checks it first) - the caller waits and asks again."""
    if guard is None:
        return True
    ok, _why, wait = guard.admit(who)
    if not ok:
        stop.wait(max(1.0, min(wait, 10.0)))
    return ok


class ViewSender:
    """Sharp pictures of one camera for the portal's big live view, only while the portal keeps asking."""

    def __init__(self, cam: CameraWorker, source: str) -> None:
        self.cam, self.source = cam, source
        self.until = 0.0
        self.fps, self.height, self.quality = 8.0, 720, 75
        self._frame = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.real_fps, self._t, self._n = 0.0, time.time(), 0
        self.alive = False

    def renew(self, want: dict) -> None:
        def num(k, lo, hi, default):
            try:
                return max(lo, min(float(want.get(k, default)), hi))
            except (TypeError, ValueError):
                return default
        self.until = time.time() + num("sec", 2, 60, 8)
        self.fps = num("fps", 1, 15, 8)
        self.height = int(num("height", 240, 1080, 720))
        self.quality = int(num("quality", 40, 90, 75))

    def wanted(self) -> bool:
        return not self._stop.is_set() and not self.cam._stop.is_set() and time.time() < self.until

    def start(self) -> None:
        self.alive = True
        threading.Thread(target=self._reader, daemon=True, name=f"view-read-{self.cam.key[:20]}").start()
        threading.Thread(target=self._sender, daemon=True, name=f"view-send-{self.cam.key[:20]}").start()

    def stop(self) -> None:
        self._stop.set()

    def _reader(self) -> None:
        stop = threading.Event()

        def watch():                                   # ends the stream program once nobody watches any more
            while self.wanted():
                time.sleep(0.5)
            stop.set()
        threading.Thread(target=watch, daemon=True, name=f"view-watch-{self.cam.key[:20]}").start()
        o = self.cam.opts
        opts = {**o, "fps": self.fps, "height": self.height, "quality": self.quality, "jpeg": True}
        who = f"view:{self.cam.key}"
        try:
            while not stop.is_set():
                if not guarded_connect(self.cam.guard, who, stop):
                    continue
                got = False
                try:
                    conn = self.cam.registry.for_source(self.source)
                    for frame in conn.frames(self.source, opts, stop):
                        if not got and self.cam.guard is not None:
                            self.cam.guard.success(who)
                        got = True
                        with self._lock:
                            self._frame = frame
                    if self.cam.guard is not None and not got:
                        self.cam.guard.release(who)
                except Exception as e:  # noqa: BLE001 - the normal pictures go on whatever happens here
                    log.info("%s: sharp view not available (%s)", self.cam.name, mask(str(e))[:150])
                    classify_rtsp_failure(self.cam.guard, who, str(e), self.source, got)
                stop.wait(3)
        finally:
            self._stop.set()
            self.alive = False

    def _sender(self) -> None:
        import requests
        cam = self.cam
        while not self._stop.is_set():
            t0 = time.time()
            with self._lock:
                frame, self._frame = self._frame, None
            if frame is not None and cam.camera_id:
                data = _encode(frame, self.height, self.quality, cam.aspect)
                if data:
                    try:
                        r = cam.portal.push(cam.camera_id, data, view=True)
                        if r.status_code == 200:
                            self._n += 1
                            if time.time() - self._t >= 3:
                                self.real_fps, self._t, self._n = self._n / (time.time() - self._t), time.time(), 0
                            cam._answer(r)
                        else:
                            self._stop.wait(_retry_after(r, 2.0) if r.status_code == 429 else 3)
                    except requests.RequestException:
                        self._stop.wait(3)
            self._stop.wait(max(0.0, 1.0 / self.fps - (time.time() - t0)))
