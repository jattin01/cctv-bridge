"""One camera: a reader keeps only the newest picture; a sender posts it to the portal `fps` times a second.
Reconnects by itself with a growing wait (retry policy from the portal); never logs passwords."""
from __future__ import annotations

import logging
import threading
import time

from .connectors import SourceError, backoff_waits, sleep_until
from .profiles import mask

log = logging.getLogger("cctv-bridge")


class CameraWorker:
    def __init__(self, key: str, name: str, kind: str, source: str, registry, portal, settings: dict) -> None:
        self.key, self.name, self.kind, self.source = key, name, kind, source
        self.registry, self.portal = registry, portal
        self.camera_id: str | None = None
        self.apply(settings)
        self._frame = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.ok, self.error, self.sent, self.real_fps = False, "starting", 0, 0.0
        self.reconnects, self.last_frame_at = 0, 0.0
        self._t, self._n = time.time(), 0

    def apply(self, settings: dict) -> None:
        self.fps = max(0.2, min(float(settings.get("fps", 3)), 15.0))
        self.height = int(settings.get("height", 720))
        self.quality = max(40, min(int(settings.get("quality", 75)), 95))
        retry, to = settings.get("retry") or {}, settings.get("timeouts") or {}
        self.retry = (float(retry.get("initial_sec", 3)), float(retry.get("max_sec", 60)))
        self.opts = {"transport": settings.get("transport", "tcp"), "connect_sec": to.get("connect_sec", 8),
                     "read_sec": to.get("read_sec", 8), "fps": self.fps}

    def status(self) -> dict:
        return {"key": self.key, "name": self.name, "kind": self.kind, "ok": self.ok, "fps": round(self.real_fps, 1),
                "sent": self.sent, "error": self.error, "reconnects": self.reconnects}

    def _reader(self) -> None:
        waits = backoff_waits(*self.retry)
        while not self._stop.is_set():
            started = time.time()
            try:
                conn = self.registry.for_source(self.source)
                for frame in conn.frames(self.source, self.opts, self._stop):
                    with self._lock:
                        self._frame = frame
                    self.last_frame_at = time.time()
                if self._stop.is_set():
                    return
                raise SourceError("the stream ended")
            except SourceError as e:
                msg = str(e)
            except Exception as e:  # noqa: BLE001 - keep the camera alive whatever the library throws
                msg = f"{type(e).__name__}: {mask(str(e))[:150]}"
            self.ok, self.error = False, msg
            if time.time() - started > 60:                    # it worked for a while: retry quickly again
                waits = backoff_waits(*self.retry)
            wait = next(waits)
            self.reconnects += 1
            log.warning("%s: %s - trying again in %.0f s (%s)", self.name, msg, wait, mask(self.source))
            if sleep_until(self._stop, wait):
                return

    def _sender(self) -> None:
        import cv2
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
                if frame.shape[0] > self.height:
                    w = int(frame.shape[1] * self.height / frame.shape[0]) // 2 * 2
                    frame = cv2.resize(frame, (w, self.height), interpolation=cv2.INTER_AREA)
                good, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, self.quality])
                if good:
                    try:
                        r = self.portal.push(self.camera_id, buf.tobytes())
                        if r.status_code == 200:
                            self.sent += 1
                            self._n += 1
                            self.ok, self.error = True, ""
                            if time.time() - self._t >= 5:
                                self.real_fps, self._t, self._n = self._n / (time.time() - self._t), time.time(), 0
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

    def start(self) -> None:
        threading.Thread(target=self._reader, daemon=True, name=f"cam-read-{self.key[:20]}").start()
        threading.Thread(target=self._sender, daemon=True, name=f"cam-send-{self.key[:20]}").start()

    def stop(self) -> None:
        self._stop.set()
