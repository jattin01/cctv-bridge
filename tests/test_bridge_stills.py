"""Bridge 2.5.0 hi-res stills (bridge side): JPEG size from the header, crop maths, and the "still" command against a
fake camera (a 1920x1080 main stream) and a fake portal: crops at main-stream resolution, long side <= 640, full
picture <= 1920, sha256 in the metadata, the limits (5 s per camera, one per track, site upload limit, busy) and the
skip answers (no_camera, no_main_stream, timeout). Nothing is written to disk."""
import hashlib
import threading
import time

import cv2
import numpy as np

try:                                   # public bridge repository (cctvbridge at the top) / portal repository
    from cctvbridge import stills as S
except ImportError:
    from bridge.cctvbridge import stills as S


def main_jpeg(w=1920, h=1080) -> bytes:
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :, 1] = 90
    cv2.rectangle(img, (int(w * .4), int(h * .3)), (int(w * .5), int(h * .7)), (255, 255, 255), -1)
    return cv2.imencode(".jpg", img)[1].tobytes()


class FakeConn:
    def __init__(self, data, fps=10, delay=0.0):
        self.data, self.fps, self.delay, self.opened = data, fps, delay, 0

    def frames(self, source, opts, stop):
        assert source == "rtsp://main" and opts["aspect"] == "keep" and opts["jpeg"]
        self.opened += 1
        time.sleep(self.delay)
        while not stop.is_set():
            yield self.data
            time.sleep(1 / self.fps)


class FakeRegistry:
    def __init__(self, conn):
        self.conn = conn

    def for_source(self, src):
        return self.conn


class Worker:
    def __init__(self, conn, main="rtsp://main", key="dev:3:5"):
        self.key, self.name, self.camera_id = key, "Gate", "D9-5"
        self.main_source, self.registry = main, FakeRegistry(conn)
        self.opts = {"transport": "tcp", "connect_sec": 8, "read_sec": 8, "fps": 3, "jpeg": True, "height": 288}
        self._stop = threading.Event()
        self.peek = main_jpeg(352, 288)


class FakePortal:
    def __init__(self):
        self.calls = []

    def stills(self, rid, meta, jpegs):
        self.calls.append((rid, meta, jpegs))
        return {"ok": True, "saved": len(jpegs)}


class Agent:
    def __init__(self, worker):
        self._lock = threading.Lock()
        self.workers = {worker.key: worker}
        self.portal = FakePortal()
        self.site_limits = {"max_kbps": 30000, "kbps": 100}
        self.clock_offset_ms = 12


def args(rid="req-000001", boxes=None, **kw):
    return {"request_id": rid, "camera_id": "D9-5", "deadline_ms": 4000, "pad": 0.15,
            "boxes": boxes if boxes is not None else [{"track_ref": "t1", "x1": .4, "y1": .3, "x2": .5, "y2": .7}], **kw}


def test_jpeg_size_and_crop_rect():
    assert S.jpeg_size(main_jpeg(1280, 720)) == (1280, 720)
    assert S.jpeg_size(b"not a jpeg") is None
    assert S.crop_rect({"x1": .4, "y1": .3, "x2": .5, "y2": .7}, 0.1, 1000, 1000) == (390, 260, 510, 740)
    assert S.crop_rect({"x1": 0, "y1": 0, "x2": .1, "y2": .1}, 0.5, 100, 100) == (0, 0, 15, 15)
    assert S.crop_rect({"x1": .5, "y1": .3, "x2": .4, "y2": .7}, 0.1, 100, 100) is None     # x2 < x1
    assert S.crop_rect({"x1": -1, "y1": .3, "x2": .4, "y2": .7}, 0.1, 100, 100) is None
    assert S.crop_rect({"x1": .1}, 0.1, 100, 100) is None


def test_crop_from_main_stream_with_metadata():
    conn = FakeConn(main_jpeg())
    ag = Agent(Worker(conn))
    st = S.Stills(ag)
    ok, res = st.handle(args())
    assert ok and res["status"] == "ok" and res["stills"] == 1, res
    rid, meta, jpegs = ag.portal.calls[0]
    assert rid == "req-000001" and meta["camera_id"] == "D9-5" and meta["channel"] == 5 and meta["mode"] == "crop"
    assert (meta["main_w"], meta["main_h"]) == (1920, 1080) and (meta["sub_w"], meta["sub_h"]) == (352, 288)
    assert meta["aspect_differs"] is True and meta["stream"] == "main" and meta["clock_offset_ms"] == 12
    assert meta["capture_ts"].endswith("+00:00") and meta["bridge_version"]
    s0 = meta["stills"][0]
    x1, y1, x2, y2 = s0["crop"]                     # the box +15 % on each side, in main-stream pixels
    assert abs(x1 - 739) <= 2 and abs(x2 - 989) <= 2 and abs(y1 - 259) <= 2 and abs(y2 - 821) <= 2
    w, h = S.jpeg_size(jpegs[0])
    assert max(w, h) <= 640 and (w, h) == (s0["w"], s0["h"])
    assert s0["sha256"] == hashlib.sha256(jpegs[0]).hexdigest() and s0["track_ref"] == "t1"
    assert "rtsp" not in str(meta)                  # the camera address never leaves the bridge
    st.stop()


def test_full_mode_and_limits():
    conn = FakeConn(main_jpeg(2560, 1440))
    ag = Agent(Worker(conn))
    st = S.Stills(ag)
    ok, res = st.handle(args(boxes=[], rid="req-full01"))
    assert res["status"] == "ok"
    meta, jpegs = ag.portal.calls[0][1], ag.portal.calls[0][2]
    assert meta["mode"] == "full" and max(S.jpeg_size(jpegs[0])) == 1920
    # within 5 s of the last request: cap
    ok, res = st.handle(args(rid="req-000002", boxes=[{"track_ref": "t9", "x1": .1, "y1": .1, "x2": .2, "y2": .2}]))
    assert res == {"status": "skipped", "reason": "cap", "request_id": "req-000002", "message": "cap"}
    st.recent["D9-5"].clear()
    ok, res = st.handle(args(rid="req-000003"))       # t1 was not used yet (full mode): ok
    assert res["status"] == "ok"
    st.recent["D9-5"].clear()
    ok, res = st.handle(args(rid="req-000004"))       # t1 again: one still per track
    assert res["status"] == "skipped" and res["reason"] == "cap"
    st.recent["D9-5"].clear()
    ag.site_limits = {"max_kbps": 1000, "kbps": 950}  # the site is at its upload limit
    ok, res = st.handle(args(rid="req-000005", boxes=[{"track_ref": "t7", "x1": .1, "y1": .1, "x2": .2, "y2": .2}]))
    assert res["reason"] == "cap"
    ag.site_limits = {}
    st.busy.add("D9-5")                               # a still of this camera is on its way
    ok, res = st.handle(args(rid="req-000006", boxes=[{"track_ref": "t8", "x1": .1, "y1": .1, "x2": .2, "y2": .2}]))
    assert res["reason"] == "busy"
    st.stop()


def test_skips_without_camera_main_stream_or_time():
    ag = Agent(Worker(FakeConn(main_jpeg()), main=None))
    st = S.Stills(ag)
    assert st.handle(args())[1]["reason"] == "no_main_stream"
    assert st.handle({**args(), "camera_id": "OTHER"})[1]["reason"] == "no_camera"
    assert st.handle({**args(), "request_id": "x"})[1]["reason"] == "bad_request"
    ag2 = Agent(Worker(FakeConn(main_jpeg(), delay=2.0)))       # the camera answers too late
    st2 = S.Stills(ag2)
    t0 = time.monotonic()
    ok, res = st2.handle(args(deadline_ms=400))
    assert res["reason"] == "timeout" and time.monotonic() - t0 < 1.5 and not ag2.portal.calls
    st3 = S.Stills(Agent(Worker(FakeConn(main_jpeg()))))      # arrived after its deadline (portal clock)
    res = st3.handle(args(expires_at_ms=int(time.time() * 1000) - 5000))[1]
    assert res["reason"] == "timeout"
    st2.stop()


def test_warm_stream_answers_fast_and_closes_after():
    conn = FakeConn(main_jpeg(), fps=10)
    ag = Agent(Worker(conn))
    st = S.Stills(ag)
    assert st.handle(args())[1]["status"] == "ok"
    st.recent["D9-5"].clear()
    t0 = time.monotonic()
    res = st.handle(args(rid="req-warm01", boxes=[{"track_ref": "t2", "x1": .1, "y1": .1, "x2": .3, "y2": .3}]))[1]
    assert res["status"] == "ok" and abs(res["capture_delay_ms"]) <= S.CAPTURE_WINDOW_MS
    assert time.monotonic() - t0 < 1.0 and conn.opened == 1       # the same open stream
    r = st.readers["D9-5"]
    r.until = 0                                                    # warm time over: stream closed, pictures dropped
    for _ in range(40):
        if not r.alive:
            break
        time.sleep(0.1)
    assert not r.alive and len(r.ring) == 0
