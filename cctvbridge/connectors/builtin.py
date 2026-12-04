"""Built-in connectors (OpenCV + FFmpeg inside opencv-python-headless; nothing else to install)."""
from __future__ import annotations

import os
import time

from . import SourceError

MAX_SILENT_SEC = 15          # no picture for this long = stream stalled -> reconnect


def _cv2():
    import cv2
    return cv2


class Rtsp:
    name = "rtsp"

    def handles(self, source: str) -> bool:
        return source.lower().startswith(("rtsp://", "rtsps://"))

    def frames(self, source: str, opts: dict, stop):
        cv2 = _cv2()
        transport = opts.get("transport", "tcp")
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{transport}"       # timeouts: CAP_PROP_* below
        cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(opts.get("connect_sec", 8)) * 1000,
                                                       cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(opts.get("read_sec", 8)) * 1000])
        yield from _read(cap, stop, "the camera did not answer (address, port, login or RTSP turned off)")


class HttpStream:
    name = "http-stream"

    def handles(self, source: str) -> bool:
        s = source.lower()
        return s.startswith(("http://", "https://")) and not s.split("?")[0].endswith((".jpg", ".jpeg", ".cgi"))

    def frames(self, source: str, opts: dict, stop):
        cv2 = _cv2()
        cap = cv2.VideoCapture(source, cv2.CAP_FFMPEG, [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, int(opts.get("connect_sec", 8)) * 1000,
                                                       cv2.CAP_PROP_READ_TIMEOUT_MSEC, int(opts.get("read_sec", 8)) * 1000])
        yield from _read(cap, stop, "the stream could not be opened")


class Snapshot:
    """Cameras / phones that give one JPEG per request (IP Webcam /shot.jpg, snapshot.cgi ...)."""
    name = "snapshot"

    def handles(self, source: str) -> bool:
        s = source.lower()
        return s.startswith(("http://", "https://")) and s.split("?")[0].endswith((".jpg", ".jpeg", ".cgi"))

    def frames(self, source: str, opts: dict, stop):
        import numpy as np
        import requests
        from requests.auth import HTTPDigestAuth
        from urllib.parse import unquote, urlsplit, urlunsplit
        cv2 = _cv2()
        u = urlsplit(source)
        auth = None
        if u.username:
            auth = (unquote(u.username), unquote(u.password or ""))
            source = urlunsplit((u.scheme, u.hostname + (f":{u.port}" if u.port else ""), u.path, u.query, u.fragment))
        s = requests.Session()
        fps = max(0.2, float(opts.get("fps", 3)))
        fails = 0
        while not stop.is_set():
            t0 = time.time()
            try:
                r = s.get(source, timeout=float(opts.get("read_sec", 8)), auth=auth)
                if r.status_code == 401 and auth and not isinstance(auth, HTTPDigestAuth):
                    auth = HTTPDigestAuth(*auth)
                    continue
                if r.status_code == 401:
                    raise SourceError("wrong username or password (401)")
                img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR) if r.ok else None
                if img is None:
                    raise SourceError(f"no picture (HTTP {r.status_code})")
                fails = 0
                yield img
            except requests.RequestException as e:
                fails += 1
                if fails >= 3:
                    raise SourceError(f"camera not reachable ({type(e).__name__})") from e
            stop.wait(max(0.0, 1.0 / fps - (time.time() - t0)))


class Webcam:
    name = "webcam"

    def handles(self, source: str) -> bool:
        return source.startswith("webcam:")

    def frames(self, source: str, opts: dict, stop):
        cv2 = _cv2()
        i = int(source.split(":", 1)[1] or 0)
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW) if os.name == "nt" else cv2.VideoCapture(i)
        yield from _read(cap, stop, "cannot open the camera (in use by another app, or unplugged)")


def _read(cap, stop, open_error: str):
    try:
        if not cap.isOpened():
            raise SourceError(open_error)
        last = time.time()
        while not stop.is_set():
            ok, frame = cap.read()
            if ok and frame is not None:
                last = time.time()
                yield frame
            elif time.time() - last > MAX_SILENT_SEC:
                raise SourceError("the camera stopped sending pictures")
            else:
                time.sleep(0.05)
    finally:
        cap.release()


def grab_one(registry, source: str, opts: dict, timeout: float = 12.0):
    """One picture (for tests / previews) or SourceError."""
    import threading
    stop = threading.Event()
    end = time.time() + timeout
    conn = registry.for_source(source)
    gen = conn.frames(source, {**opts, "fps": 5}, stop)
    try:
        for i, frame in enumerate(gen):
            if i >= 2 or time.time() > end:            # skip the first frames (often grey / half-decoded)
                return frame
        raise SourceError("no picture")
    finally:
        stop.set()
        gen.close()
