"""Hi-res stills from a camera's MAIN stream, only when the portal asks (bridge 2.5.0+).

The portal's AI sees the cameras' small sub-stream (often 352x288). To recognise small things (a phone, a helmet,
a bag) it can ask, over the normal command channel, for sharp cut-outs of the boxes it is tracking:

    command "still" {request_id, camera_id, boxes: [{track_ref, x1, y1, x2, y2}] (0..1 of the picture),
                     pad: 0.15, deadline_ms: 1500, mode: "crop" | "full", expires_at_ms}

* Crop mode (default): one JPEG per box, cut from the main-stream picture at its own resolution with `pad` around
  the box, long side at most 640 px, quality 85.  Full mode (or no boxes): one JPEG of the whole picture, long side at
  most 1920 px, quality 85.
* The picture used is the main-stream picture closest to the moment the request arrived. The main stream is read only
  while requests come in ("warm"; WARM_SEC after the last one, at WARM_FPS), never otherwise. The first request on a
  cold stream waits for the camera to answer, which usually takes longer than 500 ms: if that misses the deadline the
  answer is "timeout" and the stream stays warm for the next request.
* Limits, also checked here (the portal checks them too): at most one request per camera every MIN_GAP_SEC, at most
  PER_MIN per camera per minute, at most one per track_ref, nothing while the site is at its upload limit (kbit/s from
  the portal's heartbeat answer), at most MAX_BUSY requests at the same time. Nothing is queued: a request past its
  deadline is dropped. Skipped requests answer {status: "skipped", reason: busy | cap | no_main_stream | timeout |
  no_camera}.
* Upload: multipart POST /api/bridge/stills/<request_id> with the bridge token (field "meta" = JSON, files
  "still0".. in the same order as meta["stills"]). Only to our own portal, over the same HTTPS session.
* Privacy: the pictures are held in memory only (a few main-stream pictures while warm, then dropped); nothing is
  written to the phone's / computer's disk; no video ever leaves the site; the camera address and password are never
  part of the metadata.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import OrderedDict, deque
from datetime import datetime, timezone

from . import __version__
from .profiles import mask

log = logging.getLogger("cctv-bridge")

MIN_GAP_SEC = 5.0          # one request per camera every 5 s
PER_MIN = 12               # and at most 12 per camera per minute
WARM_SEC = 30.0            # main stream kept open this long after the last request
WARM_FPS = 4.0             # main-stream pictures a second while warm (only the newest RING are kept, in memory)
RING = 4
CAPTURE_WINDOW_MS = 500    # a picture this close to the request counts as "at the request"
MAX_BUSY = 2               # requests being captured / uploaded at the same time (all cameras)
CROP_LONG, FULL_LONG, QUALITY = 640, 1920, 85
MAX_BOXES = 8
TRACK_MEMORY = 2000        # track_refs remembered per camera (one still per track)
SITE_KBPS_MARGIN = 0.9     # skip while the site already uses 90 % of its upload limit
_RID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's header (SOF marker), without decoding it."""
    if not isinstance(data, (bytes, bytearray)) or data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7 or m == 0xFF:
            i += 1 if m == 0xFF else 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return (w, h) if w and h else None
        if m == 0xDA:
            return None
        i += 2 + seg
    return None


def _size_of(frame) -> tuple[int, int] | None:
    if frame is None:
        return None
    if isinstance(frame, (bytes, bytearray)):
        return jpeg_size(frame)
    try:
        h, w = frame.shape[:2]
        return int(w), int(h)
    except AttributeError:
        return None


def _decode(frame):
    if isinstance(frame, (bytes, bytearray)):
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(frame, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            raise ValueError("main-stream picture could not be decoded")
        return img
    return frame


def _encode(img, long_side: int, quality: int = QUALITY) -> bytes:
    import cv2
    h, w = img.shape[:2]
    s = min(1.0, long_side / max(w, h))
    if s < 1.0:
        img = cv2.resize(img, (max(2, round(w * s)), max(2, round(h * s))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise ValueError("JPEG encode failed")
    return buf.tobytes()


def greyscale(img) -> bool | None:
    """True when the picture has (almost) no colour - cameras in infrared night mode. Measured, not reported by
    the camera."""
    try:
        import cv2
        small = cv2.resize(img, (64, 36), interpolation=cv2.INTER_AREA)
        ycc = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb).astype("int16")
        chroma = float(abs(ycc[:, :, 1] - 128).mean() + abs(ycc[:, :, 2] - 128).mean())
        return chroma < 3.0
    except Exception:  # noqa: BLE001
        return None


def crop_rect(box: dict, pad: float, w: int, h: int) -> tuple[int, int, int, int] | None:
    """Box (0..1) + pad (share of the box's size on every side) -> pixel rectangle inside the picture."""
    try:
        x1, y1, x2, y2 = (float(box[k]) for k in ("x1", "y1", "x2", "y2"))
    except (KeyError, TypeError, ValueError):
        return None
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        return None
    bw, bh = x2 - x1, y2 - y1
    x1, x2 = max(0.0, x1 - pad * bw), min(1.0, x2 + pad * bw)
    y1, y2 = max(0.0, y1 - pad * bh), min(1.0, y2 + pad * bh)
    r = (int(x1 * w), int(y1 * h), int(round(x2 * w)), int(round(y2 * h)))
    return r if r[2] - r[0] >= 4 and r[3] - r[1] >= 4 else None


class MainReader:
    """Reads one camera's main stream while stills are being asked for; keeps the newest RING pictures in memory."""

    def __init__(self, worker, source: str) -> None:
        self.w, self.source = worker, source
        self.ring: deque = deque(maxlen=RING)          # (monotonic time, picture)
        self.cond = threading.Condition()
        self.until = 0.0
        self.error = ""
        self.alive = False
        self._stop = threading.Event()

    def warm(self) -> None:
        self.until = time.monotonic() + WARM_SEC
        if not self.alive:
            self.alive = True
            self._stop.clear()
            threading.Thread(target=self._run, daemon=True, name=f"still-read-{self.w.key[:20]}").start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        stop = threading.Event()

        def watch():
            while not self._stop.is_set() and time.monotonic() < self.until and not self.w._stop.is_set():
                time.sleep(0.5)
            stop.set()
        threading.Thread(target=watch, daemon=True, name=f"still-watch-{self.w.key[:20]}").start()
        o = self.w.opts
        # native size (never enlarged), FFmpeg's own JPEG at high quality: cut + encoded once more on request only
        opts = {**o, "fps": WARM_FPS, "height": 4320, "aspect": "keep", "quality": 92, "jpeg": True}
        from .camera import guarded_connect
        from .hikcapture import classify_rtsp_failure
        guard, who = getattr(self.w, "guard", None), f"still:{self.w.key}"
        try:
            while not stop.is_set():
                if not guarded_connect(guard, who, stop):     # recorder login stopped / being checked: not now
                    if guard is not None and guard.locked:
                        self.error = "recorder login stopped (wrong username or password)"
                    continue
                got = False
                try:
                    conn = self.w.registry.for_source(self.source)
                    for frame in conn.frames(self.source, opts, stop):
                        if not got and guard is not None:
                            guard.success(who)
                        got = True
                        with self.cond:
                            self.ring.append((time.monotonic(), frame))
                            self.error = ""
                            self.cond.notify_all()
                        if stop.is_set():
                            break
                    if guard is not None and not got:
                        guard.release(who)
                except Exception as e:  # noqa: BLE001 - the normal pictures go on whatever happens here
                    self.error = mask(str(e))[:150]
                    log.info("%s: main stream for stills not available (%s)", self.w.name, self.error)
                    classify_rtsp_failure(guard, who, str(e), self.source, got)
                stop.wait(2)
        finally:
            with self.cond:
                self.ring.clear()                          # nothing kept after the warm time
                self.cond.notify_all()
            self.alive = False

    def closest(self, target: float, deadline: float):
        """The picture closest to `target` (monotonic): waits for one taken at/after it until the deadline (or
        CAPTURE_WINDOW_MS after target, whichever comes first, if an older one inside the window exists)."""
        with self.cond:
            while True:
                now = time.monotonic()
                after = [x for x in self.ring if x[0] >= target]
                before = [x for x in self.ring if x[0] < target and target - x[0] <= CAPTURE_WINDOW_MS / 1000]
                if after or (before and now >= min(deadline, target + CAPTURE_WINDOW_MS / 1000)):
                    cands = after[:1] + before[-1:]
                    return min(cands, key=lambda x: abs(x[0] - target))
                if now >= deadline or not self.alive:
                    if before:
                        return before[-1]
                    return None
                self.cond.wait(timeout=min(0.1, max(0.01, deadline - now)))


class Stills:
    """The "still" command of one bridge (see the module text)."""

    def __init__(self, agent) -> None:
        self.agent = agent
        self.readers: dict[str, MainReader] = {}
        self.recent: dict[str, deque] = {}                 # camera -> request times (monotonic)
        self.tracks: dict[str, OrderedDict] = {}
        self.busy: set[str] = set()
        self._lock = threading.Lock()
        self.stats = {"sent": 0, "skipped": 0, "bytes": 0}

    # ---------------------------------------------------------------- checks
    def _worker(self, camera_id: str):
        with self.agent._lock:
            for w in self.agent.workers.values():
                if w.camera_id and w.camera_id == camera_id:
                    return w
        return None

    def _site_full(self) -> bool:
        lim = getattr(self.agent, "site_limits", None) or {}
        try:
            return float(lim.get("kbps") or 0) >= SITE_KBPS_MARGIN * float(lim.get("max_kbps") or 0) > 0
        except (TypeError, ValueError):
            return False

    def _admit(self, cam: str, refs: list[str], now: float) -> str:
        """'' = go ahead (and counted), else the skip reason."""
        with self._lock:
            if cam in self.busy or len(self.busy) >= MAX_BUSY:
                return "busy"
            q = self.recent.setdefault(cam, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if (q and now - q[-1] < MIN_GAP_SEC) or len(q) >= PER_MIN:
                return "cap"
            seen = self.tracks.setdefault(cam, OrderedDict())
            if refs and all(r in seen for r in refs):
                return "cap"
            if self._site_full():
                return "cap"
            q.append(now)
            for r in refs:
                seen[r] = now
                if len(seen) > TRACK_MEMORY:
                    seen.popitem(last=False)
            self.busy.add(cam)
            return ""

    # ---------------------------------------------------------------- the command
    def handle(self, args: dict) -> tuple[bool, dict]:
        received = time.monotonic()
        rid = str(args.get("request_id") or "")
        cam = str(args.get("camera_id") or "")
        if not _RID.match(rid) or not cam:
            return False, {"status": "skipped", "reason": "bad_request", "message": "request_id / camera_id missing"}
        try:
            deadline_ms = max(200, min(int(args.get("deadline_ms") or 1500), 10_000))
        except (TypeError, ValueError):
            deadline_ms = 1500
        deadline = received + deadline_ms / 1000
        off = getattr(self.agent, "clock_offset_ms", None)        # portal clock - this clock (ms), if known
        exp = args.get("expires_at_ms")
        if isinstance(exp, (int, float)) and off is not None and time.time() * 1000 + off > exp:
            return self._skip(rid, "timeout", "arrived after its deadline")
        try:
            pad = max(0.0, min(float(args.get("pad", 0.15)), 1.0))
        except (TypeError, ValueError):
            pad = 0.15
        boxes = [b for b in (args.get("boxes") or [])[:MAX_BOXES] if isinstance(b, dict)]
        mode = "full" if args.get("mode") == "full" or not boxes else "crop"
        w = self._worker(cam)
        if w is None:
            return self._skip(rid, "no_camera", "this bridge does not send that camera")
        source = getattr(w, "main_source", None)
        if not source:
            return self._skip(rid, "no_main_stream", "no main-stream address for this camera")
        seen = self.tracks.get(cam) or {}
        if mode == "crop":
            boxes = [b for b in boxes if not str(b.get("track_ref") or "") or str(b.get("track_ref")) not in seen]
        if mode == "crop" and not boxes:
            return self._skip(rid, "cap", "every box's track already has a still")
        refs = [str(b.get("track_ref")) for b in boxes if b.get("track_ref")]
        why = self._admit(cam, refs, received)
        if why:
            return self._skip(rid, why)
        try:
            return self._capture(rid, cam, w, source, boxes, pad, mode, received, deadline, off)
        finally:
            with self._lock:
                self.busy.discard(cam)

    def _skip(self, rid: str, reason: str, message: str = "") -> tuple[bool, dict]:
        self.stats["skipped"] += 1
        return True, {"status": "skipped", "reason": reason, "request_id": rid, "message": message or reason}

    def _capture(self, rid, cam, w, source, boxes, pad, mode, received, deadline, off) -> tuple[bool, dict]:
        with self._lock:
            r = self.readers.get(cam)
            if r is None or r.source != source:
                if r is not None:
                    r.stop()
                r = self.readers[cam] = MainReader(w, source)
        r.warm()
        got = r.closest(received, deadline)
        if got is None:
            return self._skip(rid, "no_main_stream" if r.error and not r.alive else "timeout",
                              r.error or "no main-stream picture before the deadline")
        at, frame = got
        delay_ms = round((at - received) * 1000)
        img = _decode(frame)
        H, W = img.shape[:2]
        sub = _size_of(getattr(w, "peek", None))
        taken = datetime.now(timezone.utc).timestamp() - (time.monotonic() - at)
        base = {"request_id": rid, "camera_id": cam, "channel": _channel(w.key), "stream": "main",
                "capture_ts": datetime.fromtimestamp(taken, timezone.utc).isoformat(timespec="milliseconds"),
                "capture_delay_ms": delay_ms, "clock_offset_ms": off,
                "main_w": W, "main_h": H, "sub_w": sub[0] if sub else None, "sub_h": sub[1] if sub else None,
                "aspect_differs": (abs(W / H - sub[0] / sub[1]) > 0.02) if sub else None,
                "ir": None, "greyscale": greyscale(img), "bridge_version": __version__}
        items: list[tuple[dict, bytes]] = []
        if mode == "crop":
            for b in boxes:
                rect = crop_rect(b, pad, W, H)
                if rect is None:
                    continue
                x1, y1, x2, y2 = rect
                data = _encode(img[y1:y2, x1:x2], CROP_LONG)
                items.append(({"track_ref": str(b.get("track_ref") or "")[:64] or None, "crop": [x1, y1, x2, y2],
                               "box": [round(float(b[k]), 4) for k in ("x1", "y1", "x2", "y2")]}, data))
            if not items:
                return self._skip(rid, "cap", "no usable box")
        else:
            items.append(({"track_ref": None, "crop": [0, 0, W, H], "box": None}, _encode(img, FULL_LONG)))
        if time.monotonic() > deadline:
            return self._skip(rid, "timeout", "capture took past the deadline")
        stills = []
        for meta, data in items:
            sz = jpeg_size(data) or (0, 0)
            stills.append({**meta, "w": sz[0], "h": sz[1], "bytes": len(data),
                           "sha256": hashlib.sha256(data).hexdigest()})
        doc = {**base, "mode": mode, "pad": pad, "stills": stills}
        try:
            ans = self.agent.portal.stills(rid, doc, [d for _, d in items])
        except Exception as e:  # noqa: BLE001
            msg = str(getattr(e, "detail", e))[:200]
            status = getattr(e, "status", 0)
            return self._skip(rid, "cap" if status == 429 else "timeout" if status in (0, 408, 410) else "error", msg)
        total = sum(len(d) for _, d in items)
        self.stats["sent"] += 1
        self.stats["bytes"] += total
        return True, {"status": "ok", "request_id": rid, "stills": len(items), "bytes": total,
                      "capture_delay_ms": delay_ms, "saved": (ans or {}).get("saved")}

    def stop(self) -> None:
        for r in list(self.readers.values()):
            r.stop()


def _channel(key: str) -> int | None:
    m = re.match(r"^dev:\d+:(\d+)$", key or "")
    return int(m.group(1)) if m else None


def meta_json(doc: dict) -> str:
    return json.dumps(doc, separators=(",", ":"))
