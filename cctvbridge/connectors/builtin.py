"""Built-in connectors (OpenCV + FFmpeg inside opencv-python-headless; nothing else to install).

Where OpenCV has no FFmpeg (the Android app), RTSP / HTTP video comes from an FFmpeg program instead
($CCTV_FFMPEG): it writes JPEG pictures to a pipe at the wanted rate."""
from __future__ import annotations

import os
import time

from . import SourceError

MAX_SILENT_SEC = 15          # no picture for this long = stream stalled -> reconnect


def _cv2():
    import cv2
    return cv2


_CV_FFMPEG: bool | None = None


def _cv_has_ffmpeg() -> bool:
    global _CV_FFMPEG
    if _CV_FFMPEG is None:
        try:
            import re
            m = re.search(r"FFMPEG:\s*(\w+)", _cv2().getBuildInformation())
            _CV_FFMPEG = bool(m and m.group(1).upper() == "YES")
        except Exception:  # noqa: BLE001
            _CV_FFMPEG = False
    return _CV_FFMPEG


def _ffmpeg_program() -> str:
    p = os.environ.get("CCTV_FFMPEG", "")
    return p if p and os.access(p, os.X_OK) else ""


def _use_pipe() -> bool:
    return not _cv_has_ffmpeg() and bool(_ffmpeg_program())


# picture shape -> width expression for FFmpeg's scale filter (h = output height). "auto": as the stream says
# (sample aspect ratio), and 960x1080 / 640x720 ("1080p lite" / "720p lite" of DVRs, ~0.89) shown as the 16:9 it is
ASPECT_EXPR = {"auto": "if(between(dar\\,0.85\\,0.92)\\,16/9\\,dar)", "16:9": "16/9", "4:3": "4/3"}


def scale_filter(height: int, aspect: str = "auto") -> str:
    """FFmpeg filter: at most `height` pixels high (never enlarged), square pixels in the wanted shape."""
    h = f"min({int(height)}\\,ih)"
    e = ASPECT_EXPR.get(aspect or "auto")
    return f"scale=w=trunc({h}*{e}/2)*2:h={h}" if e else f"scale=w=-2:h={h}"


def qscale(quality: int) -> int:
    """JPEG quality 40-95 -> FFmpeg -q:v (2 = best): 75 -> 5, 80 -> 4, 85 -> 3, 90+ -> 2."""
    return max(2, min(15, round((100 - int(quality)) / 5)))


def _pipe_frames(source: str, opts: dict, stop, rtsp: bool, open_error: str):
    """FFmpeg program -> JPEG pictures on stdout -> decoded frames (stalls and stop end the program).
    opts["jpeg"]: give the JPEG bytes as FFmpeg made them (scaled to opts height / aspect, opts quality) -
    nothing decoded or encoded again in Python (the phone's CPU is the limit)."""
    import subprocess
    import threading
    import numpy as np
    cv2 = _cv2()
    fps = max(0.2, float(opts.get("fps", 3)))
    as_jpeg = bool(opts.get("jpeg"))
    vf = f"fps={fps:g}"
    if opts.get("height"):
        vf += "," + scale_filter(int(opts["height"]), str(opts.get("aspect") or "auto"))
    from .. import netbind
    # Android with mobile data as the default network: FFmpeg reaches the camera through the bridge's Wi-Fi relay
    source, relay = netbind.relay_for(source)
    transport = "tcp" if relay else str(opts.get("transport", "tcp"))
    cmd = [_ffmpeg_program(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if rtsp:                    # live camera, low delay: no read-ahead buffer, so the picture stays close to "now"
        cmd += ["-fflags", "nobuffer", "-flags", "low_delay", "-rtsp_transport", transport]
    cmd += ["-timeout", str(int(opts.get("read_sec", 8)) * 1_000_000), "-i", source,
            "-an", "-vf", vf, "-q:v", str(qscale(opts.get("quality", 80))), "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=0)
    except OSError:
        if relay:
            relay.close()
        raise
    state = {"last": time.time(), "got": False}
    first_wait = int(opts.get("connect_sec", 8)) + int(opts.get("read_sec", 8))

    def watchdog():
        while p.poll() is None:
            limit = MAX_SILENT_SEC if state["got"] else first_wait
            if stop.is_set() or time.time() - state["last"] > limit:
                p.kill()
                return
            time.sleep(0.5)
    threading.Thread(target=watchdog, daemon=True, name="ffmpeg-watch").start()
    buf = b""
    try:
        while not stop.is_set():
            chunk = p.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                a = buf.find(b"\xff\xd8")
                b = buf.find(b"\xff\xd9", a + 2) if a >= 0 else -1
                if a < 0 or b < 0:
                    if a > 0:
                        buf = buf[a:]
                    if len(buf) > 8_000_000:
                        buf = b""
                    break
                jpg, buf = buf[a:b + 2], buf[b + 2:]
                img = jpg if as_jpeg else cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    state["last"], state["got"] = time.time(), True
                    yield img
                    if stop.is_set():
                        return
        if stop.is_set():
            return
        err = (p.stderr.read() or b"").decode("utf-8", "replace").strip().splitlines()
        tail = err[-1][:160] if err else ""
        if not state["got"]:
            raise SourceError(open_error + (f" - {tail}" if tail else ""))
        raise SourceError("the camera stopped sending pictures" + (f" - {tail}" if tail else ""))
    finally:
        if p.poll() is None:
            p.kill()
        p.wait()
        if relay:
            relay.close()


class Rtsp:
    name = "rtsp"

    def handles(self, source: str) -> bool:
        return source.lower().startswith(("rtsp://", "rtsps://"))

    def frames(self, source: str, opts: dict, stop):
        if _use_pipe():
            yield from _pipe_frames(source, opts, stop, True, "the camera did not answer (address, port, login or RTSP turned off)")
            return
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
        if _use_pipe():
            yield from _pipe_frames(source, opts, stop, False, "the stream could not be opened")
            return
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
