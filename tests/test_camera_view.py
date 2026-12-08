"""Camera worker: pictures passed on as FFmpeg made them, picture shape, 429 handling and the sharp big-view
pictures the portal asks for while someone watches (no FFmpeg / network needed: fake source + fake portal)."""
import threading
import time

import numpy as np
import pytest

from cctvbridge import camera as C
from cctvbridge.connectors.builtin import qscale, scale_filter

JPEG = b"\xff\xd8" + b"\x00" * 100 + b"\xff\xd9"


class FakeSource:
    """Gives a JPEG (as the FFmpeg pipe does) ~20 times a second; remembers the options it was opened with."""

    def __init__(self):
        self.opened = []

    def handles(self, source):
        return True

    def frames(self, source, opts, stop):
        self.opened.append((source, dict(opts)))
        while not stop.is_set():
            yield JPEG
            time.sleep(0.05)


class Registry:
    def __init__(self, src):
        self.src = src

    def for_source(self, source):
        return self.src


class Answer:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body or {}, headers or {}

    def json(self):
        return self._body


class FakePortal:
    def __init__(self, answers=None):
        self.pushes, self.answers, self.lock = [], answers, threading.Lock()

    def push(self, camera_id, jpeg, view=False):
        with self.lock:
            self.pushes.append((time.time(), view, jpeg))
        return self.answers(view) if self.answers else Answer(200, {"ok": True})


def run(worker, sec):
    worker.start()
    time.sleep(sec)
    worker.stop()
    time.sleep(0.2)


def test_ffmpeg_pictures_are_sent_as_made():
    src, portal = FakeSource(), FakePortal()
    w = C.CameraWorker("dev:1:1", "CH1", "dvr", "rtsp://x/102", Registry(src), portal, {"fps": 5, "height": 720})
    w.camera_id = "D1"
    run(w, 1.2)
    assert portal.pushes and all(j == JPEG and not v for _, v, j in portal.pushes)
    opts = src.opened[0][1]
    assert opts["jpeg"] and opts["height"] == 720 and opts["aspect"] == "auto" and opts["quality"] == 75
    assert 3 <= len(portal.pushes) <= 8                     # ~5 a second


def test_too_many_requests_waits_as_told_not_3_s():
    src = FakeSource()
    answers = iter([Answer(429, {"detail": "busy"}, {"Retry-After": "0.3"})] + [Answer(200, {"ok": True})] * 100)
    portal = FakePortal(lambda view: next(answers))
    w = C.CameraWorker("dev:1:1", "CH1", "dvr", "rtsp://x/102", Registry(src), portal, {"fps": 5})
    w.camera_id = "D1"
    run(w, 1.5)
    assert len(portal.pushes) >= 4                          # old bridge: 1 push, then 3 s silence


def test_view_starts_on_request_and_stops_by_itself():
    src = FakeSource()
    asking = {"on": True}

    def answers(view):
        return Answer(200, {"ok": True, "view": {"sec": 2, "fps": 10, "height": 1080, "quality": 80}} if asking["on"] else {"ok": True})
    portal = FakePortal(answers)
    w = C.CameraWorker("dev:1:1", "CH1", "dvr", "rtsp://x/102", Registry(src), portal, {"fps": 3}, view_source="rtsp://x/101")
    w.camera_id = "D1"
    w.start()
    time.sleep(1.5)
    views = [p for p in portal.pushes if p[1]]
    assert views, "no sharp pictures while the portal asks"
    main = [o for s, o in src.opened if s == "rtsp://x/101"]
    assert main and main[0]["height"] == 1080 and main[0]["quality"] == 80 and main[0]["fps"] == 10
    assert w.status().get("view_fps") is not None or w.view.alive
    asking["on"] = False
    time.sleep(3.5)                                          # 2 s after the last request + program end
    n = len([p for p in portal.pushes if p[1]])
    time.sleep(1.0)
    assert len([p for p in portal.pushes if p[1]]) == n      # stopped
    assert not w.view.alive
    normal = [p for p in portal.pushes if not p[1]]
    assert len(normal) >= 10                                 # the normal pictures never stopped
    w.stop()


def test_new_settings_restart_the_stream_program():
    src, portal = FakeSource(), FakePortal()
    w = C.CameraWorker("dev:1:1", "CH1", "dvr", "rtsp://x/102", Registry(src), portal, {"fps": 3, "height": 720})
    w.camera_id = "D1"
    w.start()
    time.sleep(0.5)
    w.apply({"fps": 3, "height": 720, "aspect": "16:9"})
    time.sleep(0.8)
    w.stop()
    assert [o["aspect"] for _, o in src.opened][:2] == ["auto", "16:9"]


@pytest.mark.parametrize("size,aspect,want", [
    ((288, 352), "16:9", (288, 512)),      # DVR sub-stream of a 16:9 camera
    ((288, 352), "auto", (288, 352)),      # auto keeps what it cannot know
    ((1080, 960), "auto", (720, 1280)),    # "1080p lite" -> 16:9, at most 720 high
    ((1280, 720), "auto", (720, 404)),     # phone held upright stays upright
    ((720, 1280), "keep", (720, 1280)),
    ((1080, 1920), "auto", (720, 1280)),
])
def test_fit_shapes(size, aspect, want):
    out = C.fit(np.zeros((*size, 3), np.uint8), 720, aspect)
    assert out.shape[:2] == want


def test_scale_filter_and_quality():
    assert scale_filter(720, "16:9") == "scale=w=trunc(min(720\\,ih)*16/9/2)*2:h=min(720\\,ih)"
    assert "between(dar" in scale_filter(720) and scale_filter(480, "keep") == "scale=w=-2:h=min(480\\,ih)"
    assert [qscale(q) for q in (75, 80, 85, 95)] == [5, 4, 3, 2]
