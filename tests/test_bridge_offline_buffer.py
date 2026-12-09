"""Bridge offline buffer: pictures kept on disk while the portal is away, limits, crash recovery, and an outage
simulated against a small local fake portal (real HTTP, real requests): the backlog is uploaded oldest first after
the portal is back, never through the live picture path, and live pictures go on while it is sent."""
import http.server
import struct
import threading
import time

import pytest

try:                                   # public bridge repository (cctvbridge at the top) / portal repository
    from cctvbridge import buffer as B, camera as C
    from cctvbridge.api import Portal
except ImportError:
    from bridge.cctvbridge import buffer as B, camera as C
    from bridge.cctvbridge.api import Portal


def jpeg(i: int) -> bytes:
    return b"\xff\xd8" + i.to_bytes(4, "big") + b"\x00" * 200 + b"\xff\xd9"


def num(j: bytes) -> int:
    return int.from_bytes(j[2:6], "big")


# ---------------------------------------------------------------- the disk queue
def test_buffer_keeps_pictures_in_order_and_survives_a_crash(tmp_path):
    b = B.OfflineBuffer(tmp_path, {"buffer": {"chunk_frames": 5}})
    t0 = time.time() - 60
    for i in range(12):
        assert b.add("CAM-1", t0 + i, jpeg(i))
    b.add("CAM-2", t0 - 5, jpeg(100))                 # older picture of another camera
    b.seal_idle(idle_sec=-1)
    st = b.stats()
    assert st["frames"] == 13 and st["per_camera"] == {"CAM-1": 12, "CAM-2": 1}
    cam, path, n = b.next_chunk()
    assert cam == "CAM-2" and n == 1                  # oldest first, across cameras
    b.done(cam, path)
    seen = []
    while (item := b.next_chunk()) is not None:
        recs = B.read_chunk(item[1])
        assert len(recs) == item[2]
        seen += [num(j) for _, j in recs]
        b.done(item[0], item[1])
    assert seen == list(range(12))
    assert b.stats()["frames"] == 0 and b.stats()["sent"] == 13

    # crash while writing: an .open chunk with half a record at the end is read up to its last whole picture
    b2 = B.OfflineBuffer(tmp_path)
    b2.add("CAM-3", t0, jpeg(1))
    b2.add("CAM-3", t0 + 1, jpeg(2))
    o = b2._open["CAM-3"]
    o.f.write(struct.pack(">QI", int((t0 + 2) * 1000), 5000) + b"\xff\xd8partial")
    o.f.flush()
    b3 = B.OfflineBuffer(tmp_path)                    # next start
    cam, path, n = b3.next_chunk()
    assert cam == "CAM-3" and n == 2 and [num(j) for _, j in B.read_chunk(path)] == [1, 2]


def test_buffer_limits_size_age_and_rate(tmp_path):
    b = B.OfflineBuffer(tmp_path, {"buffer": {"chunk_frames": 5, "fps": 1}})
    b.cfg["max_mb"] = 0.005                           # ~5 kB: about 23 pictures of 214 bytes
    now = time.time()
    for i in range(60):
        b.add("CAM-1", now - 60 + i, jpeg(i))
    b.seal_idle(idle_sec=-1)
    b.trim()
    st = b.stats()
    assert st["mb"] * 1e6 <= 5000 and st["dropped"] > 0
    first = B.read_chunk(b.next_chunk()[1])[0][1]
    assert num(first) > 0                             # the OLDEST pictures were deleted
    # age limit
    b.cfg["max_mb"], b.cfg["max_hours"] = 100, 0.005  # 18 s
    b.trim()
    assert all(ts > time.time() - 19 for v in b._ready.values() for c in v for ts in [c[0]])
    # rate: 1 picture a second per camera
    assert b.wants("CAM-9", now) and b.add("CAM-9", now, jpeg(1))
    assert not b.wants("CAM-9", time.time() + 0.3) and b.wants("CAM-9", time.time() + 1.0)
    assert not b.wants("../etc", now)                 # camera id becomes a folder name: checked
    # switched off / disk almost full: nothing written
    off = B.OfflineBuffer(tmp_path / "off", {"buffer": {"enabled": False}})
    assert not off.add("CAM-1", now, jpeg(1))
    full = B.OfflineBuffer(tmp_path / "full")
    full._free_at, full._free_mb = time.time(), 10.0
    assert not full.add("CAM-1", now, jpeg(1)) and full.skipped_disk == 1


def test_settings_are_clamped():
    s = B.buffer_settings({"buffer": {"fps": 99, "max_mb": 1, "max_hours": 1000, "bogus": 1}})
    assert s["fps"] == 5.0 and s["max_mb"] == 20 and s["max_hours"] == 72.0 and "bogus" not in s
    assert B.buffer_settings({"buffer": {"fps": "x"}}) == B.BUFFER_DEFAULTS


# ---------------------------------------------------------------- outage simulation against a fake portal
class FakePortal(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.mode = "up"                    # up | 503 | drop (connection closed without an answer)
        self.live: list[tuple[float, int]] = []          # (arrival, picture number) on the live path
        self.backfill: list[tuple[float, int, float]] = []   # (arrival, picture number, picture time)
        self.lock = threading.Lock()

    def handle_error(self, request, client_address):
        pass                                # "drop" mode closes connections on purpose


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        srv: FakePortal = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if srv.mode == "drop":
            self.close_connection = True
            self.connection.shutdown(2)
            return
        if srv.mode == "503":
            return self._answer(503, b'{"detail":"restarting"}')
        if srv.mode == "slow" and self.path.startswith("/api/bridge/push/"):
            time.sleep(3.0)                 # answers, but late (a congested uplink)
        now = time.time()
        with srv.lock:
            if self.path.startswith("/api/bridge/push/"):
                srv.live.append((now, num(body)))
            elif self.path.startswith("/api/bridge/v2/backfill/"):
                i = 0
                while i < len(body):
                    ms, ln = struct.unpack_from(">QI", body, i)
                    srv.backfill.append((now, num(body[i + 12:i + 12 + ln]), ms / 1000))
                    i += 12 + ln
            else:
                return self._answer(404, b'{"detail":"no"}')
        self._answer(200, b'{"ok":true}')

    def _answer(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class CountingSource:
    """A camera that gives picture 0, 1, 2, ... 20 times a second; remembers when each one was made."""

    def __init__(self):
        self.made: dict[int, float] = {}

    def handles(self, source):
        return True

    def frames(self, source, opts, stop):
        i = 0
        while not stop.is_set():
            self.made[i] = time.time()
            yield jpeg(i)
            i += 1
            time.sleep(0.05)


class Registry:
    def __init__(self, src):
        self.src = src

    def for_source(self, source):
        return self.src


def _wait(cond, sec):
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("outage", ["503", "drop"])
def test_outage_backlog_is_sent_oldest_first_after_reconnect(tmp_path, monkeypatch, outage):
    monkeypatch.setattr(C, "PROBE_SEC", 0.5)
    srv = FakePortal()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    portal = Portal(f"http://127.0.0.1:{srv.server_address[1]}", "cbv2_test")
    buf = B.OfflineBuffer(tmp_path, {"buffer": {"fps": 5, "chunk_sec": 5, "chunk_frames": 4, "upload_kbps": 20000}})
    src = CountingSource()
    w = C.CameraWorker("dev:1:1", "Gate", "dvr", "rtsp://x/1", Registry(src), portal,
                       {"fps": 5, "retry": {"initial_sec": 1, "max_sec": 2}}, buffer=buf)
    w.camera_id = "CAM-1"
    up = B.BacklogUploader(buf, lambda: portal, lambda: "portal not reachable" if w.degraded() else "")
    w.start()
    up.start()
    try:
        assert _wait(lambda: len(srv.live) >= 5, 5), "live pictures never arrived"
        srv.mode = outage
        t_down = time.time()
        assert _wait(lambda: w.offline_since > 0, 5), "the camera did not notice the portal is away"
        time.sleep(2.0)
        assert buf.stats()["frames"] >= 5 and srv.backfill == []      # kept on disk, nothing sent meanwhile
        t_up = time.time()
        srv.mode = "up"
        assert _wait(lambda: w.offline_since == 0, 5), "the camera did not come back"
        assert _wait(lambda: buf.stats()["frames"] == 0 and srv.backfill, 15), "backlog not sent"
        time.sleep(0.5)
    finally:
        w.stop()
        up.stop()
        srv.shutdown()
    nums = [n for _, n, _ in srv.backfill]
    times = [t for _, _, t in srv.backfill]
    assert nums == sorted(nums) and len(nums) >= 5                      # oldest first, no repeats
    assert all(t_down - 1 <= t <= t_up + 1 for t in times)              # pictures of the outage, at their own time
    assert all(abs(src.made[n] - t) < 0.2 for n, t in zip(nums, times))
    live = {n for _, n in srv.live}
    assert not live & set(nums)                                         # backlog never went through the live path
    after = [a for a, _ in srv.live if a > t_up]
    assert after and min(after) <= min(a for a, _, _ in srv.backfill) + 0.5   # live first, not starved
    assert w.kept == len(nums)


def test_uploader_waits_while_live_is_in_trouble(tmp_path):
    buf = B.OfflineBuffer(tmp_path, {"buffer": {"chunk_frames": 5}})
    for i in range(10):
        buf.add("CAM-1", time.time() - 10 + i, jpeg(i))
    buf.seal_idle(idle_sec=-1)
    sent = []

    class P:
        def backfill(self, cam, body):
            sent.append(cam)

            class R:
                status_code = 200
                headers = {}
            return R()
    busy = {"v": "live pictures slow"}
    up = B.BacklogUploader(buf, lambda: P(), lambda: busy["v"])
    up.start()
    try:
        time.sleep(0.6)
        assert sent == [] and up.state.startswith("waiting")
        busy["v"] = ""
        assert _wait(lambda: len(sent) == 2, 5)
    finally:
        up.stop()


def test_slow_portal_keeps_pictures_without_sending_any_twice(tmp_path):
    srv = FakePortal()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    portal = Portal(f"http://127.0.0.1:{srv.server_address[1]}", "cbv2_test")
    buf = B.OfflineBuffer(tmp_path, {"buffer": {"fps": 5, "chunk_frames": 5, "upload_kbps": 20000}})
    w = C.CameraWorker("dev:1:2", "Yard", "dvr", "rtsp://x/2", Registry(CountingSource()), portal, {"fps": 5}, buffer=buf)
    w.camera_id = "CAM-2"
    up = B.BacklogUploader(buf, lambda: portal, lambda: "busy" if w.degraded() else "")
    w.start()
    up.start()
    try:
        assert _wait(lambda: len(srv.live) >= 3, 5)
        srv.mode = "slow"
        time.sleep(7.0)                                   # two pictures stuck ~3 s each
        assert w.kept >= 2 and w.offline_since == 0      # slow is not "offline": live goes on
        srv.mode = "up"
        assert _wait(lambda: buf.stats()["frames"] == 0 and srv.backfill, 15)
        time.sleep(0.5)
    finally:
        w.stop()
        up.stop()
        srv.shutdown()
    assert not {n for _, n in srv.live} & {n for _, n, _ in srv.backfill}
