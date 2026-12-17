"""The bridge agent (runs as a background service).

    not paired -> pair with a portal code (CCTV_PAIR_CODE / `cctv-bridge pair 123456` / local page), or show a
                  claim code for an admin to type in the portal
    paired     -> fetch the signed config -> run one worker per camera -> heartbeat every ~10 s (health, cameras,
                  warnings) -> long-poll for commands (scan, test a device, restart, update, upload logs, hi-res
                  stills, on-demand view of a switched-off channel - ondemand.py)

Everything is outgoing HTTPS. If the portal is unreachable the cameras keep their last config and it retries; their
pictures go to the offline buffer (buffer.py) and are sent after the portal is back, oldest first, at a limited rate.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
import os
import threading
import time
from datetime import datetime, timezone

from . import __version__, crypto, devices, discovery, hikcapture, power, sysinfo, updater
from . import logs as logmod
from .api import ApiError, Portal, Unauthorized
from .buffer import BUFFER_DEFAULTS, BacklogUploader, OfflineBuffer
from .camera import CameraWorker
from .connectors import default_registry
from .state import Identity, Keys, LocalState, home, read_json, write_json

log = logging.getLogger("cctv-bridge")
DEFAULT_SERVER = os.environ.get("CCTV_SERVER", "https://cctv-agent.welovegoogle.ai")
BUILTIN_SETTINGS = {"fps": 3.0, "height": 720, "quality": 75, "aspect": "auto", "heartbeat_sec": 10, "max_cameras": 32, "transport": "tcp",
                    "discovery": {"enabled": True, "every_min": 10, "subnets": [], "onvif": True, "webcams": False},
                    "retry": {"initial_sec": 3, "max_sec": 60}, "timeouts": {"connect_sec": 8, "read_sec": 8},
                    "log_level": "INFO", "buffer": dict(BUFFER_DEFAULTS),
                    "keep_awake": True,     # 2.6.1: no idle sleep while a camera is switched on (power.py)
                    "lid_guard": False,     # 2.6.1: Windows laptop keeps running with the lid closed ON CHARGER (opt-in)
                    "watchdog_min": 5}      # 2.7.0: no portal contact this long -> the bridge restarts itself (0 = off)


class Agent:
    def __init__(self, server: str | None = None) -> None:
        self.home = home()
        self.log_path, self.shipper = logmod.setup(self.home)
        self.keys = Keys(self.home)
        self.ident = Identity.load(self.home)
        if server:
            self.ident.server = server.rstrip("/")
        self.ident.server = self.ident.server or DEFAULT_SERVER
        self.local = LocalState.load(self.home)
        self.registry = default_registry(self.home / "plugins")
        from .hikcapture import HikConnector, HikHub
        self.hik = HikHub()                           # recorder login guards + Hikvision snapshot capture (2.6.2)
        self.registry.add_connector(HikConnector(self.hik, self.registry))
        self.portal: Portal | None = None
        self.config: dict = {}
        self.settings: dict = dict(BUILTIN_SETTINGS)
        self.workers: dict[str, CameraWorker] = {}
        self.failed: dict[str, dict] = {}                  # cameras that could not even be built (bad login ...)
        self.ids: dict[str, str] = {}
        self._lock = threading.RLock()
        self.stop = threading.Event()
        self.exit_code = 0
        self.started_at = datetime.now(timezone.utc)
        self.message = "Starting"
        self.last_heartbeat = 0.0
        self.pending_discovered: list[dict] | None = None
        self.scanning = False
        self.last_diag: dict = {}
        self._seen_cmds: set[int] = set()
        self._update_tried: dict[str, float] = {}
        self._pool = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="cmd")
        self._config_lock = threading.Lock()
        self._load_cached_config()
        # camera ids the portal gave (kept: after a restart without internet the pictures still have their camera)
        self.ids.update({k: v for k, v in read_json(self.home / "ids.json").items() if isinstance(v, str)})
        self.buffer = OfflineBuffer(self.home / "buffer", self.settings)
        self.backlog = BacklogUploader(self.buffer, lambda: self.portal if self.ident.paired else None, self.live_busy)
        from .stills import Stills
        self.stills = Stills(self)                    # hi-res stills from the main stream, on the portal's request
        from .ondemand import OnDemand
        self.ondemand = OnDemand(self)                # switched-off channels while somebody watches them (2.6.0)
        self.site_limits: dict = {}                   # the site's upload limit + use (from the heartbeat answer)
        self.clock_offset_ms: int | None = None       # portal clock - this clock, measured at heartbeats
        self.power = power.PowerGuard(self.home, app_dir_fn=updater.app_dir)   # sleep guard + lid option (2.6.1)
        from .watchdog import Watchdog
        self.watchdog = Watchdog(self)                # no portal contact for 5 min -> restart itself (2.7.0)

    # ------------------------------------------------------------ pairing
    def pair(self, code: str, server: str | None = None) -> dict:
        if server:
            self.ident.server = server.rstrip("/")
        p = Portal(self.ident.server)
        d = p.pair(code, self.keys.box_pub)
        self._paired(d)
        return d

    def _paired(self, d: dict) -> None:
        self.ident.bridge_id, self.ident.token = d["bridge_id"], d["token"]
        self.ident.signing_pub, self.ident.site, self.ident.name = d["signing_pub"], d.get("site") or "", d.get("name") or ""
        self.ident.claim_poll = self.ident.claim_code = ""
        self.ident.save(self.home)
        self.portal = Portal(self.ident.server, self.ident.token)
        log.warning("Paired as %s with site '%s' (portal key %s)", d["bridge_id"], d.get("site"),
                    crypto.fingerprint(d["signing_pub"]))

    def _wait_for_pairing(self) -> None:
        """No token: use CCTV_PAIR_CODE once, else show a claim code until an admin types it in the portal."""
        code = os.environ.get("CCTV_PAIR_CODE", "").strip()
        if code:
            try:
                self.pair(code)
                return
            except ApiError as e:
                log.error("Pairing with the code from the installer failed: %s", e.detail)
        p = Portal(self.ident.server)
        while not self.stop.is_set() and not self.ident.paired:
            disk = Identity.load(self.home)                 # paired meanwhile with `cctv-bridge pair CODE`
            if disk.paired:
                self.ident = disk
                self._load_cached_config()
                return
            try:
                if not self.ident.claim_poll or time.time() > self.ident.claim_expires:
                    d = p.claim_start(self.keys.box_pub)
                    self.ident.claim_poll, self.ident.claim_code = d["poll"], d["claim_code"]
                    self.ident.claim_expires = time.time() + float(d.get("expires_in", 1800)) - 30
                    self.ident.save(self.home)
                    log.warning("Not paired yet. In the portal: Bridges -> Add bridge -> 'I have a code from the bridge' "
                                "-> type %s  (or open http://localhost:47652 on this machine)", self.ident.claim_code)
                self.message = f"Waiting to be added in the portal - code {self.ident.claim_code}"
                got = p.claim_poll(self.ident.claim_poll)
                if got:
                    self._paired(got)
                    return
            except ApiError as e:
                if e.status == 410:
                    self.ident.claim_poll = ""
                    continue
                self.message = f"Portal not reachable: {e.detail}"
                log.warning("Pairing: %s", e)
                self.stop.wait(20)
                continue
            self.stop.wait(5)

    # ------------------------------------------------------------ config
    def _load_cached_config(self) -> None:
        signed = read_json(self.home / "config.json")
        if signed and self.ident.signing_pub:
            try:
                self.config = crypto.verify(self.ident.signing_pub, signed)
                self.settings = {**BUILTIN_SETTINGS, **(self.config.get("settings") or {})}
            except crypto.CryptoError:
                log.error("Saved config has a bad signature - ignored")

    def fetch_config(self) -> None:
        with self._config_lock:
            signed = self.portal.config()
            doc = crypto.verify(self.ident.signing_pub, signed)
            if doc.get("bridge_id") != self.ident.bridge_id:
                raise crypto.CryptoError("config is for another bridge")
            write_json(self.home / "config.json", signed)
            self.config = doc
            self.settings = {**BUILTIN_SETTINGS, **(doc.get("settings") or {})}
            self.buffer.configure(self.settings)
            logging.getLogger().setLevel(getattr(logging, self.settings.get("log_level", "INFO"), logging.INFO))
            log.info("Config version %s applied (%d device(s))", doc.get("version"), len(doc.get("devices") or []),
                     extra={"ship": True})
        self.sync_cameras()

    def wanted(self) -> dict[str, dict]:
        """key -> {name, kind, source, camera_id} for every camera this bridge should send."""
        out: dict[str, dict] = {}
        self.failed = {}
        extra = (self.config.get("profiles") or []) + self.registry.profiles
        seen: set[int] = set()
        for dev in self.config.get("devices") or []:
            try:
                pwd = self.keys.open_sealed(dev.get("secret") or "", self.ident.bridge_id)
            except crypto.CryptoError:
                for ch in dev.get("channels") or []:
                    if ch.get("enabled"):
                        self.failed[f"dev:{dev['id']}:{ch['channel']}"] = {
                            "name": ch.get("name") or dev["name"], "kind": dev["kind"],
                            "error": "password cannot be opened on this bridge - type it again in the portal (Devices)"}
                continue
            dev_id = int(dev["id"])
            seen.add(dev_id)
            guard = self.hik.guard(dev_id, hikcapture.cred_key(dev, pwd), f"{dev.get('name') or 'recorder'} ({dev.get('host')})")
            capture = devices.capture_of(dev.get("profile") or "", (dev.get("options") or {}).get("capture"))
            snap_keys: list[tuple[str, int, str]] = []
            for ch in dev.get("channels") or []:
                if not ch.get("enabled"):
                    continue
                key = f"dev:{dev['id']}:{ch['channel']}"
                stream = ch.get("stream") or "sub"
                try:
                    src = devices.source_for(dev, int(ch["channel"]), stream, pwd, extra)
                except Exception as e:  # noqa: BLE001
                    self.failed[key] = {"name": ch.get("name") or dev["name"], "kind": dev["kind"], "error": str(e)[:200]}
                    continue
                view = None                       # the big live view uses the main stream (sharp) when it is watched
                if stream != "main":
                    try:
                        view = devices.source_for(dev, int(ch["channel"]), "main", pwd, extra)
                    except Exception:  # noqa: BLE001 - no main stream address: the view uses the normal one
                        view = None
                out[key] = {"name": ch.get("name") or f"{dev['name']} CH{ch['channel']}", "kind": dev["kind"],
                            "source": src, "camera_id": ch.get("camera_id"), "view_source": view,
                            "main_source": src if stream == "main" else view, "dev_id": dev_id}
                if capture != "rtsp":
                    snap_keys.append((key, int(ch["channel"]), stream))
            if snap_keys:                             # Hikvision snapshot / auto: pictures over HTTP (hikcapture)
                hd = self.hik.device(dev_id)
                hd.configure(dev, pwd, capture, {(c, s): out[k]["source"] for k, c, s in snap_keys},
                             hikcapture.cred_key(dev, pwd), min(c for _, c, _ in snap_keys), guard)
                for k, c, s in snap_keys:
                    out[k]["source"] = hikcapture.source(dev_id, c, s, hd.gen, capture)
            else:
                self.hik.drop_device(dev_id)          # back on RTSP: no snapshot session kept open
        self.hik.prune(seen)
        for c in self.local.cameras:
            if c.enabled and c.source:
                try:
                    pwd = self.keys.dec_local(c.secret)
                except crypto.CryptoError:
                    continue
                src = c.source.replace("{user}", c.username).replace("{password}", pwd)
                out[f"local:{c.key}"] = {"name": c.name, "kind": c.kind, "source": src, "camera_id": None}
        limit = int(self.settings.get("max_cameras") or 32)
        return dict(list(out.items())[:limit])

    def sync_cameras(self) -> None:
        if not self.portal:
            return
        want = self.wanted()
        with self._lock:
            for key in list(self.workers):
                w = self.workers[key]
                if key not in want or want[key]["source"] != w.source:
                    w.stop()
                    del self.workers[key]
            for key, c in want.items():
                w = self.workers.get(key)
                if w is None:
                    w = CameraWorker(key, c["name"], c["kind"], c["source"], self.registry, self.portal, self.settings,
                                     c.get("view_source"), buffer=self.buffer)
                    w.camera_id = c["camera_id"] or self.ids.get(key)
                    w.main_source = c.get("main_source")
                    w.guard = self.hik.guards.get(c["dev_id"]) if c.get("dev_id") is not None else None
                    w.start()
                    self.workers[key] = w
                    log.info("Sending %s", c["name"], extra={"ship": True})
                else:
                    w.apply(self.settings)
                    w.name = c["name"]
                    w.view_source = c.get("view_source")
                    w.main_source = c.get("main_source")
                    w.guard = self.hik.guards.get(c["dev_id"]) if c.get("dev_id") is not None else None
                    if c["camera_id"]:
                        w.camera_id = c["camera_id"]
            n = len(self.workers)
        self._power_wanted(n)
        self.ondemand.sync()                           # a watched switched-off channel switched on: normal worker

    def _power_wanted(self, cameras: int) -> None:
        """Stay awake while a camera is switched on (unless the portal turned keep_awake off); the lid option only
        once a config from the portal is known (no config = leave the lid setting alone)."""
        self.power.set_wanted(awake=cameras > 0 and bool(self.settings.get("keep_awake", True)),
                              lid=bool(self.settings.get("lid_guard")) if self.config else None)

    # ------------------------------------------------------------ heartbeat + commands
    def camera_report(self) -> list[dict]:
        with self._lock:
            out = [w.status() for w in self.workers.values()]
        out += [{"key": k, "name": v["name"], "kind": v["kind"], "ok": False, "fps": 0, "sent": 0, "error": v["error"]}
                for k, v in self.failed.items()]
        return out

    def heartbeat(self) -> None:
        sent_logs = self.shipper.drain()
        metrics = {**sysinfo.metrics(self.home), **self.backlog_report(), "ondemand_running": len(self.ondemand.running()),
                   **self.power.report(), **self.hik.report(), **self.watchdog.report()}
        body = {**_sysinfo(), "started_at": self.started_at.isoformat(), "applied_version": int(self.config.get("version") or 0),
                "metrics": metrics, "cameras": self.camera_report(), "logs": sent_logs}
        found = self.pending_discovered
        if found is not None:
            body["discovered"] = found[:256]
        t0 = time.time()
        try:
            d = self.portal.heartbeat(body)
        except Exception:
            self.shipper.give_back(sent_logs)
            raise
        self.last_heartbeat = t1 = time.time()
        if isinstance(d.get("server_time_ms"), (int, float)) and t1 - t0 < 2:     # clock offset (+- half the trip)
            self.clock_offset_ms = int(d["server_time_ms"] - (t0 + t1) * 500)
        if isinstance(d.get("site_limits"), dict):
            self.site_limits = d["site_limits"]
        if found is not None and self.pending_discovered is found:
            self.pending_discovered = None
        self.ident.site, self.ident.name = d.get("site") or self.ident.site, d.get("name") or self.ident.name
        new_ids = {k: v for k, v in (d.get("cameras") or {}).items() if v}
        if any(self.ids.get(k) != v for k, v in new_ids.items()):
            self.ids.update(new_ids)
            try:
                write_json(self.home / "ids.json", self.ids)
            except OSError as e:
                log.warning("Could not save camera ids: %s", e)
        with self._lock:
            for key, w in self.workers.items():
                if self.ids.get(key):
                    w.camera_id = self.ids[key]
        removed = set(d.get("removed") or [])
        if removed:
            changed = False
            for c in self.local.cameras:
                if f"local:{c.key}" in removed and c.enabled:
                    c.enabled, changed = False, True
                    log.warning("%s was deleted in the portal - not sent any more", c.name)
            if changed:
                self.local.save(self.home)
                self.sync_cameras()
        if int(d.get("config_version") or 0) != int(self.config.get("version") or 0):
            self.fetch_config()
        for c in d.get("commands") or []:
            self.run_command(c)
        upd = d.get("update")
        if upd and self.config.get("update", {}).get("auto", True) and updater.app_dir() is not None \
                and upd not in updater.blocked() and time.time() - self._update_tried.get(upd, 0) > 600:
            self._update_tried[upd] = time.time()            # at most one try per version every 10 minutes
            self.run_command({"id": 0, "kind": "update", "args": {}})
        n = len(self.workers)
        ok = sum(1 for w in self.workers.values() if w.ok)
        self.message = f"Connected to “{self.ident.site}” · {ok}/{n} camera(s) sending"
        bs = self.buffer.stats()
        if bs["frames"]:
            self.message += f" · sending {bs['frames']} kept picture(s) from {_dur(bs['oldest_sec'])} ago"
        from .netbind import wifi_report
        w = wifi_report()
        if w.get("wifi_state") in ("left", "off"):
            where = f"“{w['wifi_ssid']}”" if w.get("wifi_ssid") else "the camera Wi-Fi"
            self.message = (f"Wi-Fi is off - turn it on and connect to {where}" if w["wifi_state"] == "off"
                            else f"Phone left the camera Wi-Fi - reconnect to {where}")

    def run_command(self, c: dict) -> None:
        cid = int(c.get("id") or 0)
        if cid and cid in self._seen_cmds:
            return
        if cid:
            self._seen_cmds.add(cid)
            if len(self._seen_cmds) > 2000:
                self._seen_cmds = set(sorted(self._seen_cmds)[-500:])
        if c.get("kind") == "still":                  # own thread: never waits behind a scan (deadline ~1.5 s)
            threading.Thread(target=self._do_still, args=(c,), daemon=True, name="still").start()
            return
        if c.get("kind") in ("ondemand_start", "ondemand_stop"):     # own thread: somebody waits for the picture
            threading.Thread(target=self._do_ondemand, args=(c,), daemon=True, name="ondemand").start()
            return
        self._pool.submit(self._do_command, c)

    def _do_still(self, c: dict) -> None:
        cid = int(c.get("id") or 0)
        try:
            ok, result = self.stills.handle(c.get("args") or {})
        except Exception as e:  # noqa: BLE001
            log.warning("Still failed: %s", e)
            ok, result = True, {"status": "skipped", "reason": "error", "message": str(e)[:200]}
        self._finish(cid, ok, result)

    def _do_ondemand(self, c: dict) -> None:
        cid = int(c.get("id") or 0)
        try:
            ok, result = self.ondemand.handle(str(c.get("kind")), c.get("args") or {})
        except Exception as e:  # noqa: BLE001
            log.warning("On-demand view failed: %s", e)
            ok, result = True, {"status": "skipped", "reason": "error", "message": str(e)[:200]}
        self._finish(cid, ok, result)

    def _do_command(self, c: dict) -> None:
        kind, args, cid = c.get("kind"), c.get("args") or {}, int(c.get("id") or 0)
        log.info("Command from the portal: %s", kind, extra={"ship": True})
        ok, result = True, {}
        try:
            if kind == "scan":
                found = self.scan()
                result = {"devices": found, "message": f"{len(found)} device(s) found", "diag": self.last_diag}
            elif kind == "test_device":
                pwd = self.keys.open_sealed(args.get("secret") or "", self.ident.bridge_id)
                extra = (self.config.get("profiles") or []) + self.registry.profiles
                key, dev_id = hikcapture.cred_key(
                    {k: args.get(k) for k in ("profile", "host", "rtsp_port", "http_port", "username")}, pwd), 0
                try:
                    dev_id = int(args.get("device_id") or 0)
                except (TypeError, ValueError):
                    pass
                wait = self.hik.test_wait(dev_id, key)    # the running device is stopped with this very login
                if wait:
                    ok, result = False, {"ok": False, "message": f"This login was refused by the recorder; the bridge "
                                         f"stopped using it so the account is not locked. Test again in {wait} s, or "
                                         "type the password again.", "steps": []}
                else:
                    ok, result = devices.test(args, pwd, self.registry, self.settings, extra)
                    if ok and dev_id:                     # same login as the running device: lift a login stop
                        self.hik.test_passed(dev_id, key)
            elif kind == "stream_settings":           # read / change a recorder channel's sub-stream (dvrstream.py)
                from . import dvrstream
                dev = next((d for d in self.config.get("devices") or [] if int(d.get("id") or 0) == int(args.get("device_id") or -1)), None)
                if dev is None:
                    raise RuntimeError("this bridge does not have that device (settings not loaded yet?)")
                pwd = self.keys.open_sealed(dev.get("secret") or "", self.ident.bridge_id)
                try:
                    result = dvrstream.run(dev, pwd, int(args.get("channel") or 1), args.get("set") or None)
                except dvrstream.Unsupported as e:
                    ok, result = False, {"message": str(e), "unsupported": True}
                else:
                    result["message"] = "changed" if args.get("set") else "read"
                    if args.get("set"):
                        log.warning("Sub-stream of %s channel %s changed by the portal", dev.get("name"), args.get("channel"),
                                    extra={"ship": True})
            elif kind == "reload_config":
                self.fetch_config()
                result = {"message": f"config version {self.config.get('version')} applied"}
            elif kind == "upload_logs":
                lines = logmod.tail(self.log_path, 500)
                self.portal.logs([{"ts": time.time(), "level": "LOG", "message": ln} for ln in lines[-200:]])
                result = {"message": f"{min(200, len(lines))} log lines uploaded", "log": True}
            elif kind == "restart":
                result = {"message": "restarting"}
                self._finish(cid, True, result)
                self.shutdown(updater.RESTART_CODE)
                return
            elif kind == "update":
                doc = updater.check(self.portal, self.ident.signing_pub)
                if not doc:
                    result = {"message": f"already up to date ({__version__})"}
                else:
                    ver = updater.install(self.portal, doc)
                    result = {"message": f"updated to {ver}, restarting"}
                    self._finish(cid, True, result)
                    self.shutdown(updater.RESTART_CODE)
                    return
            else:
                ok, result = False, {"message": f"unknown command {kind}"}
        except Exception as e:  # noqa: BLE001
            ok, result = False, {"message": str(e)[:300]}
            log.warning("Command %s failed: %s", kind, e)
        self._finish(cid, ok, result)

    def _finish(self, cid: int, ok: bool, result: dict) -> None:
        if not cid:
            return
        try:
            self.portal.command_result(cid, ok, result)
        except ApiError as e:
            log.warning("Could not send the result of command %s: %s", cid, e)

    def scan(self) -> list[dict]:
        self.scanning = True
        try:
            found, self.last_diag = discovery.scan_with_diag(self.settings, self.registry)
            self.local.found = found
            self.local.save(self.home)
            self.pending_discovered = found            # goes to the portal with the next heartbeat
            return found
        finally:
            self.scanning = False

    # ------------------------------------------------------------ offline buffer
    def live_busy(self) -> str:
        """Why the backlog must wait now ("" = it may send): live pictures always go first."""
        with self._lock:
            ws = list(self.workers.values())
        if any(w.degraded() for w in ws):
            return "portal not reachable"
        slow = [w.push_ms for w in ws if w.ok and w.push_ms is not None]
        if slow and max(slow) > 1500:
            return "live pictures slow"
        if time.time() - self.last_heartbeat > 3 * int(self.settings.get("heartbeat_sec") or 10) + 5:
            return "no heartbeat"
        return ""

    def backlog_report(self) -> dict:
        """Numbers for the portal (heartbeat metrics) and the local page."""
        bs = self.buffer.stats()
        with self._lock:
            offline = sum(1 for w in self.workers.values() if w.offline_since)
        return {"backlog_frames": bs["frames"], "backlog_mb": bs["mb"], "backlog_oldest_sec": bs["oldest_sec"],
                "backlog_sent": bs["sent"], "backlog_dropped": bs["dropped"], "backlog_kbps": self.backlog.rate_kbps,
                "backlog_state": self.backlog.state[:40], "cameras_offline": offline,
                "buffer_on": bool(self.buffer.cfg["enabled"])}

    # ------------------------------------------------------------ loops
    def _heartbeat_loop(self) -> None:
        fails = 0
        while not self.stop.is_set() and self.ident.paired:
            try:
                self.heartbeat()
                fails = 0
            except Unauthorized:
                log.error("The portal does not know this bridge any more (removed?). Pairing again.")
                self._unpair()
                return
            except (ApiError, crypto.CryptoError) as e:
                fails += 1
                self.message = f"Portal: {e}"
                bs = self.buffer.stats()
                if bs["frames"]:
                    self.message += f" · keeping pictures on this device ({bs['frames']}, {bs['mb']} MB, {_dur(bs['oldest_sec'])})"
                log.warning("Heartbeat failed: %s", e)
            except Exception:  # noqa: BLE001
                fails += 1
                log.exception("Heartbeat error")
            wait = int(self.settings.get("heartbeat_sec") or 10)
            self.stop.wait(min(120, wait * (2 ** min(fails, 3))) if fails else wait)

    def _command_loop(self) -> None:
        while not self.stop.is_set() and self.ident.paired and self.portal:
            try:
                for c in self.portal.commands(wait=25):
                    self.run_command(c)
            except Unauthorized:
                return
            except ApiError:
                self.stop.wait(10)
            except Exception:  # noqa: BLE001
                log.exception("Command poll error")
                self.stop.wait(10)

    def _scan_loop(self) -> None:
        self.stop.wait(30)
        while not self.stop.is_set() and self.ident.paired:
            disc = self.settings.get("discovery") or {}
            if disc.get("enabled", True):
                try:
                    self.scan()
                except Exception:  # noqa: BLE001
                    log.exception("Scan failed")
            self.stop.wait(max(120, int(disc.get("every_min") or 10) * 60))

    def _unpair(self) -> None:
        self.ondemand.stop_all("bridge removed in the portal")
        with self._lock:
            for w in self.workers.values():
                w.stop()
            self.workers.clear()
        self.power.set_wanted(awake=False, lid=False)   # removed in the portal: lid setting back as it was
        self.ident.token = self.ident.bridge_id = ""
        self.ident.save(self.home)
        self.portal = None
        self.config = {}

    def run(self) -> int:
        from . import localui
        log.warning("CCTV Bridge %s starting (data: %s)", __version__, self.home)
        self.power.start()
        self.watchdog.start()
        try:
            localui.start(self)
        except OSError as e:
            log.warning("Local page not started: %s", e)
        while not self.stop.is_set():
            if not self.ident.paired:
                self._wait_for_pairing()
                if self.stop.is_set():
                    break
            self.portal = Portal(self.ident.server, self.ident.token)
            try:
                self.fetch_config()
            except Unauthorized:
                self._unpair()
                continue
            except (ApiError, crypto.CryptoError) as e:
                log.warning("Config not fetched (%s) - running the saved one", e)
                self.sync_cameras()
            threads = [threading.Thread(target=f, daemon=True, name=n) for f, n in
                       ((self._heartbeat_loop, "heartbeat"), (self._command_loop, "commands"), (self._scan_loop, "scan"))]
            for t in threads:
                t.start()
            self.backlog.start()
            while not self.stop.is_set() and self.ident.paired:
                self.stop.wait(1)
        with self._lock:
            for w in self.workers.values():
                w.stop()
        self.power.set_wanted(awake=False)
        self.power.stop()
        self.stills.stop()
        self.ondemand.stop_all()
        self.backlog.stop()
        self.buffer.close()
        log.warning("CCTV Bridge stopped")
        return self.exit_code

    def shutdown(self, code: int = 0) -> None:
        self.exit_code = code
        self.stop.set()


def _dur(sec: float) -> str:
    sec = int(sec or 0)
    return f"{sec // 3600} h {sec % 3600 // 60} min" if sec >= 3600 else f"{max(1, sec // 60)} min"


def _sysinfo() -> dict:
    from .api import system_info
    return system_info()
