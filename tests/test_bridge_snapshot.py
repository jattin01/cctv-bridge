"""Bridge 2.6.2: Hikvision snapshot capture + the recorder login guard, against a fake Hikvision web server (HTTP Digest
login, JPEG pictures, 401, 404, slow answers).

Covers: one JPEG per picture with Digest (connections kept, no second login per request), rate spreading (channels
not all at the same instant), the per-recorder parallel cap, 401 -> EVERY request to the device stops with exactly one
failed login (also with many channels starting together, and in the full CameraWorker path), no retry until the login
changes or the pause is over (then exactly one try), a 401 after the password was changed on the recorder costs one
failed login (requests' own Digest would try twice), RTSP readers share the same guard (FFmpeg "401" text, OpenCV
silence + one RTSP DESCRIBE), auto -> snapshot / auto -> RTSP fallback, path variants, picture size request, Basic-only
recorders, the connection test in snapshot mode, and that a recorder JPEG of the right size is sent untouched."""
import hashlib
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

try:                                   # public bridge repository (cctvbridge at the top) / portal repository
    from cctvbridge import camera as CAM
    from cctvbridge import channels as CH
    from cctvbridge import devices as DEV
    from cctvbridge import hikcapture as HC
    from cctvbridge.connectors import SourceError
except ImportError:
    from bridge.cctvbridge import camera as CAM
    from bridge.cctvbridge import channels as CH
    from bridge.cctvbridge import devices as DEV
    from bridge.cctvbridge import hikcapture as HC
    from bridge.cctvbridge.connectors import SourceError

cv2 = pytest.importorskip("cv2")
np = pytest.importorskip("numpy")

USER, GOOD = "admin", "Secret#12"
REALM = "DS-7232HGHI"


def _jpeg(w=352, h=288, q=70):
    img = np.zeros((h, w, 3), np.uint8)
    img[:, : w // 2] = (40, 120, 200)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, q])[1].tobytes()


class Hik:
    """State of the fake recorder."""

    def __init__(self):
        self.password = GOOD
        self.lock = threading.Lock()
        self.reqs: list[tuple[float, str, bool]] = []      # (time, path, had login)
        self.failed_logins = 0
        self.challenges = 0
        self.now = 0
        self.max_now = 0
        self.delay = 0.0
        self.missing: set[str] = set()                     # paths answered 404
        self.basic_only = False
        self.big = None                                    # (w, h): pictures this big unless a size is asked
        self.size_param_ok = True
        self.connections: set[int] = set()
        self.reject_nonces_before = 0.0
        self.forbidden: set[str] = set()
        self.forbidden_body = b"<ResponseStatus><statusString>Invalid Operation</statusString></ResponseStatus>"

    def count(self, path=None):
        with self.lock:
            return sum(1 for r in self.reqs if path is None or path in r[1])


def _md5(s):
    return hashlib.md5(s.encode()).hexdigest()


def make_handler(hik: Hik):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"                      # keep-alive like the real recorder

        def log_message(self, *a):
            pass

        def _send(self, code, body=b"", ctype="text/plain", hdrs=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (hdrs or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _auth_ok(self):
            a = self.headers.get("Authorization") or ""
            if hik.basic_only:
                import base64
                if not a.lower().startswith("basic "):
                    return None
                u, _, p = base64.b64decode(a[6:]).decode().partition(":")
                return u == USER and p == hik.password
            if not a.lower().startswith("digest "):
                return None
            f = dict(re.findall(r'(\w+)="?([^",]*)"?', a[7:]))
            ha1 = _md5(f"{f.get('username')}:{REALM}:{hik.password}")
            ha2 = _md5(f"GET:{f.get('uri')}")
            want = _md5(f"{ha1}:{f.get('nonce')}:{f.get('nc')}:{f.get('cnonce')}:{f.get('qop')}:{ha2}")
            if hik.reject_nonces_before:
                m = re.match(r"(?:abc|def)([\d.]+)", f.get("nonce") or "")
                if not m or float(m.group(1)) < hik.reject_nonces_before - 1:
                    return "stale"
            return f.get("username") == USER and f.get("response") == want

        def do_GET(self):
            with hik.lock:
                hik.now += 1
                hik.max_now = max(hik.max_now, hik.now)
                hik.connections.add(id(self.connection))
                hik.reqs.append((time.time(), self.path, bool(self.headers.get("Authorization"))))
            try:
                ok = self._auth_ok()
                if ok is None:
                    with hik.lock:
                        hik.challenges += 1
                    ch = 'Basic realm="x"' if hik.basic_only else f'Digest realm="{REALM}", qop="auth", nonce="abc{time.time()}", stale="FALSE"'
                    return self._send(401, b"<x/>", hdrs={"WWW-Authenticate": ch})
                if ok == "stale":                  # old nonce after a restart: 401, but not a failed login
                    ch = f'Digest realm="{REALM}", qop="auth", nonce="abc{time.time()}", stale="FALSE"'
                    return self._send(401, b"<x/>", hdrs={"WWW-Authenticate": ch})
                if not ok:
                    with hik.lock:
                        hik.failed_logins += 1
                    ch = 'Basic realm="x"' if hik.basic_only else f'Digest realm="{REALM}", qop="auth", nonce="def{time.time()}", stale="FALSE"'
                    return self._send(401, b"<x/>", hdrs={"WWW-Authenticate": ch})
                if hik.delay:
                    time.sleep(hik.delay)
                path = self.path.split("?")[0]
                if path in hik.forbidden:
                    return self._send(403, hik.forbidden_body, "application/xml")
                if path in hik.missing or not path.endswith("/picture"):
                    return self._send(404, b"<ResponseStatus><statusCode>4</statusCode></ResponseStatus>", "application/xml")
                q = dict(re.findall(r"(\w+)=(\d+)", self.path.split("?", 1)[1])) if "?" in self.path else {}
                if hik.big and not ("videoResolutionWidth" in q and hik.size_param_ok):
                    data = _jpeg(*hik.big)
                elif "videoResolutionWidth" in q:
                    data = _jpeg(int(q["videoResolutionWidth"]), int(q["videoResolutionHeight"]))
                else:
                    data = _jpeg()
                return self._send(200, data, "image/jpeg")
            finally:
                with hik.lock:
                    hik.now -= 1
    return H


@pytest.fixture
def hik():
    h = Hik()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(h))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    h.port = srv.server_address[1]
    yield h
    srv.shutdown()
    srv.server_close()


def dev_cfg(hik, password=GOOD, capture="snapshot", parallel=None):
    o = {"capture": capture}
    if parallel:
        o["snapshot_parallel"] = parallel
    return {"id": 16, "name": "DVR school", "kind": "dvr", "profile": "hikvision", "host": "127.0.0.1", "rtsp_port": 1,
            "http_port": hik.port, "username": USER, "options": o}


def make_device(hik, password=GOOD, capture="snapshot", parallel=None, rtsp=None, first=1):
    hub = HC.HikHub()
    d = dev_cfg(hik, password, capture, parallel)
    key = HC.cred_key(d, password)
    hub.guard(16, key, "DVR school")
    hd = hub.device(16)
    hd.configure(d, password, capture, rtsp or {}, key, first)
    return hub, hd


def run_channels(hub, registry, channels, fps, seconds, stop=None):
    """Read hik://16/<ch>/sub for every channel in its own thread; returns {ch: [time of each picture]} + errors."""
    conn = HC.HikConnector(hub, registry)
    got = {c: [] for c in channels}
    errs = {}
    stop = stop or threading.Event()

    def one(c):
        src = HC.source(16, c, "sub", hub.get(16).gen, hub.get(16).capture)
        try:
            for _ in conn.frames(src, {"fps": fps, "connect_sec": 2, "read_sec": 2, "height": 720, "who": f"dev:16:{c}"}, stop):
                got[c].append(time.time())
        except Exception as e:  # noqa: BLE001
            errs[c] = e
    ts = [threading.Thread(target=one, args=(c,), daemon=True) for c in channels]
    for t in ts:
        t.start()
    time.sleep(seconds)
    stop.set()
    for t in ts:
        t.join(5)
    return got, errs


class NoRtsp:
    profiles: list = []

    def __init__(self):
        self.opened = []

    def for_source(self, src):
        reg = self

        class C:
            def frames(self, s, opts, stop):
                reg.opened.append(s)
                while not stop.is_set():
                    yield b"\xff\xd8rtsp-frame" + b"\x00" * 80 + b"\xff\xd9"
                    stop.wait(0.2)
        return C()


# ---------------------------------------------------------------------------------------------- snapshot basics
def test_snapshot_digest_jpeg_and_connection_reuse(hik):
    hub, hd = make_device(hik)
    for _ in range(5):
        data = hd.snapshot(3, "sub", "dev:16:3", (2, 2), 1.0)
        assert data[:2] == b"\xff\xd8"
    assert hik.failed_logins == 0
    assert hik.count("/ISAPI/Streaming/channels/302/picture") >= 5
    assert hik.challenges == 1                   # one challenge, then the login is sent with every request
    assert len(hik.connections) == 1             # one kept-alive connection
    assert hd.guard.state == "ok"


def test_401_stops_everything_with_one_failed_login(hik):
    hub, hd = make_device(hik, password="wrong")
    got, errs = run_channels(hub, NoRtsp(), range(1, 27), fps=2, seconds=2.5)
    assert hik.failed_logins == 1                # 26 channels starting together: only one login was tried
    assert not any(got.values())
    assert errs and all(isinstance(e, HC.AuthLocked) for e in errs.values())
    assert "wrong username or password" in str(next(iter(errs.values())))
    assert hd.guard.locked
    n = hik.count()
    got, errs = run_channels(hub, NoRtsp(), range(1, 27), fps=2, seconds=1.5)
    assert hik.count() == n and hik.failed_logins == 1      # stopped: not one more request


def test_password_changed_on_recorder_costs_two_failed_logins(hik):
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    hik.password = "changed-on-the-dvr"
    with pytest.raises(HC.Busy):                 # refused with the remembered nonce: no verdict yet
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hik.failed_logins == 1                # requests' HTTPDigestAuth alone would have tried twice here
    with pytest.raises(HC.AuthLocked):           # the next request checks it with a fresh challenge: refused -> stop
        hd.snapshot(2, "sub", "dev:16:2", (2, 2), 1.0)
    assert hik.failed_logins == 2
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(2, "sub", "dev:16:2", (2, 2), 1.0)
    assert hik.failed_logins == 2


def test_recorder_restart_forgets_nonces_without_lock(hik):
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    hik.reject_nonces_before = time.time() + 1   # restarted recorder: old nonces refused, WITHOUT stale=true
    time.sleep(1.1)
    with pytest.raises(HC.Busy):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)[:2] == b"\xff\xd8"     # fresh challenge: works
    assert not hd.guard.locked and hd.guard.state == "ok"


def test_403_not_supported_is_no_lock(hik):
    hik.forbidden = {"/ISAPI/Streaming/channels/102/picture"}
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)       # next variant (main-stream id)
    assert not hd.guard.locked and hd.variant == (0, True)
    hik.forbidden_body = b"<ResponseStatus><subStatusCode>userLocked</subStatusCode></ResponseStatus>"
    hik.forbidden = {"/ISAPI/Streaming/channels/201/picture"}
    with pytest.raises(HC.AuthLocked):                            # the recorder says the user is locked: stop
        hd.snapshot(2, "sub", "dev:16:2", (2, 2), 1.0)


def test_lock_lifts_only_when_login_changes(hik):
    hub, hd = make_device(hik, password="wrong")
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    # same (wrong) login again in a new config: still stopped
    d = dev_cfg(hik)
    hub.guard(16, HC.cred_key(d, "wrong"), "DVR school")
    assert hub.get(16).guard.locked
    # the password typed again in the portal: new guard, works
    g = hub.guard(16, HC.cred_key(d, GOOD), "DVR school")
    hd.configure(d, GOOD, "snapshot", {}, HC.cred_key(d, GOOD), 1, g)
    assert not hd.guard.locked
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)[:2] == b"\xff\xd8"
    assert hik.failed_logins == 1


def test_lock_pause_then_exactly_one_try(hik, monkeypatch):
    monkeypatch.setattr(HC, "LOCK_SEC", 0.6)
    hub, hd = make_device(hik, password="wrong")
    got, errs = run_channels(hub, NoRtsp(), range(1, 9), fps=4, seconds=1.0)
    assert hik.failed_logins == 1
    got, errs = run_channels(hub, NoRtsp(), range(1, 9), fps=4, seconds=1.0)    # pause over: one try, locked again
    assert hik.failed_logins == 2
    assert hd.guard.locked and hd.guard.locks == 2               # the second pause is longer (doubles)


def test_rate_spread_over_time(hik):
    hub, hd = make_device(hik)
    got, errs = run_channels(hub, NoRtsp(), range(1, 11), fps=2, seconds=3.2)
    assert not errs
    for c, ts in got.items():
        assert 4 <= len(ts) <= 8, (c, len(ts))
    # the channels ask at different moments: within one period no 50 ms window holds more than 3 of the 10 requests
    times = sorted(t for t, p, _ in hik.reqs if p.endswith("/picture"))[-20:]
    phases = sorted((t % 0.5) for t in times)
    dense = max(sum(1 for p in phases if a <= p < a + 0.05) for a in phases)
    assert dense <= 6                            # 20 requests = 2 periods -> at most 3 per window per period


def test_parallel_cap_on_slow_recorder(hik):
    hik.delay = 0.6
    hub, hd = make_device(hik, parallel=3)
    hd.snapshot(1, "sub", "dev:16:1", (3, 3), 2.0)       # login checked first (else only one channel may try)
    got, errs = run_channels(hub, NoRtsp(), range(1, 13), fps=2, seconds=3.0)
    assert hik.max_now <= 3
    assert hd.stats["skipped"] > 0               # pictures without a free slot were skipped, not queued
    assert hik.failed_logins == 0


def test_slow_answers_time_out_without_lock(hik):
    hik.delay = 2.5
    hub, hd = make_device(hik)
    conn = HC.HikConnector(hub, NoRtsp())
    stop = threading.Event()
    t0 = time.time()
    with pytest.raises(SourceError) as e:
        for _ in conn.frames(HC.source(16, 1, "sub", hd.gen, "snapshot"),
                             {"fps": 2, "connect_sec": 1, "read_sec": 1, "who": "dev:16:1"}, stop):
            pass
    assert "not reachable" in str(e.value) and not isinstance(e.value, HC.AuthLocked)
    assert time.time() - t0 < 10
    assert not hd.guard.locked and hik.failed_logins == 0


def test_404_tries_main_stream_id_then_keeps_it(hik):
    hik.missing = {"/ISAPI/Streaming/channels/102/picture", "/ISAPI/Streaming/channels/202/picture"}
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hd.variant == (0, True)
    n102 = hik.count("/102/picture")
    hd.snapshot(2, "sub", "dev:16:2", (2, 2), 1.0)
    assert hik.count("/202/picture") == 0 and hik.count("/201/picture") == 1 and hik.count("/102/picture") == n102


def test_picture_size_asked_from_recorder(hik):
    hik.big = (1920, 1080)
    hub, hd = make_device(hik)
    data = hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0, height=720)
    from_jpeg = CAM_jpeg_size(data)
    assert from_jpeg == (1280, 720) and "videoResolutionWidth=1280" in hd.size_query[(1, "sub")]
    hik.size_param_ok = False                    # firmware ignores the size: resized here (same rules as video)
    hub, hd = make_device(hik)
    data = hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0, height=720)
    assert hd.size_query[(1, "sub")] == "" and CAM_jpeg_size(data) == (1920, 1080)
    assert CAM_jpeg_size(HC.fit_jpeg(data, 720, "auto", 75)) == (1280, 720)


def CAM_jpeg_size(data):
    try:
        from cctvbridge.stills import jpeg_size
    except ImportError:
        from bridge.cctvbridge.stills import jpeg_size
    return jpeg_size(data)


def test_right_size_jpeg_is_sent_untouched():
    data = _jpeg(352, 288)
    assert HC.fit_jpeg(data, 720, "auto", 75) is data
    for (w, h) in ((352, 288), (704, 576), (960, 1080), (1920, 1080), (640, 360)):
        for height, aspect in ((720, "auto"), (288, "auto"), (360, "16:9"), (480, "keep")):
            img = np.zeros((h, w, 3), np.uint8)
            assert CAM.fit(img, height, aspect).shape[1::-1] == CAM.fit_size(w, h, height, aspect)


def test_basic_only_recorder(hik):
    hik.basic_only = True
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)[:2] == b"\xff\xd8"
    hik.password = "x"
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hik.failed_logins == 1


# ---------------------------------------------------------------------------------------------- auto
def test_auto_uses_snapshot_when_recorder_gives_jpeg(hik):
    reg = NoRtsp()
    hub, hd = make_device(hik, capture="auto", rtsp={(1, "sub"): "rtsp://x/101", (2, "sub"): "rtsp://x/201"})
    got, errs = run_channels(hub, reg, [1, 2], fps=2, seconds=1.5)
    assert hd.mode == "snapshot" and not reg.opened and all(got.values())


def test_auto_falls_back_to_rtsp(hik):
    hik.missing = {f"/ISAPI/Streaming/channels/{c}0{s}/picture" for c in (1, 2) for s in (1, 2)} | \
                  {f"/Streaming/channels/{c}0{s}/picture" for c in (1, 2) for s in (1, 2)}
    reg = NoRtsp()
    hub, hd = make_device(hik, capture="auto", rtsp={(1, "sub"): "rtsp://x/102", (2, "sub"): "rtsp://x/202"})
    rep = {}
    conn = HC.HikConnector(hub, reg)
    stop = threading.Event()
    frames = conn.frames(HC.source(16, 2, "sub", hd.gen, "auto"), {"fps": 2, "read_sec": 2, "report": rep, "who": "dev:16:2"}, stop)
    assert next(frames).startswith(b"\xff\xd8rtsp")
    stop.set()
    assert hd.mode == "rtsp" and "404" in hd.mode_why and rep["capture"] == "rtsp (auto)"
    assert reg.opened == ["rtsp://x/202"]
    n = hik.count()                              # decided once: other channels go straight to RTSP
    frames = conn.frames(HC.source(16, 1, "sub", hd.gen, "auto"), {"fps": 2, "who": "dev:16:1"}, threading.Event())
    next(frames)
    assert hik.count() == n


def test_auto_with_wrong_password_does_not_fall_back_to_rtsp(hik):
    reg = NoRtsp()
    hub, hd = make_device(hik, password="nope", capture="auto", rtsp={(c, "sub"): f"rtsp://x/{c}02" for c in range(1, 9)})
    got, errs = run_channels(hub, reg, range(1, 9), fps=2, seconds=1.5)
    assert hik.failed_logins == 1 and not reg.opened and hd.guard.locked


# ---------------------------------------------------------------------------------------------- full worker path
class Portal:
    def __init__(self):
        self.pushes = []

    def push(self, camera_id, data, view=False, ondemand=False):
        self.pushes.append((camera_id, data[:2]))

        class R:
            status_code, headers = 200, {}

            def json(self):
                return {"ok": True}
        return R()


SETTINGS = {"fps": 2, "height": 720, "quality": 75, "transport": "tcp", "timeouts": {"connect_sec": 2, "read_sec": 2},
            "retry": {"initial_sec": 0.3, "max_sec": 1}}


def _workers(hub, registry, n, guard, src_for):
    ws = []
    for c in range(1, n + 1):
        w = CAM.CameraWorker(f"dev:16:{c}", f"CH{c}", "dvr", src_for(c), registry, Portal(), SETTINGS)
        w.camera_id, w.guard = f"D16-{c}", guard
        ws.append(w)
    return ws


def test_worker_path_snapshot_pictures_and_capture_report(hik):
    reg = NoRtsp()
    hub, hd = make_device(hik)
    conn = HC.HikConnector(hub, reg)

    class Reg:
        profiles: list = []

        def for_source(self, s):
            return conn
    ws = _workers(hub, Reg(), 4, hd.guard, lambda c: HC.source(16, c, "sub", hd.gen, "snapshot"))
    for w in ws:
        w.start()
    time.sleep(4.5)
    for w in ws:
        w.stop()
    for w in ws:
        st = w.status()
        assert st["capture"] == "snapshot" and w.sent >= 3, st
        assert all(d == b"\xff\xd8" for _, d in w.portal.pushes)
    assert hik.failed_logins == 0


def test_worker_path_wrong_password_one_failed_login_and_error(hik):
    hub, hd = make_device(hik, password="wrong")
    conn = HC.HikConnector(hub, NoRtsp())

    class Reg:
        profiles: list = []

        def for_source(self, s):
            return conn
    ws = _workers(hub, Reg(), 12, hd.guard, lambda c: HC.source(16, c, "sub", hd.gen, "snapshot"))
    for w in ws:
        w.start()
    time.sleep(3.0)
    n = hik.count()
    time.sleep(2.0)
    for w in ws:
        w.stop()
    assert hik.failed_logins == 1 and hik.count() == n
    assert all("wrong username or password" in w.error for w in ws), [w.error for w in ws]
    assert all(w.sent == 0 for w in ws)


# ---------------------------------------------------------------------------------------------- RTSP shares the guard
class FailingRtsp:
    """RTSP channel that fails like FFmpeg / OpenCV do with a wrong password."""
    profiles: list = []

    def __init__(self, msg):
        self.msg, self.calls, self.lock = msg, 0, threading.Lock()

    def for_source(self, src):
        return self

    def frames(self, src, opts, stop):
        with self.lock:
            self.calls += 1
        time.sleep(0.1)
        raise SourceError(self.msg)
        yield  # noqa


def test_rtsp_ffmpeg_401_stops_all_channels():
    g = HC.LoginGuard(16, "DVR")
    reg = FailingRtsp("the camera did not answer - method DESCRIBE failed: 401 Unauthorized")
    ws = _workers(None, reg, 10, g, lambda c: f"rtsp://admin:bad@10.0.0.9:554/Streaming/Channels/{c}02")
    for w in ws:
        w.start()
    time.sleep(2.5)
    for w in ws:
        w.stop()
    assert reg.calls == 1                        # one channel tried, the other nine never logged in
    assert g.locked and all("wrong username or password" in w.error for w in ws)


def test_rtsp_opencv_silence_checked_once_with_describe(monkeypatch):
    calls = []
    monkeypatch.setattr(CH, "describe", lambda url, u, p, timeout=2.5: calls.append((u, p)) or 401)
    g = HC.LoginGuard(16, "DVR")
    reg = FailingRtsp("the camera did not answer (address, port, login or RTSP turned off)")
    ws = _workers(None, reg, 6, g, lambda c: f"rtsp://admin:bad%23pw@10.0.0.9:554/Streaming/Channels/{c}02")
    for w in ws:
        w.start()
    time.sleep(2.0)
    for w in ws:
        w.stop()
    assert reg.calls == 1 and calls == [("admin", "bad#pw")] and g.locked


def test_rtsp_unreachable_tries_one_channel_at_a_time(monkeypatch):
    monkeypatch.setattr(CH, "describe", lambda *a, **k: 0)       # no answer at all: not a login problem
    monkeypatch.setattr(HC, "PROBE_BACKOFF", (0.2, 0.3))
    g = HC.LoginGuard(16, "DVR")

    class Slow(FailingRtsp):
        def __init__(self):
            super().__init__("the camera did not answer (address, port, login or RTSP turned off)")
            self.now = self.max_now = 0

        def frames(self, src, opts, stop):
            with self.lock:
                self.calls += 1
                self.now += 1
                self.max_now = max(self.max_now, self.now)
            time.sleep(0.2)
            with self.lock:
                self.now -= 1
            raise SourceError(self.msg)
            yield  # noqa
    reg = Slow()
    ws = _workers(None, reg, 8, g, lambda c: f"rtsp://admin:pw@10.0.0.9:554/Streaming/Channels/{c}02")
    for w in ws:
        w.start()
    time.sleep(2.0)
    for w in ws:
        w.stop()
    assert reg.max_now == 1 and not g.locked and reg.calls >= 2


def test_guard_ok_lets_all_channels_connect():
    g = HC.LoginGuard(1)
    assert g.admit("a")[0] and not g.admit("b")[0]
    g.success("a")
    for x in "bcdef":                            # login proven: every channel connects (2 unproven at a time)
        assert g.admit(x)[0]
        g.success(x)
    g.failed("c", no_picture=False)              # a stream that ran and ended: no slow-down
    assert g.state == "ok"
    g.failed("c")                                # a failure without any picture: back to one channel at a time
    assert g.admit("d")[0] is False or g.state == "unknown"
    assert g.state == "unknown"


# ---------------------------------------------------------------------------------------------- connection test
def test_device_test_snapshot_mode(hik):
    args = {"profile": "hikvision", "host": "127.0.0.1", "rtsp_port": 1, "http_port": hik.port, "username": USER,
            "channel": 1, "stream": "sub", "inspect": False, "capture": "snapshot"}
    reg = NoRtsp()
    ok, res = DEV.test(args, GOOD, reg, SETTINGS, [])
    assert ok and res["capture"] == "snapshot" and res["snapshot"] and res["width"] == 352
    assert res["steps"][-1]["name"].startswith("Snapshot") and not reg.opened
    ok, res = DEV.test(args, "Bad-pass-77", reg, SETTINGS, [])
    assert not ok and "wrong username or password" in res["steps"][-1]["detail"] and hik.failed_logins == 1
    assert not reg.opened and "Bad-pass-77" not in str(res)


def test_capture_only_for_hikvision():
    assert DEV.capture_of("hikvision", "snapshot") == "snapshot"
    assert DEV.capture_of("hikvision", None) == "rtsp"
    assert DEV.capture_of("dahua", "snapshot") == "rtsp"
    assert DEV.capture_of("hikvision", "weird") == "rtsp"


def test_source_has_no_password(hik):
    s = HC.source(16, 3, "sub", 2, "snapshot")
    assert s == "hik://16/3/sub?g=2&c=snapshot" and HC.parse(s) == (16, 3, "sub")


def test_passing_connection_test_with_same_login_lifts_the_stop(hik):
    hub, hd = make_device(hik, password="Old-pass-1")
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    hub.test_passed(16, HC.cred_key(dev_cfg(hik), "other-login"))      # a test with another login: no effect
    assert hd.guard.locked
    hik.password = "Old-pass-1"                                        # fixed on the recorder itself
    hub.test_passed(16, HC.cred_key(dev_cfg(hik), "Old-pass-1"))
    assert not hd.guard.locked and hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)[:2] == b"\xff\xd8"


def test_snapshot_network_errors_do_not_slow_other_channels(hik):
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    hd.host = "127.0.0.2"                                              # nothing listens there on this port
    hd._session = None
    with pytest.raises(SourceError):
        hd.snapshot(2, "sub", "dev:16:2", (1, 1), 1.0)
    assert hd.guard.state == "ok"


def test_ffmpeg_pointer_text_is_not_a_refused_login():
    g = HC.LoginGuard(1)
    g.success("x")
    HC.classify_rtsp_failure(g, "a", "the camera stopped sending pictures - [h264 @ 0x55d4401e2c0] error while decoding",
                             "rtsp://u:p@h/1", True)
    assert not g.locked
    HC.classify_rtsp_failure(g, "a", "method DESCRIBE failed: 401 Unauthorized", "rtsp://u:p@h/1", False)
    assert g.locked


def test_ok_state_limits_simultaneous_new_connections():
    g = HC.LoginGuard(1)
    assert g.admit("a")[0]
    g.success("a")
    assert g.admit("b")[0] and g.admit("c")[0] and not g.admit("d")[0]     # 2 unproven connections at a time
    assert g.admit("d", connect=False)[0]                                  # snapshot requests use request slots
    g.success("b")
    assert g.admit("d")[0]


def test_unclassified_failures_back_off_between_channels(monkeypatch):
    monkeypatch.setattr(HC, "PROBE_BACKOFF", (0.4, 0.8))
    g = HC.LoginGuard(1)
    assert g.admit("a")[0]
    g.failed("a")
    ok, why, wait = g.admit("b")
    assert not ok and "waiting" in why and wait <= 0.4
    time.sleep(0.45)
    assert g.admit("b")[0]


def test_describe_always_checked_while_login_unproven(monkeypatch):
    calls = []
    monkeypatch.setattr(CH, "describe", lambda *a, **k: calls.append(1) or 0)
    g = HC.LoginGuard(1)
    for who in ("a", "b", "c"):
        g._next_probe = 0
        assert g.admit(who)[0]
        HC.classify_rtsp_failure(g, who, "the camera did not answer (address, port, login or RTSP turned off)",
                                 "rtsp://u:p@h/1", False)
    assert len(calls) == 3 and not g.locked


def test_connection_test_rate_limited_while_stopped(hik):
    hub, hd = make_device(hik, password="Old-pass-1")
    with pytest.raises(HC.AuthLocked):
        hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    key = HC.cred_key(dev_cfg(hik), "Old-pass-1")
    assert hub.test_wait(16, key) == 0 and hub.test_wait(16, key) > 500
    assert hub.test_wait(16, HC.cred_key(dev_cfg(hik), "new")) == 0


def test_firmware_refusing_remembered_nonces_switches_to_fresh_logins(hik):
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    for _ in range(2):                           # nonce refused twice within 10 min (recorder never says stale)
        hik.reject_nonces_before = time.time() + 1
        time.sleep(1.1)
        with pytest.raises(HC.Busy):
            hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
        assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hd._fresh
    hik.reject_nonces_before = time.time() + 1
    time.sleep(1.1)
    for _ in range(3):                           # every request a fresh challenge: no more refusals
        assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0)
    assert hik.failed_logins == 0 and not hd.guard.locked


def test_no_describe_once_stopped():
    g = HC.LoginGuard(1)
    g.auth_failed("a")
    assert not g.may_describe()


def test_403_with_clock_word_is_no_lock(hik):
    hik.forbidden = {"/ISAPI/Streaming/channels/102/picture"}
    hik.forbidden_body = b"<ResponseStatus><statusString>Invalid Operation: clock block</statusString></ResponseStatus>"
    hub, hd = make_device(hik)
    assert hd.snapshot(1, "sub", "dev:16:1", (2, 2), 1.0) and not hd.guard.locked
