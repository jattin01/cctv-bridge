"""The FFmpeg-program path used where OpenCV has no FFmpeg (the Android app): HTTP video and a real RTSP camera
stand-in (MediaMTX + ffmpeg test picture). Needs `ffmpeg` on PATH; RTSP part needs $RTSP_TEST_URL."""
import os
import shutil
import subprocess
import threading
import time

import pytest

from cctvbridge.connectors import SourceError
from cctvbridge.connectors import builtin as B

FFMPEG = shutil.which("ffmpeg")                         # full ffmpeg: makes the test clip
PIPE_FFMPEG = os.environ.get("PIPE_FFMPEG") or FFMPEG    # the program under test (CI: the app's small build)
pytestmark = pytest.mark.skipif(not FFMPEG, reason="ffmpeg not installed")


@pytest.fixture(autouse=True)
def pipe_mode(monkeypatch):
    monkeypatch.setenv("CCTV_FFMPEG", PIPE_FFMPEG)
    monkeypatch.setattr(B, "_CV_FFMPEG", False)        # act like OpenCV on Android
    assert B._use_pipe()


def take(gen, n, stop):
    out = []
    for f in gen:
        out.append(f)
        if len(out) >= n:
            stop.set()
            break
    gen.close()
    return out


def test_http_video(tmp_path):
    clip = tmp_path / "t.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=640x360:rate=10",
                    "-t", "8", "-pix_fmt", "yuv420p", str(clip)], check=True)
    srv = subprocess.Popen(["python", "-m", "http.server", "18931", "--bind", "127.0.0.1"], cwd=tmp_path,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        stop = threading.Event()
        t0 = time.time()
        frames = take(B.HttpStream().frames("http://127.0.0.1:18931/t.mp4", {"fps": 4}, stop), 6, stop)
        assert len(frames) == 6 and frames[0].shape == (360, 640, 3)
        assert time.time() - t0 < 20
    finally:
        srv.kill()


def test_unreachable_gives_clear_error():
    with pytest.raises(SourceError):
        for _ in B.Rtsp().frames("rtsp://127.0.0.1:18999/none", {"connect_sec": 2, "read_sec": 2}, threading.Event()):
            pass


def test_stop_ends_program():
    url = os.environ.get("RTSP_TEST_URL")
    if not url:
        pytest.skip("no RTSP test server")
    stop = threading.Event()
    gen = B.Rtsp().frames(url, {"fps": 3}, stop)
    frames = take(gen, 3, stop)
    assert len(frames) == 3 and frames[0].ndim == 3


def test_rtsp_frames_and_rate():
    url = os.environ.get("RTSP_TEST_URL")
    if not url:
        pytest.skip("no RTSP test server")
    stop = threading.Event()
    t0 = time.time()
    frames = take(B.Rtsp().frames(url, {"fps": 2}, stop), 6, stop)
    took = time.time() - t0
    assert len(frames) == 6 and frames[0].shape[0] == 360
    assert took > 1.5, f"fps filter not applied ({took:.1f} s for 6 frames at 2/s)"


def test_pipe_gives_jpeg_as_made_in_the_right_shape(tmp_path):
    """Camera worker mode: FFmpeg scales ("1080p lite" 960x1080 -> 16:9) and its JPEG is passed on as made."""
    import cv2
    import numpy as np
    clip = tmp_path / "lite.mp4"
    subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=960x1080:rate=10",
                    "-t", "6", "-pix_fmt", "yuv420p", str(clip)], check=True)
    srv = subprocess.Popen(["python", "-m", "http.server", "18932", "--bind", "127.0.0.1"], cwd=tmp_path,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        stop = threading.Event()
        opts = {"fps": 4, "jpeg": True, "height": 720, "aspect": "auto", "quality": 75}
        pics = take(B.HttpStream().frames("http://127.0.0.1:18932/lite.mp4", opts, stop), 3, stop)
        assert len(pics) == 3 and all(isinstance(p, bytes) and p[:2] == b"\xff\xd8" for p in pics)
        img = cv2.imdecode(np.frombuffer(pics[0], np.uint8), cv2.IMREAD_COLOR)
        assert img.shape[:2] == (720, 1280)
        stop2 = threading.Event()
        pics = take(B.HttpStream().frames("http://127.0.0.1:18932/lite.mp4", {**opts, "aspect": "keep", "height": 480}, stop2), 1, stop2)
        assert cv2.imdecode(np.frombuffer(pics[0], np.uint8), cv2.IMREAD_COLOR).shape[:2] == (480, 426)
    finally:
        srv.kill()
