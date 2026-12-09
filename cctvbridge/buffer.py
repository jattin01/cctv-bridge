"""Offline buffer: pictures the portal could not take are kept on disk and sent later, oldest first.

When the site's internet is down, or the portal is slow / restarting, a camera's sender writes its pictures here
(at `fps`, 1 a second by default) instead of losing them. After the portal answers again, the BacklogUploader sends
them in small batches to /api/bridge/v2/backfill/<camera>, oldest first, at a limited rate, and pauses whenever the
live pictures need the upload. The portal records + indexes them at their own time (never shown as live).

On disk (<home>/buffer):
    <camera_id>/<first_ms>.open           the chunk being written (one per camera)
    <camera_id>/<first_ms>_<n>.chunk      a closed chunk of n pictures, ready to send
A chunk is a run of records: 8-byte big-endian time in ms, 4-byte length, the JPEG. A chunk cut short by a crash or a
full disk is read up to its last whole record.

Limits (settings "buffer", see BUFFER_DEFAULTS): pictures older than max_hours and, above max_mb, the oldest chunks
are deleted; nothing is written while the disk has less than min_free_mb free (phones have little storage).
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import struct
import threading
import time
from pathlib import Path

log = logging.getLogger("cctv-bridge")
REC = struct.Struct(">QI")
MAX_JPEG = 4_000_000
BUFFER_DEFAULTS = {"enabled": True, "fps": 1.0, "max_mb": 500, "max_hours": 2.0, "min_free_mb": 300,
                   "upload_kbps": 1500, "chunk_sec": 20, "chunk_frames": 30}
_CHUNK = re.compile(r"^(\d{10,16})_(\d{1,6})\.chunk$")
_OPEN = re.compile(r"^(\d{10,16})\.open$")
_SAFE_CAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


def buffer_settings(settings: dict | None) -> dict:
    """The "buffer" part of the bridge settings with defaults and safe limits (the portal checks them too)."""
    raw = dict((settings or {}).get("buffer") or {})
    out = dict(BUFFER_DEFAULTS)
    for k, v in raw.items():
        if k in out:
            out[k] = v
    try:
        out["enabled"] = bool(out["enabled"])
        out["fps"] = max(0.1, min(float(out["fps"]), 5.0))
        out["max_mb"] = max(20, min(int(out["max_mb"]), 50_000))
        out["max_hours"] = max(0.1, min(float(out["max_hours"]), 72.0))
        out["min_free_mb"] = max(50, min(int(out["min_free_mb"]), 100_000))
        out["upload_kbps"] = max(64, min(int(out["upload_kbps"]), 100_000))
        out["chunk_sec"] = max(5, min(int(out["chunk_sec"]), 120))
        out["chunk_frames"] = max(5, min(int(out["chunk_frames"]), 120))
    except (TypeError, ValueError):
        out = dict(BUFFER_DEFAULTS)
    return out


def read_chunk(path: Path) -> list[tuple[float, bytes]]:
    """[(unix time, jpeg)] of a chunk; a damaged tail (crash while writing) is left out."""
    out: list[tuple[float, bytes]] = []
    try:
        data = path.read_bytes()
    except OSError:
        return out
    i, n = 0, len(data)
    while i + REC.size <= n:
        ms, ln = REC.unpack_from(data, i)
        j = i + REC.size
        if ln <= 0 or ln > MAX_JPEG or j + ln > n:
            break
        jpeg = data[j:j + ln]
        if jpeg[:2] == b"\xff\xd8":
            out.append((ms / 1000.0, jpeg))
        i = j + ln
    return out


class _Open:
    __slots__ = ("path", "f", "first", "last", "n", "size")

    def __init__(self, path: Path, f, first: float) -> None:
        self.path, self.f, self.first, self.last, self.n, self.size = path, f, first, first, 0, 0


class OfflineBuffer:
    def __init__(self, root: Path, settings: dict | None = None) -> None:
        self.root = Path(root)
        self.cfg = buffer_settings(settings)
        self._lock = threading.RLock()
        self._open: dict[str, _Open] = {}
        self._ready: dict[str, list[tuple[float, Path, int, int]]] = {}    # camera -> [(first, path, frames, bytes)]
        self._bytes = 0
        self._last_add: dict[str, float] = {}
        self._last_ts: dict[str, float] = {}           # newest picture kept per camera (older ones are refused)
        self._free_at, self._free_mb = 0.0, None
        self.added = self.sent = self.dropped = self.skipped_disk = 0
        self.root.mkdir(parents=True, exist_ok=True)
        self._load()

    # ------------------------------------------------------------ setup
    def configure(self, settings: dict | None) -> None:
        self.cfg = buffer_settings(settings)

    def _load(self) -> None:
        """Chunks left from the last run (also an .open one from a crash: closed now)."""
        for cam_dir in sorted(p for p in self.root.iterdir() if p.is_dir()):
            cam = cam_dir.name
            for p in cam_dir.iterdir():
                m = _OPEN.match(p.name)
                if m:
                    recs = read_chunk(p)
                    if not recs:
                        p.unlink(missing_ok=True)
                        continue
                    dst = cam_dir / f"{m.group(1)}_{len(recs)}.chunk"
                    try:
                        os.replace(p, dst)
                    except OSError:
                        continue
                    p = dst
                m = _CHUNK.match(p.name)
                if m:
                    size = p.stat().st_size
                    self._ready.setdefault(cam, []).append((int(m.group(1)) / 1000.0, p, int(m.group(2)), size))
                    self._bytes += size
            self._ready.get(cam, []).sort()
        if self._bytes:
            n = sum(c[2] for v in self._ready.values() for c in v)
            log.warning("Offline buffer: %d picture(s) (%.1f MB) from before still to send", n, self._bytes / 1e6)

    # ------------------------------------------------------------ writing
    def wants(self, camera_id: str, now: float | None = None) -> bool:
        """True when a picture of this camera is due for the buffer (it keeps `fps` pictures a second)."""
        if not self.cfg["enabled"] or not _SAFE_CAM.match(camera_id or ""):
            return False
        now = time.time() if now is None else now
        return now - self._last_add.get(camera_id, 0.0) >= 0.95 / self.cfg["fps"]

    def disk_free_mb(self) -> float | None:
        now = time.time()
        if now - self._free_at > 30:
            self._free_at = now
            try:
                self._free_mb = shutil.disk_usage(str(self.root)).free / 1e6
            except OSError:
                self._free_mb = None
        return self._free_mb

    def add(self, camera_id: str, ts: float, jpeg: bytes) -> bool:
        """Keep one picture taken at unix time ts. False = not kept (off, disk full, bad picture)."""
        if not self.cfg["enabled"] or not _SAFE_CAM.match(camera_id or "") or not jpeg or len(jpeg) > MAX_JPEG:
            return False
        free = self.disk_free_mb()
        if free is not None and free < self.cfg["min_free_mb"]:
            self.skipped_disk += 1
            self.trim()
            return False
        with self._lock:
            if ts <= self._last_ts.get(camera_id, 0.0):
                return False                           # older than one already kept: the queue stays in time order
            self._last_add[camera_id] = time.time()
            o = self._open.get(camera_id)
            if o is not None and (ts - o.first >= self.cfg["chunk_sec"] or o.n >= self.cfg["chunk_frames"]):
                self._seal(camera_id)
                o = None
            if o is None:
                d = self.root / camera_id
                d.mkdir(parents=True, exist_ok=True)
                path = d / f"{int(ts * 1000)}.open"
                while path.exists():
                    ts += 0.001
                    path = d / f"{int(ts * 1000)}.open"
                o = self._open[camera_id] = _Open(path, open(path, "ab"), ts)
            try:
                o.f.write(REC.pack(int(ts * 1000), len(jpeg)) + jpeg)
                o.f.flush()
            except OSError as e:
                log.warning("Offline buffer: could not write (%s)", e)
                self._seal(camera_id)
                return False
            o.n += 1
            o.last = self._last_ts[camera_id] = ts
            o.size += REC.size + len(jpeg)
            self._bytes += REC.size + len(jpeg)
            self.added += 1
        if self.added % 20 == 1:
            self.trim()
        return True

    def _seal(self, camera_id: str) -> None:
        o = self._open.pop(camera_id, None)
        if o is None:
            return
        try:
            o.f.close()
        except OSError:
            pass
        if o.n == 0:
            o.path.unlink(missing_ok=True)
            return
        dst = o.path.with_name(f"{int(o.first * 1000)}_{o.n}.chunk")
        try:
            os.replace(o.path, dst)
        except OSError:
            return
        lst = self._ready.setdefault(camera_id, [])
        lst.append((o.first, dst, o.n, o.size))
        lst.sort()

    def seal_idle(self, idle_sec: float = 3.0) -> None:
        """Close chunks nobody wrote to lately (camera live again): they can be sent."""
        now = time.time()
        with self._lock:
            for cam in [c for c, o in self._open.items() if now - self._last_add.get(c, 0) > idle_sec
                        or now - o.first > self.cfg["chunk_sec"] * 3]:
                self._seal(cam)

    # ------------------------------------------------------------ limits
    def trim(self) -> int:
        """Delete pictures older than max_hours, then the oldest chunks while above max_mb. Returns pictures deleted."""
        cut = time.time() - self.cfg["max_hours"] * 3600
        cap = self.cfg["max_mb"] * 1_000_000
        gone = 0
        with self._lock:
            while True:
                old = self._oldest_ready()
                if old is None:
                    break
                cam, (first, path, n, size) = old
                if first >= cut and self._bytes <= cap:
                    break
                self._remove(cam, 0)
                gone += n
            if self._bytes > cap:                         # only open chunks left: start them again
                for cam in list(self._open):
                    o = self._open.pop(cam)
                    try:
                        o.f.close()
                    except OSError:
                        pass
                    o.path.unlink(missing_ok=True)
                    self._bytes -= o.size
                    gone += o.n
        if gone:
            self.dropped += gone
            log.warning("Offline buffer full or too old: %d oldest picture(s) deleted (kept %.0f MB / %.1f h)",
                        gone, self.cfg["max_mb"], self.cfg["max_hours"])
        return gone

    def _oldest_ready(self):
        best = None
        for cam, lst in self._ready.items():
            if lst and (best is None or lst[0][0] < best[1][0]):
                best = (cam, lst[0])
        return best

    def _remove(self, cam: str, idx: int) -> None:
        first, path, n, size = self._ready[cam].pop(idx)
        if not self._ready[cam]:
            del self._ready[cam]
        path.unlink(missing_ok=True)
        self._bytes -= size

    # ------------------------------------------------------------ sending
    def next_chunk(self) -> tuple[str, Path, int] | None:
        """(camera_id, path, pictures) of the oldest closed chunk, or None."""
        with self._lock:
            old = self._oldest_ready()
            return None if old is None else (old[0], old[1][1], old[1][2])

    def done(self, camera_id: str, path: Path, sent: bool = True) -> None:
        """The chunk was taken by the portal (sent=True) or is useless (camera deleted ...): delete it."""
        with self._lock:
            lst = self._ready.get(camera_id) or []
            for i, c in enumerate(lst):
                if c[1] == path:
                    if sent:
                        self.sent += c[2]
                    else:
                        self.dropped += c[2]
                    self._remove(camera_id, i)
                    return

    def stats(self) -> dict:
        with self._lock:
            frames = sum(c[2] for v in self._ready.values() for c in v) + sum(o.n for o in self._open.values())
            firsts = [v[0][0] for v in self._ready.values() if v] + [o.first for o in self._open.values()]
            per_cam = {cam: sum(c[2] for c in v) for cam, v in self._ready.items()}
            for cam, o in self._open.items():
                per_cam[cam] = per_cam.get(cam, 0) + o.n
        oldest = min(firsts) if firsts else None
        return {"frames": frames, "mb": round(self._bytes / 1e6, 1),
                "oldest_sec": round(time.time() - oldest) if oldest else 0,
                "sent": self.sent, "dropped": self.dropped, "per_camera": per_cam}

    def close(self) -> None:
        with self._lock:
            for cam in list(self._open):
                self._seal(cam)


def pack(records: list[tuple[float, bytes]]) -> bytes:
    """Body of one backfill request (same records as a chunk)."""
    return b"".join(REC.pack(int(ts * 1000), len(j)) + j for ts, j in records)


class BacklogUploader:
    """One thread: sends the oldest buffered chunk, then waits so the average stays under upload_kbps. It waits
    while a camera cannot reach the portal and while live pictures are slow (the live view always goes first)."""

    def __init__(self, buffer: OfflineBuffer, portal_fn, live_busy_fn) -> None:
        self.buf, self.portal_fn, self.live_busy_fn = buffer, portal_fn, live_busy_fn
        self._stop = threading.Event()
        self.state, self.last_error = "idle", ""
        self.rate_kbps = 0.0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True, name="backlog")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        import requests
        fails = 0
        while not self._stop.is_set():
            self.buf.seal_idle()
            item = self.buf.next_chunk()
            portal = self.portal_fn()
            if item is None or portal is None:
                self.state = "idle"
                self._stop.wait(2.0)
                continue
            busy = self.live_busy_fn()
            if busy:
                self.state = f"waiting ({busy})"
                self._stop.wait(2.0)
                continue
            cam, path, n = item
            recs = read_chunk(path)
            if not recs:
                self.buf.done(cam, path, sent=False)
                continue
            body = pack(recs)
            t0 = time.time()
            self.state = "sending"
            try:
                r = portal.backfill(cam, body)
            except requests.RequestException as e:
                fails += 1
                self.state, self.last_error = "waiting (portal not reachable)", type(e).__name__
                self._stop.wait(min(60.0, 5.0 * fails))
                continue
            if r.status_code == 200:
                fails = 0
                self.buf.done(cam, path, sent=True)
                dt = max(0.05, time.time() - t0)
                self.rate_kbps = round(len(body) * 8 / 1000 / dt)
                # stay under the limit on average: a 150 kB chunk at 1500 kbit/s = 0.8 s per chunk
                self._stop.wait(max(0.0, len(body) * 8 / 1000 / self.buf.cfg["upload_kbps"] - dt))
            elif r.status_code in (404, 409, 410, 413, 422):     # camera gone / off, picture refused: never retried
                self.buf.done(cam, path, sent=False)
                self.last_error = f"HTTP {r.status_code}"
                log.warning("Backlog of %s refused by the portal (HTTP %s) - %d picture(s) deleted", cam, r.status_code, n)
            else:                                                 # 429 / 5xx: the portal is busy, later
                fails += 1
                self.state, self.last_error = f"waiting (HTTP {r.status_code})", f"HTTP {r.status_code}"
                try:
                    wait = float(r.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                self._stop.wait(max(wait, min(60.0, 5.0 * fails)))
