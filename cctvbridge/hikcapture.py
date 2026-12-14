"""Snapshot capture for Hikvision recorders + the login guard every recorder channel goes through (bridge 2.6.2).

Snapshot mode
-------------
Reading a recorder channel over RTSP means decoding a continuous video stream just to keep one picture a second.
On a small laptop with 26 channels that alone fills the CPU. A Hikvision recorder can instead hand out one JPEG per
request over its web port:

    GET http://<host>:<http_port>/ISAPI/Streaming/channels/<ch>02/picture        (01 = main stream, 02 = sub)

with HTTP Digest login. Nothing is decoded on this computer unless the picture must be made smaller (same size
rules as video: settings height / aspect, camera.fit). Per device option `capture` (portal: device editor):

    rtsp      video stream as before (default for devices saved before 2.6.2)
    snapshot  JPEG pictures over HTTP
    auto      one snapshot of the first channel at start: a JPEG -> snapshot, otherwise RTSP (logged why)

Rate: the bridge's fps per camera, each channel at its own moment inside the second (spread, never all at once),
at most `snapshot_parallel` (default 4) requests to one recorder at the same time; a picture that cannot get a slot
in time is skipped, never queued. One HTTP session (kept-alive connections) per recorder.

Login guard (lockout safety)
----------------------------
Hikvision (and most recorders) lock the account after ~6 failed logins. Every channel of a device - snapshot or
RTSP, normal pictures, sharp view, stills - asks the device's LoginGuard first:

* until a login has worked once, only ONE channel may try (the others wait): a wrong password costs one failed
  login, not one per channel;
* a login refused (HTTP 401, HTTP 403 whose answer says the user is locked, RTSP 401 / FFmpeg "401 Unauthorized", or
  - for OpenCV's silent "could not open" - one RTSP DESCRIBE answered 401) stops EVERY request to that device at once
  (other 403 answers = "not supported / no right for this channel", that channel only); camera error "wrong username or
  password"; no retry until the password / username / address changes in the portal, or after LOCK_SEC (30 min,
  then 60, then 120): then exactly one channel tries once;
* any other failure (timeout, recorder busy) also falls back to "one channel tries at a time" until one works.

Passwords stay in memory on this machine; addresses in logs / heartbeats never contain them.
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from urllib.parse import unquote, urlsplit

from .connectors import SourceError

log = logging.getLogger("cctv-bridge")

LOCK_SEC = 1800.0                  # first lock after a refused login; doubles up to LOCK_MAX_SEC
LOCK_MAX_SEC = 7200.0
PROBE_MAX_SEC = 90.0               # a probing channel that never reports back loses its turn after this long
DESCRIBE_EVERY_SEC = 300.0         # OpenCV "could not open": at most one RTSP DESCRIBE check per device per 5 min
DEFAULT_PARALLEL, MAX_PARALLEL = 3, 4     # snapshot requests to one recorder at the same time
CONNECT_SLOTS = 2                  # login proven: new RTSP connections allowed at the same moment (mass reconnects)
PROBE_BACKOFF = (5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
NONCE_LOOP_SEC = 600.0             # a 2nd "remembered nonce refused" this soon after the last: fresh login each time
TEST_GAPS = (0.0, 600.0, 1800.0)   # connection tests with a stopped login: 1st at once, then after 10, then 30 min
MAX_JPEG = 6_000_000
FAILS_BEFORE_ERROR = 3             # snapshot: this many failures in a row = camera error + the reader's backoff
GOLDEN = 0.6180339887498949
LOGIN_TEXT = "wrong username or password - stopped so the recorder does not lock the account; change the password " \
             "in the portal (Devices) or wait {min} min"
REFUSED_TEXT = "the recorder refused the login (HTTP 403: account locked or no live-view permission) - stopped; " \
               "check the user on the recorder or wait {min} min"
CAPTURES = ("rtsp", "snapshot", "auto")
# where the picture is: ISAPI (all current firmware), then the older PSIA path; {id} = <channel>01 / <channel>02
PATHS = ("/ISAPI/Streaming/channels/{id}/picture", "/Streaming/channels/{id}/picture")
_LOCKED_RE = re.compile(r"userlocked|\blocked\b|<lockStatus>\s*lock", re.I)
NEXT_VARIANT = (400, 404, 405, 406, 501)    # (403 too: Hikvision's "Invalid Operation / notSupport")


class AuthLocked(SourceError):
    """Every request to this device is stopped (refused login). `wait` = seconds until the guard may allow a try."""

    def __init__(self, msg: str, wait: float = 30.0) -> None:
        super().__init__(msg)
        self.wait = wait


class Busy(Exception):
    """No request slot in time / another channel is checking the login first: this picture is skipped."""


class NotHere(SourceError):
    """The recorder has no snapshot for this channel / path (404, 400, not a JPEG)."""


def is_jpeg(data: bytes) -> bool:
    return isinstance(data, (bytes, bytearray)) and len(data) > 64 and data[:2] == b"\xff\xd8"


def cred_key(dev: dict, password: str) -> str:
    """Changes whenever anything that decides the login changes (kept in memory only, never logged or sent)."""
    raw = "|".join(str(x) for x in (dev.get("profile"), dev.get("host"), dev.get("rtsp_port"), dev.get("http_port"),
                                     dev.get("username"), password))
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


# ====================================================================== login guard
class LoginGuard:
    """One per device. state: "unknown" (one channel may try) | "ok" (all may; at most CONNECT_SLOTS new
    connections at the same moment) | "locked" (none may)."""

    def __init__(self, dev_id: int, name: str = "", quiet: bool = False) -> None:
        self.dev_id, self.name = dev_id, name or f"device {dev_id}"
        self.quiet = quiet                 # connection test: no "stopped for 30 min" log line
        self.state = "unknown"
        self.reason = ""
        self.locked_until = 0.0
        self.locks = 0                     # refused logins in a row (lock time doubles)
        self.refused = 0                   # refused logins seen in total (tests / heartbeat)
        self.last_test = 0.0               # connection tests while stopped are rate-limited (agent)
        self.tests = 0
        self._probe: str | None = None
        self._probe_at = 0.0
        self._next_probe = 0.0             # after failed checks: the next channel waits (5 s .. 60 s)
        self._probe_fails = 0
        self._connecting: dict[str, float] = {}     # state ok: connections not yet proven (who -> since)
        self._describe_at = 0.0
        self._lock = threading.Lock()

    @property
    def locked(self) -> bool:
        return self.state == "locked" and time.monotonic() < self.locked_until

    def lock_left(self) -> float:
        return max(0.0, self.locked_until - time.monotonic())

    def admit(self, who: str, connect: bool = True) -> tuple[bool, str, float]:
        """(may log in now, why not, seconds to wait before asking again). connect=False: one snapshot request
        (bounded by the device's request slots, not a long-lived connection)."""
        with self._lock:
            now = time.monotonic()
            if self.state == "locked":
                if now < self.locked_until:
                    return False, self.reason, min(30.0, self.locked_until - now)
                self.state = "unknown"             # lock time over: exactly one channel tries once
                self._probe, self._next_probe = None, 0.0
                log.warning("%s: trying the login once more after the pause", self.name, extra={"ship": True})
            if self.state == "ok":
                if not connect:
                    return True, "", 0.0
                for k in [k for k, t in self._connecting.items() if now - t > PROBE_MAX_SEC]:
                    del self._connecting[k]
                if who in self._connecting or len(self._connecting) < CONNECT_SLOTS:
                    self._connecting.setdefault(who, now)
                    return True, "", 0.0
                return False, "waiting: other channels are connecting to the recorder", 0.5
            if self._probe == who:
                return True, "", 0.0
            if self._probe is None or now - self._probe_at > PROBE_MAX_SEC:
                if now < self._next_probe:
                    return False, "waiting before the next login check", min(5.0, self._next_probe - now)
                self._probe, self._probe_at = who, now
                return True, "", 0.0
            return False, "waiting: another channel is checking the login to the recorder first", 1.0

    def success(self, who: str = "") -> None:
        with self._lock:
            self._connecting.pop(who, None)
            if self.state == "locked" and time.monotonic() < self.locked_until:
                return                             # a late answer from before the lock does not open it
            if self.state != "ok" and self.locks:
                log.warning("%s: login works again", self.name, extra={"ship": True})
            self.state, self.reason, self.locks = "ok", "", 0
            self._probe, self._next_probe, self._probe_fails = None, 0.0, 0

    def release(self, who: str) -> None:
        """Give the turn back without a verdict (the try never reached the recorder / the reader stopped)."""
        with self._lock:
            self._connecting.pop(who, None)
            if self._probe == who:
                self._probe = None

    def failed(self, who: str = "", no_picture: bool = True) -> None:
        """A try failed for another reason (timeout, busy, no such channel). Without a single picture: back to one
        channel at a time, and the next check waits a little longer each time (5 s .. 60 s)."""
        with self._lock:
            self._connecting.pop(who, None)
            if not no_picture:                     # a stream that worked and then ended: no verdict on the login
                if self._probe == who:
                    self._probe = None
                return
            if self.state == "ok":
                self.state = "unknown"
            if self.state == "unknown" and (self._probe in (None, who)):
                self._probe_fails += 1
                self._next_probe = time.monotonic() + PROBE_BACKOFF[min(self._probe_fails, len(PROBE_BACKOFF)) - 1]
            if self._probe == who:
                self._probe = None

    def recheck(self, who: str = "") -> None:
        """The recorder wants a fresh login (remembered nonce refused): one channel checks it, no extra wait."""
        with self._lock:
            self._connecting.pop(who, None)
            if self.state == "ok":
                self.state = "unknown"
            if self._probe == who:
                self._probe = None

    def auth_failed(self, who: str = "", status: int = 401) -> None:
        with self._lock:
            now = time.monotonic()
            self.refused += 1
            self._connecting.clear()
            if self.state == "locked" and now < self.locked_until:
                return                             # already stopped: no second count / log line
            wait = min(LOCK_MAX_SEC, LOCK_SEC * (2 ** min(self.locks, 3)))
            self.locks += 1
            self.state, self.locked_until, self._probe = "locked", now + wait, None
            self.reason = (REFUSED_TEXT if status == 403 else LOGIN_TEXT).format(min=round(wait / 60))
        if self.quiet:
            return
        log.error("%s: login refused (%s) - every request to this recorder stopped for %.0f min (no retries, so the "
                  "account is not locked)", self.name, status, wait / 60, extra={"ship": True})

    def unlock(self) -> None:
        """A connection test with exactly this login just worked (somebody fixed the password on the recorder)."""
        with self._lock:
            was = self.state == "locked"
            self.state, self.reason, self.locks, self.locked_until, self._probe = "ok", "", 0, 0.0, None
            self._connecting.clear()
            self._next_probe, self._probe_fails = 0.0, 0
        if was:
            log.warning("%s: connection test worked - pictures start again", self.name, extra={"ship": True})

    def may_describe(self) -> bool:
        """RTSP DESCRIBE check after OpenCV's silent 'could not open': always while the login is not proven (it is
        decisive and costs at most one login), at most once per DESCRIBE_EVERY_SEC while it is."""
        with self._lock:
            now = time.monotonic()
            if self.state == "locked":
                return False                       # already stopped: no further login of any kind
            if self.state != "ok":
                self._describe_at = now
                return True
            if now - self._describe_at < DESCRIBE_EVERY_SEC:
                return False
            self._describe_at = now
            return True

    def report(self) -> dict:
        return {"state": self.state, "lock_left_sec": round(self.lock_left()), "refused": self.refused}


def rtsp_login(url: str) -> tuple[str, str]:
    u = urlsplit(url)
    return unquote(u.username or ""), unquote(u.password or "")


def classify_rtsp_failure(guard: LoginGuard | None, who: str, msg: str, url: str, got_picture: bool,
                          describe=None) -> None:
    """After an RTSP reader failed: tell the guard whether it was a refused login."""
    if guard is None:
        return
    if url.lower().startswith("hik://"):           # snapshots: refused logins are handled where the 401 is seen
        guard.release(who)
        return
    from .devices import login_refused
    if login_refused(msg):
        guard.auth_failed(who, 401)
        return
    if not got_picture and url.lower().startswith(("rtsp://", "rtsps://")) and "did not answer" in (msg or "").lower() \
            and guard.may_describe():
        try:                                       # OpenCV says nothing about why: ask like a player would, once
            from . import channels
            user, pwd = rtsp_login(url)
            code = (describe or channels.describe)(url, user, pwd)
        except Exception:  # noqa: BLE001
            code = 0
        if code == 401:
            guard.auth_failed(who, code)
            return
    guard.failed(who, no_picture=not got_picture)


def _digest_class():
    """HTTP Digest login that never sends a wrong password twice: requests' own HTTPDigestAuth answers every 401 with
    one more try - with a remembered nonce that is a SECOND failed login per picture. Here a 401 to a request that
    already carried the login is final, unless the recorder says the nonce was only stale (stale=true)."""
    from requests.auth import HTTPDigestAuth

    class OneTryDigest(HTTPDigestAuth):
        fresh = False                              # True: never send a remembered nonce (always a new challenge)

        def __call__(self, r):
            if self.fresh:
                self.init_per_thread_state()
                self._thread_local.last_nonce = ""
            return super().__call__(r)

        def handle_401(self, r, **kwargs):
            hdr = (r.headers.get("www-authenticate") or "").lower().replace(" ", "").replace('"', "")
            if r.status_code == 401 and "Authorization" in (r.request.headers or {}) and "stale=true" not in hdr:
                self._thread_local.num_401_calls = 1
                return r
            return super().handle_401(r, **kwargs)
    return OneTryDigest


def _close(session) -> None:
    if session is not None:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


# ====================================================================== one recorder
class HikDevice:
    """Snapshot client of one Hikvision recorder (one HTTP session, a parallel-request cap, rate spreading)."""

    def __init__(self, dev_id: int, guard: LoginGuard) -> None:
        self.dev_id, self.guard = dev_id, guard
        self.name = guard.name
        self.capture = "rtsp"
        self.host, self.http_port, self.user, self.password = "", 80, "", ""
        self.parallel = DEFAULT_PARALLEL
        self.rtsp: dict[tuple[int, str], str] = {}          # (channel, stream) -> RTSP address (auto -> rtsp)
        self.first_channel = 1
        self.gen = 0                                        # +1 whenever the login / address changes
        self.key = ""
        self.mode: str | None = None                        # decided: "snapshot" | "rtsp"
        self.mode_why = ""
        self.variant: tuple[int, bool] | None = None        # (index in PATHS, use the main-stream id) that works
        self.size_query: dict[tuple[int, str], str] = {}    # (channel, stream) -> "?videoResolutionWidth=..&..Height=.."
        self._sem = threading.BoundedSemaphore(self.parallel)
        self._decide = threading.Lock()
        self._undecided = 0
        self._session = None
        self._basic = False
        self._fresh = False                                 # firmware refuses remembered nonces: challenge each time
        self._recheck_at = -1e9
        self._slots: dict[str, int] = {}
        self._lock = threading.Lock()
        self.stats = {"ok": 0, "failed": 0, "skipped": 0, "refused": 0, "ms": None}

    # ------------------------------------------------------------ config
    def configure(self, dev: dict, password: str, capture: str, rtsp: dict, key: str, first_channel: int,
                  guard: LoginGuard | None = None) -> None:
        """New settings; login, address and guard change together (an answer to an old login is never taken as a
        verdict on the new one: see `gen`)."""
        o = dev.get("options") or {}
        try:
            par = max(1, min(int(o.get("snapshot_parallel") or DEFAULT_PARALLEL), MAX_PARALLEL))
        except (TypeError, ValueError):
            par = DEFAULT_PARALLEL
        old = None
        with self._lock:
            changed = key != self.key or capture != self.capture
            if guard is not None:
                self.guard = guard
            self.name = self.guard.name = f"{dev.get('name') or 'recorder'} ({dev.get('host')})"
            self.host, self.http_port = str(dev.get("host") or ""), int(dev.get("http_port") or 80)
            self.user, self.password = str(dev.get("username") or ""), password
            self.rtsp, self.first_channel = dict(rtsp), first_channel
            if par != self.parallel:
                self.parallel, self._sem = par, threading.BoundedSemaphore(par)
            if changed:
                self.key, self.capture, self.gen = key, capture, self.gen + 1
                self.mode, self.mode_why, self.variant, self.size_query = None, "", None, {}
                self._undecided = 0
                self._basic = False
                old, self._session = self._session, None
        _close(old)

    def close(self) -> None:
        with self._lock:
            s, self._session = self._session, None
        _close(s)

    def _forget_login(self, session) -> None:
        """Drop the session (and with it every thread's remembered Digest nonce): the next try is a fresh challenge."""
        with self._lock:
            if self._session is session:
                self._session = None
        _close(session)

    # ------------------------------------------------------------ helpers
    def base(self) -> str:
        host = self.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"https://{host}" if self.http_port == 443 else f"http://{host}:{self.http_port}"

    def session(self):
        with self._lock:
            if self._session is None:
                import requests
                from requests.adapters import HTTPAdapter
                from requests.auth import HTTPBasicAuth
                s = requests.Session()
                ad = HTTPAdapter(pool_connections=1, pool_maxsize=MAX_PARALLEL, max_retries=0)
                s.mount("http://", ad)
                s.mount("https://", ad)
                if self._basic:
                    s.auth = HTTPBasicAuth(self.user, self.password)
                else:
                    s.auth = _digest_class()(self.user, self.password)
                    s.auth.fresh = self._fresh
                s.headers["User-Agent"] = "cctv-bridge"
                self._session = s
            return self._session

    def phase(self, who: str) -> float:
        """Where in each period this channel asks (0..1): spread evenly, whatever the number of channels."""
        with self._lock:
            if who not in self._slots:
                self._slots[who] = len(self._slots)
            return (self._slots[who] * GOLDEN) % 1.0

    def path(self, channel: int, stream: str, variant: tuple[int, bool]) -> str:
        i, main = variant
        sid = channel * 100 + (1 if main or stream == "main" else 2)
        return PATHS[i].format(id=sid)

    def variants(self, stream: str) -> list[tuple[int, bool]]:
        if self.variant is not None:
            return [self.variant]
        out = [(0, False)]
        if stream != "main":
            out.append((0, True))              # firmware without sub-stream pictures: main-stream id
        out.append((1, False))
        return out

    # ------------------------------------------------------------ one picture
    def _get(self, url: str, timeout: tuple[float, float], guard: LoginGuard, gen: int, who: str):
        """GET with the recorder's login. A refused login stops the device (raises AuthLocked); never retried."""
        import requests
        s = self.session()
        try:
            r = s.get(url, timeout=timeout, allow_redirects=False)
        except requests.RequestException as e:
            raise SourceError(f"recorder not reachable on its web port ({type(e).__name__})") from None
        if gen != self.gen:                        # login / address changed while this was on its way: no verdict
            raise Busy("recorder settings changed - asking again")
        if r.status_code == 401:
            sent = "Authorization" in (r.request.headers or {})
            hdr = (r.headers.get("WWW-Authenticate") or "").lower()
            if not sent and "basic" in hdr and "digest" not in hdr and not self._basic:
                with self._lock:                   # the recorder only offers Basic login: no login was tried yet
                    self._basic = True
                self._forget_login(s)
                return self._get(url, timeout, guard, gen, who)
            if not sent:                           # no login could even be sent (unknown scheme): not a failed login
                raise NotHere(f"the recorder asks for an unsupported login type ({hdr.split(' ')[0] or 'none'})")
            self._forget_login(s)
            if not r.history and not self._basic and not self._fresh:
                # refused with a REMEMBERED nonce (no fresh challenge in this request): after a recorder restart some
                # firmware answers 401 without stale=true. No verdict yet: one channel tries again with a fresh
                # challenge; only a 401 to that locks.
                now = time.monotonic()
                if now - self._recheck_at < NONCE_LOOP_SEC:
                    # again: this firmware refuses remembered nonces without saying stale=true -> from now on every
                    # request gets a fresh challenge (one extra round trip, no remembered nonce, no failed logins)
                    self._fresh = True
                    log.warning("%s: recorder refuses remembered logins - asking for a fresh login each time",
                                self.name, extra={"ship": True})
                self._recheck_at = now
                guard.recheck(who)
                raise Busy("recorder asked for a new login - checking it once")
            self.stats["refused"] += 1
            guard.auth_failed(who, 401)
            raise AuthLocked(guard.reason or "wrong username or password", guard.lock_left())
        if r.status_code == 403 and _LOCKED_RE.search((r.text or "")[:4000]):
            self.stats["refused"] += 1             # the recorder says the user IS locked: stop like a refused login
            self._forget_login(s)
            guard.auth_failed(who, 403)
            raise AuthLocked(guard.reason, guard.lock_left())
        return r

    def snapshot(self, channel: int, stream: str, who: str, timeout: tuple[float, float], slot_wait: float,
                 height: int = 0, aspect: str = "auto") -> bytes:
        """One JPEG of a channel. Raises Busy (skip this picture), AuthLocked, NotHere, SourceError."""
        with self._lock:
            guard, gen, sem = self.guard, self.gen, self._sem
        ok, why, _ = guard.admit(who, connect=False)
        if not ok:
            if guard.locked:
                raise AuthLocked(why, guard.lock_left())
            raise Busy(why)
        if not sem.acquire(timeout=max(0.0, slot_wait)):
            guard.release(who)                     # gives the probe turn back if it was ours
            self.stats["skipped"] += 1
            raise Busy("recorder busy (all request slots in use)")
        try:
            if guard.locked:                       # stopped while waiting for the slot
                raise AuthLocked(guard.reason, guard.lock_left())
            last: Exception | None = None
            for v in self.variants(stream):
                t0 = time.monotonic()
                try:
                    r = self._get(self.base() + self.path(channel, stream, v) + self.size_query.get((channel, stream), ""),
                                  timeout, guard, gen, who)
                except (AuthLocked, Busy):
                    raise
                except SourceError:
                    guard.release(who)             # network trouble is no login problem (no slow-down for all)
                    self.stats["failed"] += 1
                    raise
                data = r.content if len(r.content) <= MAX_JPEG else b""
                if r.status_code == 200 and is_jpeg(data):
                    ms = (time.monotonic() - t0) * 1000
                    self.stats["ok"] += 1
                    self.stats["ms"] = round(ms if self.stats["ms"] is None else self.stats["ms"] + 0.2 * (ms - self.stats["ms"]))
                    guard.success(who)             # a picture: the login works (or the recorder needs none)
                    if self.variant is None:
                        self.variant = v
                        if v != (0, False):
                            log.info("%s: snapshots from %s", self.name, PATHS[v[0]].format(id="<ch>0" + ("1" if v[1] else "2")))
                    if (channel, stream) not in self.size_query and height:
                        data = self._check_size(data, channel, stream, v, timeout, height, aspect, guard, gen, who) or data
                    return data
                if "Authorization" in (r.request.headers or {}):
                    guard.success(who)             # the login worked (an answer to it that is not 401)
                if r.status_code in NEXT_VARIANT or r.status_code == 403 or (r.status_code == 200 and not is_jpeg(data)):
                    what = "refused (HTTP 403: not supported, or no live-view right for this channel)" \
                        if r.status_code == 403 else f"HTTP {r.status_code}{', not a picture' if r.status_code == 200 else ''}"
                    last = NotHere(f"no snapshot for channel {channel} ({what})")
                    continue
                self.stats["failed"] += 1
                raise SourceError(f"recorder answered HTTP {r.status_code} to the snapshot")
            self.stats["failed"] += 1
            raise last or NotHere(f"no snapshot for channel {channel}")
        finally:
            sem.release()

    def _check_size(self, data: bytes, channel: int, stream: str, v, timeout, height: int, aspect: str,
                    guard: LoginGuard, gen: int, who: str) -> bytes | None:
        """Once per channel: the recorder's picture larger than the wanted size? Ask for that size in the request
        (videoResolutionWidth / Height, supported by most firmware) so nothing has to be resized here."""
        from .camera import fit_size
        from .stills import jpeg_size
        self.size_query[(channel, stream)] = ""
        sz = jpeg_size(data)
        if not sz:
            return None
        tw, th = fit_size(sz[0], sz[1], height, aspect)
        if (tw, th) == sz or th >= sz[1]:
            return None
        q = f"?videoResolutionWidth={tw}&videoResolutionHeight={th}"
        try:
            r = self._get(self.base() + self.path(channel, stream, v) + q, timeout, guard, gen, who)
        except AuthLocked:
            raise
        except (SourceError, Busy):
            return None
        if r.status_code == 200 and is_jpeg(r.content) and jpeg_size(r.content) == (tw, th):
            self.size_query[(channel, stream)] = q
            log.info("%s: channel %d snapshots asked at %dx%d (recorder sends %dx%d)", self.name, channel, tw, th, sz[0], sz[1])
            return r.content
        return None

    # ------------------------------------------------------------ auto
    def decide(self, timeout: tuple[float, float], stream: str, who: str = "") -> str:
        """'snapshot' or 'rtsp' for this device (capture=auto: one snapshot of the first channel, once)."""
        if self.capture == "snapshot":
            return "snapshot"
        if self.capture != "auto":
            return "rtsp"
        if self.mode:
            return self.mode
        with self._decide:
            if self.mode:
                return self.mode
            gen = self.gen
            try:
                self.snapshot(self.first_channel, stream, who or f"auto:{self.dev_id}", timeout, slot_wait=timeout[1])
                mode, why = "snapshot", "the recorder gives JPEG snapshots"
            except AuthLocked:
                raise
            except Busy:
                raise
            except NotHere as e:
                mode, why = "rtsp", str(e)
            except SourceError as e:
                self._undecided += 1               # web port not reachable: maybe a blip - ask again (3 tries)
                if self._undecided < 3:
                    raise
                mode, why = "rtsp", str(e)
            if gen == self.gen:
                self.mode, self.mode_why = mode, why
            log.warning("%s: capture auto -> %s (%s)", self.name, "snapshot" if mode == "snapshot" else "RTSP video",
                        why, extra={"ship": True})
            return mode


# ====================================================================== all recorders of this bridge
class HikHub:
    def __init__(self) -> None:
        self.guards: dict[int, LoginGuard] = {}
        self.keys: dict[int, str] = {}
        self.devices: dict[int, HikDevice] = {}
        self._lock = threading.Lock()

    def guard(self, dev_id: int, key: str, name: str = "") -> LoginGuard:
        """The device's guard; a new one (state unknown, no lock) when the login / address changed."""
        with self._lock:
            g = self.guards.get(dev_id)
            if g is None or self.keys.get(dev_id) != key:
                if g is not None and g.locked:
                    log.warning("%s: login details changed in the portal - trying again", g.name, extra={"ship": True})
                g = self.guards[dev_id] = LoginGuard(dev_id, name)
                self.keys[dev_id] = key
            return g

    def test_passed(self, dev_id: int, key: str) -> None:
        """Connection test worked with the device's current login: lift a stop at once (no 30 min wait)."""
        with self._lock:
            g = self.guards.get(dev_id) if self.keys.get(dev_id) == key else None
        if g is not None:
            g.unlock()

    def test_wait(self, dev_id: int, key: str) -> int:
        """Seconds until a connection test with the stopped device's own login may run (0 = now): while stopped the
        1st test runs at once, the next after 10 min, then every 30 min - test clicks cannot add up failed logins."""
        with self._lock:
            g = self.guards.get(dev_id) if dev_id and self.keys.get(dev_id) == key else None
        if g is None or not g.locked:
            return 0
        now = time.monotonic()
        gap = TEST_GAPS[min(g.tests, len(TEST_GAPS) - 1)]
        if g.tests == 0 or now - g.last_test >= gap:
            g.last_test, g.tests = now, g.tests + 1
            return 0
        return int(gap - (now - g.last_test)) + 1

    def drop_device(self, dev_id: int) -> None:
        with self._lock:
            d = self.devices.pop(dev_id, None)
        if d is not None:
            d.close()

    def device(self, dev_id: int) -> HikDevice:
        with self._lock:
            d = self.devices.get(dev_id)
            if d is None:
                d = self.devices[dev_id] = HikDevice(dev_id, self.guards.get(dev_id) or LoginGuard(dev_id))
            return d

    def get(self, dev_id: int) -> HikDevice | None:
        return self.devices.get(dev_id)

    def prune(self, keep: set[int]) -> None:
        with self._lock:
            for i in [i for i in self.guards if i not in keep]:
                self.guards.pop(i, None)
                self.keys.pop(i, None)
            gone = [self.devices.pop(i) for i in [i for i in self.devices if i not in keep]]
        for d in gone:
            d.close()

    def report(self) -> dict:
        """Heartbeat metrics (numbers only)."""
        out: dict = {}
        with self._lock:
            devs = [d for d in self.devices.values() if d.capture != "rtsp"]
            locked = sum(1 for g in self.guards.values() if g.locked)
        if devs:
            out["snapshot_ok"] = float(sum(d.stats["ok"] for d in devs))
            out["snapshot_failed"] = float(sum(d.stats["failed"] for d in devs))
            out["snapshot_skipped"] = float(sum(d.stats["skipped"] for d in devs))
            ms = [d.stats["ms"] for d in devs if d.stats["ms"] is not None]
            if ms:
                out["snapshot_ms"] = float(max(ms))
        if locked:
            out["devices_login_stopped"] = float(locked)
        return out


def source(dev_id: int, channel: int, stream: str, gen: int, capture: str) -> str:
    """Address of a snapshot-capable channel for CameraWorker (no login in it; changes when the login changes)."""
    return f"hik://{int(dev_id)}/{int(channel)}/{'main' if stream == 'main' else 'sub'}?g={int(gen)}&c={capture}"


def parse(src: str) -> tuple[int, int, str]:
    u = urlsplit(src)
    parts = (u.path or "").strip("/").split("/")
    try:
        return int(u.hostname or u.netloc), int(parts[0]), parts[1] if len(parts) > 1 else "sub"
    except (ValueError, IndexError):
        raise SourceError("bad snapshot address") from None


# ====================================================================== connector
class HikConnector:
    """Reads hik://<device>/<channel>/<stream> addresses: snapshots, or (auto -> rtsp) the RTSP video."""
    name = "hik-snapshot"

    def __init__(self, hub: HikHub, registry) -> None:
        self.hub, self.registry = hub, registry

    def handles(self, src: str) -> bool:
        return src.lower().startswith("hik://")

    def frames(self, src: str, opts: dict, stop):
        dev_id, channel, stream = parse(src)
        dev = self.hub.get(dev_id)
        if dev is None:
            raise SourceError("this recorder is not in the bridge's settings (yet)")
        report = opts.get("report") if isinstance(opts.get("report"), dict) else {}
        who = opts.get("who") or f"dev:{dev_id}:{channel}"
        timeout = (float(opts.get("connect_sec", 8)), float(opts.get("read_sec", 8)))
        while True:
            try:
                mode = dev.decide(timeout, stream, who)
                break
            except Busy:                           # another channel is deciding / checking the login
                if stop.wait(1.0):
                    return
        if mode == "rtsp":
            url = dev.rtsp.get((channel, stream))
            if not url:
                raise SourceError("no RTSP address for this channel")
            report["capture"] = "rtsp (auto)" if dev.capture == "auto" else "rtsp"
            report["capture_why"] = dev.mode_why[:120]
            got = False
            while True:                            # RTSP connection: the guard's connect slots apply
                ok, _why, wait = dev.guard.admit(who)
                if ok:
                    break
                if dev.guard.locked:
                    raise AuthLocked(dev.guard.reason, dev.guard.lock_left())
                if stop.wait(max(0.5, min(wait, 5.0))):
                    return
            try:
                for frame in self.registry.for_source(url).frames(url, opts, stop):
                    if not got:
                        dev.guard.success(who)
                    got = True
                    yield frame
            except SourceError as e:               # the guard learns from the real RTSP address (DESCRIBE check)
                classify_rtsp_failure(dev.guard, who, str(e), url, got)
                raise
            return
        report["capture"] = "snapshot"
        report.pop("capture_why", None)
        fps = max(0.05, min(float(opts.get("fps", 1)), 15.0))
        period = 1.0 / fps
        height, aspect = int(opts.get("height") or 0), str(opts.get("aspect") or "auto")
        quality = int(opts.get("quality") or 75)
        phase = dev.phase(who) * period
        fails = 0
        nxt = _next_tick(time.time(), period, phase)
        while not stop.is_set():
            if stop.wait(min(period, max(0.0, nxt - time.time()))):     # capped: a clock step back never freezes it
                return
            now = time.time()
            nxt = _next_tick(now + 1e-3, period, phase)
            try:
                data = dev.snapshot(channel, stream, who, timeout, slot_wait=min(period * 0.8, 5.0),
                                    height=height, aspect=aspect)
            except Busy:
                continue
            except AuthLocked:
                raise
            except NotHere as e:
                raise SourceError(str(e)) from None
            except SourceError:
                fails += 1
                if fails >= FAILS_BEFORE_ERROR:
                    raise
                continue
            fails = 0
            out = fit_jpeg(data, height, aspect, quality)
            if out is not None:
                yield out


def _next_tick(now: float, period: float, phase: float) -> float:
    """First moment >= now that is `phase` seconds into a period (wall clock: channels stay spread)."""
    k = (now - phase) // period + 1
    return k * period + phase


def fit_jpeg(data: bytes, height: int, aspect: str, quality: int) -> bytes | None:
    """The recorder's JPEG as it is when it already has the wanted size (no CPU), else decoded + fitted + encoded
    with the same rules as video pictures (camera.fit)."""
    if not height:
        return data
    from .camera import fit, fit_size
    from .stills import jpeg_size
    sz = jpeg_size(data)
    if sz and fit_size(sz[0], sz[1], height, aspect) == sz:
        return data
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    good, buf = cv2.imencode(".jpg", fit(img, height, aspect), [cv2.IMWRITE_JPEG_QUALITY, max(40, min(int(quality), 95))])
    return buf.tobytes() if good else None


def test_snapshot(dev: dict, password: str, channel: int, stream: str, timeout: float = 8.0) -> tuple[bytes | None, str, bool]:
    """Connection test (portal's Test button): one snapshot. (jpeg or None, detail, refused login)."""
    g = LoginGuard(int(dev.get("id") or 0), str(dev.get("name") or "test"), quiet=True)
    d = HikDevice(int(dev.get("id") or 0), g)
    d.configure(dev, password, "snapshot", {}, "test", channel)
    try:
        data = d.snapshot(channel, stream, "test", (min(timeout, 8.0), timeout), slot_wait=1.0)
        from .stills import jpeg_size
        sz = jpeg_size(data)
        return data, (f"{sz[0]}x{sz[1]} JPEG" if sz else "JPEG") + (f", {len(data) // 1024} KB"), False
    except AuthLocked:
        return None, "wrong username or password (HTTP 401/403) - not tried again, so the recorder does not lock the account", True
    except (SourceError, Busy) as e:
        return None, str(e), False
    finally:
        d.close()
