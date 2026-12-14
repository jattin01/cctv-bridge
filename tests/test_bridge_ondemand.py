"""Bridge 2.6.0 on-demand view of a switched-off channel (bridge side), against a fake recorder stream and a fake
portal: the command starts a low-rate SUB-stream reader whose pictures are posted as on-demand pictures; the lease is
renewed by the portal's answers; it stops by itself when the answers stop (nobody watching), when the portal is not
reachable at all (lost server), at the hard time limit, on 410, on "ondemand_stop", when the channel is switched on;
the per-bridge cap; skip answers for a switched-on / unknown channel. Nothing goes to the offline buffer."""
import threading
import time

import pytest
import requests

try:                                   # public bridge repository (cctvbridge at the top) / portal repository
    from cctvbridge import crypto
    from cctvbridge import ondemand as OD
except ImportError:
    from bridge.cctvbridge import crypto
    from bridge.cctvbridge import ondemand as OD

JPEG = b"\xff\xd8" + b"\x00" * 200 + b"\xff\xd9"


class FakeConn:
    """A recorder channel: yields a JPEG at the asked rate; remembers what was opened and what is still open."""

    def __init__(self):
        self.opened, self.open_now, self.lock = [], 0, threading.Lock()

    def frames(self, source, opts, stop):
        with self.lock:
            self.opened.append((source, dict(opts)))
            self.open_now += 1
        try:
            while not stop.is_set():
                yield JPEG
                time.sleep(1 / max(0.5, opts["fps"]))
        finally:
            with self.lock:
                self.open_now -= 1


class FakeRegistry:
    profiles: list = []

    def __init__(self, conn):
        self.conn = conn

    def for_source(self, src):
        return self.conn


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body, self.headers = status, body if body is not None else {"ok": True}, {}

    def json(self):
        return self._body


class FakePortal:
    """answer: callable(camera_id) -> Resp, or an exception to raise (portal not reachable)."""

    def __init__(self, answer=None):
        self.pushes, self.lock = [], threading.Lock()
        self.answer = answer or (lambda cid: Resp(200, {"ok": True, "ondemand": {"sec": 60}}))

    def push(self, camera_id, data, view=False, ondemand=False):
        with self.lock:
            self.pushes.append((camera_id, view, ondemand))
        a = self.answer(camera_id)
        if isinstance(a, Exception):
            raise a
        return a


class Keys:
    def open_sealed(self, secret, bridge_id):
        if secret == "bad":
            raise crypto.CryptoError("no")
        return "pw"


class Agent:
    def __init__(self, portal, conn, enabled=(1,)):
        self.portal, self.registry, self.keys = portal, FakeRegistry(conn), Keys()
        self.ident = type("I", (), {"bridge_id": "BR-TEST"})()
        self.settings = {"fps": 3, "height": 720, "quality": 75, "transport": "tcp", "timeouts": {}, "retry": {}}
        self.config = {"devices": [{"id": 7, "name": "DVR 2", "kind": "dvr", "profile": "hikvision", "host": "111.111.111.242",
                                    "rtsp_port": 554, "username": "admin", "secret": "sealed", "rtsp_template": "",
                                    "channels": [{"channel": ch, "camera_id": f"D7-{ch}", "stream": "sub",
                                                  "enabled": ch in enabled, "name": f"Class {ch}"} for ch in range(1, 25)]}]}


def start_args(ch, **kw):
    return {"camera_id": f"D7-{ch}", "device_id": 7, "channel": ch, "lease_sec": 60, "fps": 2, "height": 360, "cap": 4, **kw}


def wait(fn, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(OD, "START_GRACE", 0)
    monkeypatch.setattr(OD, "MIN_LEASE", 0.5)
    monkeypatch.setattr(OD, "MIN_MAX_SEC", 1)


def test_start_sends_ondemand_pictures_of_the_sub_stream_and_renews():
    conn, portal = FakeConn(), FakePortal()
    od = OD.OnDemand(Agent(portal, conn))
    ok, res = od.handle("ondemand_start", start_args(5))
    assert ok and res["status"] == "ok" and res["message"] == "started"
    assert wait(lambda: len(portal.pushes) >= 3)
    cid, view, ondemand = portal.pushes[0]
    assert cid == "D7-5" and ondemand and not view
    src, opts = conn.opened[0]
    assert "111.111.111.242" in src and opts["fps"] == 2 and opts["height"] == 360   # small stream, low rate
    w = od.sessions["D7-5"]
    assert w.buffer is None and w.until > time.time() + 50                           # renewed by the answers
    ok, res = od.handle("ondemand_start", start_args(5))                             # second viewer: same reader
    assert res["message"] == "already running" and len(conn.opened) == 1
    assert od.running() == ["D7-5"]
    ok, res = od.handle("ondemand_stop", {"camera_id": "D7-5"})
    assert res["message"] == "stopped" and od.running() == []
    assert wait(lambda: conn.open_now == 0)


def test_stops_by_itself_when_the_portal_stops_renewing(fast):
    conn = FakeConn()
    portal = FakePortal(lambda cid: Resp(200, {"ok": True}))           # pictures taken, but no lease renewal
    od = OD.OnDemand(Agent(portal, conn))
    od.handle("ondemand_start", start_args(3, lease_sec=1))
    assert wait(lambda: portal.pushes)
    assert wait(lambda: od.running() == [], 6)
    assert wait(lambda: conn.open_now == 0)


def test_lost_server_never_leaves_the_stream_running(fast):
    conn = FakeConn()
    portal = FakePortal(lambda cid: requests.ConnectionError("portal gone"))
    od = OD.OnDemand(Agent(portal, conn))
    od.handle("ondemand_start", start_args(3, lease_sec=1))
    assert wait(lambda: conn.opened)
    assert wait(lambda: od.running() == [], 6)
    assert wait(lambda: conn.open_now == 0)


def test_hard_time_limit_even_while_renewed(fast):
    conn, portal = FakeConn(), FakePortal()                            # portal keeps renewing 60 s
    od = OD.OnDemand(Agent(portal, conn))
    od.handle("ondemand_start", start_args(4, max_sec=1))
    assert wait(lambda: portal.pushes)
    assert wait(lambda: od.running() == [], 6)


def test_410_stops_at_once():
    conn = FakeConn()
    portal = FakePortal(lambda cid: Resp(410, {"detail": "Nobody is watching"}))
    od = OD.OnDemand(Agent(portal, conn))
    od.handle("ondemand_start", start_args(6))
    assert wait(lambda: od.running() == [], 4)
    assert len(portal.pushes) == 1


def test_cap_and_skip_answers():
    conn, portal = FakeConn(), FakePortal()
    od = OD.OnDemand(Agent(portal, conn, enabled=(1,)))
    assert od.handle("ondemand_start", start_args(2, cap=2))[1]["status"] == "ok"
    assert od.handle("ondemand_start", start_args(3, cap=2))[1]["status"] == "ok"
    ok, res = od.handle("ondemand_start", start_args(4, cap=2))
    assert ok and res["status"] == "skipped" and res["reason"] == "cap" and "limit 2" in res["message"]
    ok, res = od.handle("ondemand_start", start_args(9, cap=99))       # the portal cannot go above the hard cap
    assert od.handle("ondemand_start", {**start_args(1)})[1]["reason"] == "on"          # switched on: normal stream
    assert od.handle("ondemand_start", {**start_args(30)})[1]["reason"] == "no_channel"
    assert od.handle("ondemand_start", {**start_args(5), "camera_id": "OTHER"})[1]["reason"] == "no_channel"
    od.stop_all()
    assert wait(lambda: conn.open_now == 0)


def test_hard_cap_of_the_bridge():
    conn, portal = FakeConn(), FakePortal()
    od = OD.OnDemand(Agent(portal, conn, enabled=()))
    res = [od.handle("ondemand_start", start_args(ch, cap=50))[1] for ch in range(1, OD.HARD_CAP + 3)]
    assert sum(r["status"] == "ok" for r in res) == OD.HARD_CAP
    assert res[-1]["reason"] == "cap"
    od.stop_all()


def test_password_that_cannot_be_opened():
    conn, portal = FakeConn(), FakePortal()
    a = Agent(portal, conn)
    a.config["devices"][0]["secret"] = "bad"
    ok, res = OD.OnDemand(a).handle("ondemand_start", start_args(2))
    assert res["reason"] == "error" and "password" in res["message"] and "pw" not in res["message"]
    assert not conn.opened


def test_switched_on_meanwhile_stops_the_ondemand_reader():
    conn, portal = FakeConn(), FakePortal()
    a = Agent(portal, conn)
    od = OD.OnDemand(a)
    od.handle("ondemand_start", start_args(8))
    assert wait(lambda: portal.pushes)
    a.config["devices"][0]["channels"][7]["enabled"] = True            # batch switch turned channel 8 on
    od.sync()
    assert od.running() == []
    assert wait(lambda: conn.open_now == 0)


def test_agent_routes_ondemand_commands_to_their_own_thread():
    """Agent.run_command: ondemand_* never waits behind a scan; the result goes back as the command result."""
    try:
        from cctvbridge.agent import Agent as RealAgent
    except ImportError:
        from bridge.cctvbridge.agent import Agent as RealAgent
    done = []
    fake = type("A", (), {})()
    fake._seen_cmds = set()
    fake.ondemand = type("O", (), {"handle": staticmethod(lambda kind, args: (True, {"status": "ok", "kind": kind}))})()
    fake._finish = lambda cid, ok, result: done.append((cid, ok, result))
    fake._pool = None                                                  # would fail if the pool were used
    fake._do_ondemand = lambda c: RealAgent._do_ondemand(fake, c)
    RealAgent.run_command(fake, {"id": 41, "kind": "ondemand_start", "args": {}})
    assert wait(lambda: done)
    assert done[0] == (41, True, {"status": "ok", "kind": "ondemand_start"})


# ---------------------------------------------------------------- 2.6.0: why the video step of a device test failed
try:
    from cctvbridge import devices as DV
except ImportError:
    from bridge.cctvbridge import devices as DV

URL = "rtsp://admin:S3cret!pw@111.111.111.242:554/Streaming/Channels/102"
FF_401 = ("[rtsp @ 0x5581] method DESCRIBE failed: 401 Unauthorized\n"
          "rtsp://admin:S3cret!pw@111.111.111.242:554/Streaming/Channels/102: Server returned 401 Unauthorized (authorization failed)")
FF_404 = "[rtsp @ 0x55] method DESCRIBE failed: 404 Not Found\nrtsp://admin:S3cret!pw@111.111.111.242:554/x: Server returned 404 Not Found"
FF_454 = "[rtsp @ 0x55] method SETUP failed: 454 Session Not Found"
FF_REFUSED = "[tcp @ 0x55] Connection to tcp://111.111.111.242:554?timeout=0 failed: Connection refused"
FF_TIMEOUT = "[tcp @ 0x55] Connection to tcp://111.111.111.242:554 failed: Connection timed out"
GENERIC = "the camera did not answer (address, port, login or RTSP turned off)"


def test_video_reason_from_ffmpeg_output():
    assert DV.video_reason(FF_401) == DV.LOGIN_TEXT
    assert DV.video_reason(FF_404) == DV.NOSTREAM_TEXT and DV.video_reason(FF_454) == DV.NOSTREAM_TEXT
    assert DV.video_reason(FF_REFUSED) is None and DV.video_reason(FF_TIMEOUT) is None
    assert DV.video_reason("", 401) == DV.LOGIN_TEXT and DV.video_reason("", 454) == DV.NOSTREAM_TEXT
    assert DV.video_reason("", 0) is None and DV.video_reason("", 200) is None


def test_explain_masks_credentials_and_asks_the_recorder_when_ffmpeg_says_nothing():
    d = DV.explain_video_failure(f"{GENERIC} - {FF_401.splitlines()[-1]}", URL, "admin", "S3cret!pw",
                                 describe=lambda *a: pytest.fail("not needed: FFmpeg said it"))
    assert d.startswith(DV.LOGIN_TEXT) and "S3cret" not in d and "***" in d
    # OpenCV path (Windows): no FFmpeg words -> one DESCRIBE with the login tells which
    asked = []
    d = DV.explain_video_failure(GENERIC, URL, "admin", "S3cret!pw", describe=lambda u, us, pw: asked.append(u) or 454)
    assert d.startswith(DV.NOSTREAM_TEXT) and GENERIC in d and len(asked) == 1
    d = DV.explain_video_failure(GENERIC, URL, "admin", "S3cret!pw", describe=lambda *a: 401)
    assert d.startswith(DV.LOGIN_TEXT)
    d = DV.explain_video_failure(f"{GENERIC} - {FF_REFUSED}", URL, "admin", "S3cret!pw", describe=lambda *a: 0)
    assert d == f"{GENERIC} - {FF_REFUSED}"                          # refused / timeout: as today
    d = DV.explain_video_failure("error S3cret!pw", "http://x/shot.jpg", "admin", "S3cret!pw",
                                 describe=lambda *a: pytest.fail("no RTSP probe for HTTP"))
    assert "S3cret" not in d
