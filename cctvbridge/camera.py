"""One camera: a reader keeps only the newest picture; a sender posts it to the portal `fps` times a second.

While someone watches the camera big in the portal, the portal's answer to a picture says "view": a second
reader / sender pair then sends the camera's main stream sharper and faster, for the view only (recording and AI
keep the normal pictures). It stops by itself a few seconds after the portal stops asking, so a phone on a home
line only spends upload on the one camera somebody is looking at.

Reconnects by itself with a growing wait (retry policy from the portal); never logs passwords."""
from __future__ import annotations

import logging
import threading
import time

from .connectors import SourceError, backoff_waits, sleep_until
from .profiles import mask

log = logging.getLogger("cctv-bridge")
ASPECTS = {"16:9": 16 / 9, "4:3": 4 / 3}


def fit(frame, height: int, aspect: str = "auto"):
    """A decoded picture at most `height` high with square pixels in the wanted shape (see connectors.builtin
    scale_filter, which does the same inside FFmpeg)."""
    import cv2
    h, w = frame.shape[:2]
    th = min(int(height), h) // 2 * 2 or h
    if aspect in ASPECTS:
        a = ASPECTS[aspect]
    elif aspect != "keep" and 0.85 <= w / h <= 0.92:      # 960x1080 / 640x720 "lite" DVR streams are 16:9
        a = 16 / 9
    else:
        a = w / h
    tw = max(2, int(th * a) // 2 * 2)
    if (tw, th) == (w, h) or (aspect not in ASPECTS and th == h and abs(tw - w) <= 2):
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
                 view_source: str | None = None) -> None:
        self.key, self.name, self.kind, self.source = key, name, kind, source
        self.view_source = view_source                 # main stream for the big view (None: same as source)
        self.registry, self.portal = registry, portal
        self.camera_id: str | None = None
        self.opts: dict = {}
        self._gen = threading.Event()                  # set: the running reader starts again with new settings
        self.apply(settings)
        self._frame = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.ok, self.error, self.sent, self.real_fps = False, "starting", 0, 0.0
        self.reconnects, self.last_frame_at = 0, 0.0
        self._t, self._n = time.time(), 0
        self.view: ViewSender | None = None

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
        v = self.view
        if v is not None and v.alive:
            st["view_fps"] = round(v.real_fps, 1)
        return st

    def _reader(self) -> None:
        waits = backoff_waits(*self.retry)
        while not self._stop.is_set():
            started = time.time()
            gen = self._gen = threading.Event()
            if self._stop.is_set():
                return
            try:
                conn = self.registry.for_source(self.source)
                for frame in conn.frames(self.source, dict(self.opts), gen):
                    with self._lock:
                        self._frame = frame
                    self.last_frame_at = time.time()
                    if gen.is_set():
                        break
                if self._stop.is_set():
                    return
                if gen.is_set():                       # new settings: start again at once (not an error)
                    continue
                raise SourceError("the stream ended")
            except SourceError as e:
                msg = str(e)
            except Exception as e:  # noqa: BLE001 - keep the camera alive whatever the library throws
                msg = f"{type(e).__name__}: {mask(str(e))[:150]}"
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

    def _sender(self) -> None:
        import requests
        while not self._stop.is_set():
            t0 = time.time()
            if not self.camera_id:
                self.error = "waiting for the portal to accept this camera"
                self._stop.wait(2)
                continue
            with self._lock:
                frame, self._frame = self._frame, None
            if frame is not None:
                data = _encode(frame, self.height, self.quality, self.aspect)
                if data:
                    try:
                        r = self.portal.push(self.camera_id, data)
                        if r.status_code == 200:
                            self.sent += 1
                            self._n += 1
                            self.ok, self.error = True, ""
                            if time.time() - self._t >= 5:
                                self.real_fps, self._t, self._n = self._n / (time.time() - self._t), time.time(), 0
                            self._answer(r)
                        elif r.status_code == 429:         # portal busy: wait as long as it says (not 3 s)
                            self._stop.wait(_retry_after(r, 1.0))
                        else:
                            self.ok = False
                            try:
                                self.error = f"portal: {r.json().get('detail')}"
                            except ValueError:
                                self.error = f"portal: HTTP {r.status_code}"
                            self._stop.wait(20 if r.status_code in (401, 404, 409) else 3)
                    except requests.RequestException as e:
                        self.ok, self.error = False, f"portal not reachable ({type(e).__name__})"
                        self._stop.wait(5)
            elif self.ok and time.time() - self.last_frame_at > 20:
                self.ok, self.real_fps = False, 0.0
            self._stop.wait(max(0.0, 1.0 / self.fps - (time.time() - t0)))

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
        try:
            while not stop.is_set():
                try:
                    conn = self.cam.registry.for_source(self.source)
                    for frame in conn.frames(self.source, opts, stop):
                        with self._lock:
                            self._frame = frame
                except Exception as e:  # noqa: BLE001 - the normal pictures go on whatever happens here
                    log.info("%s: sharp view not available (%s)", self.cam.name, mask(str(e))[:150])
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
