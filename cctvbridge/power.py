"""Keep the computer awake while the bridge sends cameras (2.6.1).

A sleeping computer sends nothing (school laptop 14 Dec: Windows went to sleep at 15:07, all 19 cameras stopped).
So, while at least one camera is switched on, the bridge asks the system not to go to sleep when idle; with no camera
(or on exit) the request is released. The display may still turn off - that saves power and does not matter.

    Windows  PowerCreateRequest + PowerSetRequest(PowerRequestSystemRequired), plus
             SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) from the same long-lived thread. Power
             requests are the documented way for services / session-0 processes (the bridge runs as SYSTEM in a
             scheduled task); the request then shows in `powercfg /requests` with the reason "CCTV Bridge ...",
             which the bridge checks itself once and writes in its log ("sleep guard: on (...; seen in powercfg)").
    macOS    IOKit assertion PreventUserIdleSystemSleep (visible in `pmset -g assertions`); if IOKit cannot be
             loaded: `caffeinate -i -w <pid>`.
    Linux    `systemd-inhibit --what=sleep:idle --mode=block` holding a pipe to the bridge: when the bridge stops or
             dies, the pipe closes and the inhibitor ends with it. No systemd-inhibit (Docker, small boards):
             "unsupported" (those do not sleep by themselves anyway).
    Android  the app's foreground service holds a wake lock already: nothing to do here.

Idle-sleep prevention does NOT stop sleep when a laptop lid is closed. Opt-in per bridge in the portal ("Keep running
when the lid is closed (on charger)", setting lid_guard, default off): on Windows the lid-close action FOR AC POWER
ONLY of the active power plan is set to "Do nothing" (SUB_BUTTONS / LIDACTION, AC value 0). The value it had is
saved first in <data>/lid_guard.json and put back when the setting is turned off, when the bridge is removed in the
portal, or by the uninstaller (uninstall.ps1 reads the same file). Battery (DC) settings are never read or written:
only the AC functions of powrprof.dll are used. macOS / Linux: not supported (reported as "unsupported").

Also: the bridge notices when the computer was asleep (clock that runs during sleep minus one that does not) and logs
"Computer was asleep from X to Y" - the portal shows it, so the owner knows why the cameras stopped.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("cctv-bridge")

REASON = "CCTV Bridge: sending cameras to the CCTV portal"
SLEEP_GAP_SEC = 20             # suspended this long between two checks = the computer was asleep
TICK_SEC = 5
LID_RECHECK_SEC = 60           # active power plan changed meanwhile: apply to the new plan too
BATTERY_EVERY_SEC = 30

# Windows GUIDs (winnt.h): GUID_SYSTEM_BUTTON_SUBGROUP (SUB_BUTTONS), GUID_LIDCLOSE_ACTION (LIDACTION)
SUB_BUTTONS = "4f971e89-eebd-4455-a8de-9e59040e7347"
LIDACTION = "5ca83367-6e45-459f-a27b-476b1d01c936"
LID_DO_NOTHING = 0
UNINSTALL_MARK = "# cctv-lid-restore"
UNINSTALL_SNIPPET = r"""
# cctv-lid-restore: put back the lid-close action (on charger) that CCTV Bridge changed (battery settings untouched)
$lg = Join-Path $env:ProgramData 'CCTVBridge\lid_guard.json'
if (Test-Path $lg) {
  # the bridge itself runs as pythonw.exe: stopped first, or it would set the lid action again
  Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*CCTVBridge*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
  Start-Sleep 2
  try {
    $j = Get-Content $lg -Raw | ConvertFrom-Json
    foreach ($p in $j.schemes.PSObject.Properties) { powercfg /setacvalueindex $p.Name SUB_BUTTONS LIDACTION ([int]$p.Value) | Out-Null }
    powercfg /setactive SCHEME_CURRENT | Out-Null
    Remove-Item $lg -Force
  } catch {}
}
"""


def is_android() -> bool:
    return "android" in os.environ.get("CCTV_BRIDGE_OS", "").lower() or "ANDROID_ROOT" in os.environ


def platform_kind() -> str:
    if is_android():
        return "android"
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        return "linux"
    return "other"


# ================================================================ idle-sleep prevention backends
class Backend:
    how = ""

    def acquire(self) -> None:          # raises with a short reason when it cannot
        raise NotImplementedError

    def release(self) -> None:
        pass

    def verify(self) -> bool | None:    # True / False = checked with the system tool; None = cannot check
        return None


class WindowsBackend(Backend):
    how = "Windows PowerSetRequest + SetThreadExecutionState"
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    POWER_REQUEST_SYSTEM_REQUIRED = 1
    POWER_REQUEST_CONTEXT_SIMPLE_STRING = 0x1

    def __init__(self) -> None:
        self._h = None
        self._reason_buf = None

    def acquire(self) -> None:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class _Detailed(ctypes.Structure):
            _fields_ = [("LocalizedReasonModule", wintypes.HMODULE), ("LocalizedReasonId", wintypes.ULONG),
                        ("ReasonStringCount", wintypes.ULONG), ("ReasonStrings", ctypes.POINTER(wintypes.LPWSTR))]

        class _Reason(ctypes.Union):
            _fields_ = [("Detailed", _Detailed), ("SimpleReasonString", wintypes.LPWSTR)]

        class REASON_CONTEXT(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD), ("Reason", _Reason)]

        k32.PowerCreateRequest.restype = wintypes.HANDLE
        k32.PowerCreateRequest.argtypes = [ctypes.POINTER(REASON_CONTEXT)]
        k32.PowerSetRequest.restype = wintypes.BOOL
        k32.PowerSetRequest.argtypes = [wintypes.HANDLE, ctypes.c_int]
        k32.SetThreadExecutionState.restype = wintypes.DWORD
        k32.SetThreadExecutionState.argtypes = [wintypes.DWORD]
        errors = []
        if self._h is None:
            self._reason_buf = ctypes.create_unicode_buffer(REASON)
            ctx = REASON_CONTEXT(0, self.POWER_REQUEST_CONTEXT_SIMPLE_STRING)
            ctx.Reason.SimpleReasonString = ctypes.cast(self._reason_buf, wintypes.LPWSTR)
            h = k32.PowerCreateRequest(ctypes.byref(ctx))
            if not h or h == wintypes.HANDLE(-1).value:
                errors.append(f"PowerCreateRequest error {ctypes.get_last_error()}")
            elif not k32.PowerSetRequest(h, self.POWER_REQUEST_SYSTEM_REQUIRED):
                errors.append(f"PowerSetRequest error {ctypes.get_last_error()}")
                k32.CloseHandle(h)
            else:
                self._h = h
        stes_ok = bool(k32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED))
        if not stes_ok:
            errors.append("SetThreadExecutionState refused")
        if self._h is None and not stes_ok:            # neither way holds
            raise OSError("; ".join(errors))
        self.how = ("Windows PowerSetRequest + SetThreadExecutionState" if not errors
                    else f"Windows {'PowerSetRequest' if self._h else 'SetThreadExecutionState'} only ({'; '.join(errors)})")

    def release(self) -> None:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if self._h is not None:
            try:
                k32.PowerClearRequest(ctypes.c_void_p(self._h), self.POWER_REQUEST_SYSTEM_REQUIRED)
            finally:
                k32.CloseHandle(ctypes.c_void_p(self._h))
                self._h = None
        k32.SetThreadExecutionState(ctypes.c_uint32(self.ES_CONTINUOUS))

    def verify(self) -> bool | None:
        """Is our request listed by `powercfg /requests` (needs admin: the SYSTEM service has it)?"""
        try:
            r = subprocess.run(["powercfg", "/requests"], capture_output=True, text=True, timeout=20,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0:
            return None
        return "CCTV Bridge" in (r.stdout or "")


class MacBackend(Backend):
    how = "macOS IOPMAssertion PreventUserIdleSystemSleep"
    K_CF_UTF8 = 0x08000100
    LEVEL_ON = 255

    def __init__(self) -> None:
        self._id = None
        self._proc: subprocess.Popen | None = None

    def acquire(self) -> None:
        if self._id is not None or (self._proc and self._proc.poll() is None):
            return
        try:
            self._iokit_acquire()
            self.how = "macOS IOPMAssertion PreventUserIdleSystemSleep"
            return
        except Exception as e:  # noqa: BLE001 - try caffeinate instead
            first = str(e)
        try:
            self._proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise OSError(f"IOKit: {first}; caffeinate: {e}") from None
        time.sleep(0.3)
        if self._proc.poll() is not None:
            raise OSError(f"IOKit: {first}; caffeinate stopped at once")
        self.how = "macOS caffeinate -i"

    def _iokit_acquire(self) -> None:
        import ctypes
        import ctypes.util
        iokit = ctypes.cdll.LoadLibrary(ctypes.util.find_library("IOKit") or "/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation")
                                     or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int32
        iokit.IOPMAssertionCreateWithName.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                                                      ctypes.POINTER(ctypes.c_uint32)]
        kind = cf.CFStringCreateWithCString(None, b"PreventUserIdleSystemSleep", self.K_CF_UTF8)
        name = cf.CFStringCreateWithCString(None, REASON.encode(), self.K_CF_UTF8)
        try:
            aid = ctypes.c_uint32(0)
            rc = iokit.IOPMAssertionCreateWithName(kind, self.LEVEL_ON, name, ctypes.byref(aid))
        finally:
            cf.CFRelease(kind)
            cf.CFRelease(name)
        if rc != 0:
            raise OSError(f"IOPMAssertionCreateWithName returned {rc:#x}")
        self._id = aid.value
        self._iokit = iokit

    def release(self) -> None:
        if self._id is not None:
            import ctypes
            self._iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
            self._iokit.IOPMAssertionRelease(self._id)
            self._id = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
            self._proc = None

    def verify(self) -> bool | None:
        try:
            r = subprocess.run(["pmset", "-g", "assertions"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        out = r.stdout or ""
        if self._proc is not None:
            return f"pid {self._proc.pid}(" in out
        return "CCTV Bridge" in out and "PreventUserIdleSystemSleep" in out


class LinuxBackend(Backend):
    how = "Linux systemd-inhibit sleep:idle"

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None

    def acquire(self) -> None:
        if self._proc and self._proc.poll() is None:
            return
        import shutil
        exe = shutil.which("systemd-inhibit")
        if not exe:
            raise Unsupported("systemd-inhibit not found")
        # `cat` waits on our pipe: when the bridge stops or dies, the pipe closes, cat ends, the inhibitor ends
        self._proc = subprocess.Popen([exe, "--what=sleep:idle", "--who=CCTV Bridge", f"--why={REASON}", "--mode=block",
                                       "cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        time.sleep(0.5)
        if self._proc.poll() is not None:
            err = (self._proc.stderr.read() or b"").decode(errors="replace").strip()[:160] if self._proc.stderr else ""
            self._proc = None
            raise OSError(err or "systemd-inhibit stopped at once")

    def release(self) -> None:
        p, self._proc = self._proc, None
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
            p.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()

    def verify(self) -> bool | None:
        return None if self._proc is None else self._proc.poll() is None


class Unsupported(OSError):
    pass


def make_backend(kind: str) -> Backend | None:
    return {"windows": WindowsBackend, "macos": MacBackend, "linux": LinuxBackend}.get(kind, lambda: None)()


# ================================================================ Windows lid-close action (AC only)
class WinPowerPlan:
    """The few powrprof.dll calls needed. ONLY the AC (on charger) functions exist here on purpose."""

    def __init__(self) -> None:
        import ctypes
        self.ct = ctypes
        self.pp = ctypes.WinDLL("powrprof")
        self.k32 = ctypes.WinDLL("kernel32")

    def _guid(self, text: str):
        import uuid
        return (self.ct.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)

    def active_scheme(self) -> str:
        import uuid
        ct = self.ct
        p = ct.c_void_p()
        rc = self.pp.PowerGetActiveScheme(None, ct.byref(p))
        if rc != 0 or not p.value:
            raise OSError(f"PowerGetActiveScheme error {rc}")
        try:
            return str(uuid.UUID(bytes_le=ct.string_at(p.value, 16)))
        finally:
            self.k32.LocalFree(p)

    def read_ac(self, scheme: str) -> int:
        ct = self.ct
        v = ct.c_uint32(0)
        rc = self.pp.PowerReadACValueIndex(None, ct.byref(self._guid(scheme)), ct.byref(self._guid(SUB_BUTTONS)),
                                           ct.byref(self._guid(LIDACTION)), ct.byref(v))
        if rc != 0:
            raise OSError(f"PowerReadACValueIndex error {rc}")
        return int(v.value)

    def write_ac(self, scheme: str, value: int) -> None:
        ct = self.ct
        rc = self.pp.PowerWriteACValueIndex(None, ct.byref(self._guid(scheme)), ct.byref(self._guid(SUB_BUTTONS)),
                                            ct.byref(self._guid(LIDACTION)), ct.c_uint32(int(value)))
        if rc != 0:
            raise OSError(f"PowerWriteACValueIndex error {rc}")

    def apply(self, scheme: str) -> None:
        """Like `powercfg /setactive SCHEME_CURRENT`: a changed value of the active plan takes effect."""
        rc = self.pp.PowerSetActiveScheme(None, self.ct.byref(self._guid(scheme)))
        if rc != 0:
            raise OSError(f"PowerSetActiveScheme error {rc}")


class LidGuard:
    """Lid closed on charger -> keep running (Windows). Remembers what each power plan had and puts it back."""

    def __init__(self, data_dir: Path, kind: str, plan=None) -> None:
        self.file = Path(data_dir) / "lid_guard.json"
        self.kind = kind
        self._plan = plan
        self.state = "off"
        self.reason = ""

    def plan(self):
        if self._plan is None:
            self._plan = WinPowerPlan()
        return self._plan

    def saved(self) -> dict:
        try:
            d = json.loads(self.file.read_text())
            s = d.get("schemes") if isinstance(d, dict) else None
            return {str(k): int(v) for k, v in s.items()} if isinstance(s, dict) else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _save(self, schemes: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"schemes": schemes, "set": LID_DO_NOTHING, "note": "lid-close action on charger "
                                   "(AC) before CCTV Bridge set it to Do nothing; put back when the option is off"}),
                       encoding="utf-8")
        os.replace(tmp, self.file)

    def enable(self) -> None:
        if self.kind != "windows":
            self.state, self.reason = "unsupported", "only on Windows"
            return
        try:
            plan = self.plan()
            scheme = plan.active_scheme()
            schemes = self.saved()
            cur = plan.read_ac(scheme)
            if cur != LID_DO_NOTHING:
                if scheme not in schemes:
                    schemes[scheme] = cur
                    self._save(schemes)            # saved BEFORE the change: a crash never loses the old value
                    log.warning("Lid close on charger: was action %s in power plan %s - set to Do nothing "
                                "(battery setting unchanged)", cur, scheme, extra={"ship": True})
                plan.write_ac(scheme, LID_DO_NOTHING)
                plan.apply(scheme)
            self.state, self.reason = "on", ""
        except Exception as e:  # noqa: BLE001
            self.state, self.reason = "failed", str(e)[:160]

    def disable(self, why: str = "option turned off") -> None:
        """Put back the saved values (only where the value is still ours; a value somebody changed meanwhile stays)."""
        if self.kind != "windows" or not self.file.exists():
            self.state, self.reason = "off", ""
            return
        try:
            plan = self.plan()
            schemes = self.saved()
            left: dict = {}
            for scheme, prev in schemes.items():
                try:
                    if plan.read_ac(scheme) == LID_DO_NOTHING:
                        plan.write_ac(scheme, prev)
                except OSError as e:               # kept in the file: tried again later / by the uninstaller
                    log.warning("Lid setting of power plan %s not restored yet: %s", scheme, e)
                    left[scheme] = prev
            active = plan.active_scheme()
            if active in schemes and active not in left:
                plan.apply(active)
            if left:
                self._save(left)
                self.state, self.reason = "failed", f"could not put the lid setting back for {len(left)} power plan(s)"
                return
            self.file.unlink()
            log.warning("Lid close on charger: previous action put back (%s)", why, extra={"ship": True})
            self.state, self.reason = "off", ""
        except Exception as e:  # noqa: BLE001
            self.state, self.reason = "failed", f"could not put the lid setting back: {str(e)[:120]}"


def patch_uninstaller(app_dir: Path | None) -> bool:
    """Bridges installed before 2.6.1 have an uninstall.ps1 without the lid restore: add it (once)."""
    if app_dir is None:
        return False
    p = Path(app_dir) / "uninstall.ps1"
    try:
        raw = p.read_bytes()
    except OSError:
        return False
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig", errors="replace")
    if UNINSTALL_MARK in text:
        return False
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.rstrip("\r\n").split(nl)
    # after the bridge is stopped (it would set the lid action again), before the folder is removed
    at = next((i for i, ln in enumerate(lines) if ln.strip().lower().startswith("start-sleep")), len(lines))
    new = lines[:at] + UNINSTALL_SNIPPET.strip("\n").split("\n") + lines[at:]
    out = nl.join(new) + nl
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes((b"\xef\xbb\xbf" if bom else b"") + out.encode("utf-8"))
    os.replace(tmp, p)
    return True


# ================================================================ battery + sleep detection
def battery() -> tuple[bool | None, bool | None]:
    """(has_battery, on_battery). None = not known."""
    try:
        import psutil
        b = psutil.sensors_battery()
        if b is None:
            return False, False
        if b.power_plugged is not None:
            return True, not b.power_plugged
    except Exception:  # noqa: BLE001 - psutil missing / not allowed: ask the system directly
        pass
    kind = platform_kind()
    try:
        if kind == "windows":
            import ctypes

            class SPS(ctypes.Structure):
                _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                            ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                            ("BatteryLifeTime", ctypes.c_uint32), ("BatteryFullLifeTime", ctypes.c_uint32)]
            s = SPS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
                has = not (s.BatteryFlag & 128) and s.BatteryFlag != 255
                return has, (s.ACLineStatus == 0) if s.ACLineStatus in (0, 1) else None
        elif kind == "macos":
            r = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5)
            out = r.stdout or ""
            return ("InternalBattery" in out), ("'Battery Power'" in out)
        elif kind == "linux":
            base = Path("/sys/class/power_supply")
            has, on_ac = False, None
            for d in base.iterdir() if base.is_dir() else []:
                t = (d / "type").read_text().strip() if (d / "type").exists() else ""
                if t == "Battery":
                    has = True
                elif t == "Mains" and (d / "online").exists():
                    on_ac = (on_ac or False) or (d / "online").read_text().strip() == "1"
            return has, (not on_ac) if has and on_ac is not None else (False if not has else None)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def suspended_seconds(kind: str | None = None) -> float | None:
    """Total time this computer has been asleep since boot (a clock that runs during sleep minus one that does not),
    None if the system has no such pair of clocks."""
    kind = kind or platform_kind()
    try:
        if kind == "linux":
            return time.clock_gettime(time.CLOCK_BOOTTIME) - time.clock_gettime(time.CLOCK_MONOTONIC)
        if kind == "macos":
            return time.clock_gettime(time.CLOCK_MONOTONIC) - time.clock_gettime(time.CLOCK_UPTIME_RAW)
        if kind == "windows":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetTickCount64.restype = ctypes.c_uint64
            unbiased = ctypes.c_uint64(0)                  # 100 ns units, without sleep time
            if not k32.QueryUnbiasedInterruptTime(ctypes.byref(unbiased)):
                return None
            return k32.GetTickCount64() / 1000.0 - unbiased.value / 1e7
    except Exception:  # noqa: BLE001
        return None
    return None


def _dur(sec: float) -> str:
    sec = int(sec)
    if sec >= 3600:
        return f"{sec // 3600} h {sec % 3600 // 60} min"
    return f"{sec // 60} min" if sec >= 60 else f"{sec} s"


# ================================================================ the guard (one long-lived thread)
class PowerGuard:
    def __init__(self, data_dir: Path, kind: str | None = None, backend: Backend | None = None,
                 lid: LidGuard | None = None, suspended=None, battery_fn=None, app_dir_fn=None) -> None:
        self.kind = kind or platform_kind()
        self.backend = backend if backend is not None else make_backend(self.kind)
        self.lid = lid or LidGuard(data_dir, self.kind)
        self._suspended = suspended or (lambda: suspended_seconds(self.kind))
        self._battery = battery_fn or battery
        self._app_dir = app_dir_fn or (lambda: None)
        self.want_awake = False
        self.want_lid: bool | None = None     # None = not known yet (no config): the lid setting is left alone
        self.held = False
        self._retry_at = 0.0
        self.state = "off"            # off | ok | unsupported | failed (sleep_guard in the heartbeat)
        self.reason = ""
        self.verified: bool | None = None
        self.has_battery: bool | None = None
        self.on_battery: bool | None = None
        self.last_sleep: dict | None = None
        self._lid_applied: bool | None = None
        self._lid_checked = 0.0
        self._uninstaller_checked = False
        self._restore_failed = False
        self._bat_at = 0.0
        self._susp_prev = self._suspended()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.kind == "android":
            self.state, self.reason = "ok", ""

    # ---------------------------------------------------- called by the agent
    def set_wanted(self, awake: bool | None = None, lid: bool | None = None) -> None:
        with self._lock:
            changed = False
            if awake is not None and bool(awake) != self.want_awake:
                self.want_awake, changed = bool(awake), True
            if lid is not None and bool(lid) != self.want_lid:
                self.want_lid, changed = bool(lid), True
        if changed:
            self._wake.set()

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="power")
            self._thread.start()

    def stop(self) -> None:
        """Bridge stops: the sleep request goes (the lid setting stays as the portal wants it)."""
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(30)
            if self._thread.is_alive():          # still busy: it releases by itself when its step ends
                return
        if self.held:            # thread never ran
            self._release("bridge stopped")

    def report(self) -> dict:
        out = {"sleep_guard": self.state, "lid_guard": self.lid.state}
        if self.reason:
            out["sleep_guard_reason"] = self.reason[:160]
        if self.held and self.backend is not None:
            out["sleep_guard_how"] = self.backend.how[:80]
        if self.verified is not None:
            out["sleep_guard_verified"] = self.verified
        if self.lid.reason:
            out["lid_guard_reason"] = self.lid.reason[:160]
        if self.has_battery is not None:
            out["has_battery"] = self.has_battery
        if self.on_battery is not None:
            out["on_battery"] = self.on_battery
        if self.last_sleep:
            out["last_sleep_from"], out["last_sleep_to"] = self.last_sleep["from"], self.last_sleep["to"]
        return out

    # ---------------------------------------------------- the thread
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.step()
            except Exception:  # noqa: BLE001 - never kills the bridge
                log.exception("Power guard error")
            self._wake.wait(TICK_SEC)
            self._wake.clear()
        if self.held:
            self._release("bridge stopped")

    def step(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self._check_sleep(now)
        if now - self._bat_at >= BATTERY_EVERY_SEC:
            self._bat_at = now
            try:
                self.has_battery, self.on_battery = self._battery()
            except Exception:  # noqa: BLE001
                self.has_battery = self.on_battery = None
        if self.kind == "android":
            return                                    # the app's wake lock does it
        with self._lock:
            awake, lid = self.want_awake, self.want_lid
        if awake and not self.held:
            if now >= self._retry_at:
                self._acquire(now)
        elif not awake:
            if self.held:
                self._release("no camera switched on")
            self.state, self.reason, self._retry_at = "off", "", 0.0
        if lid is None:
            return
        recheck = now - self._lid_checked >= LID_RECHECK_SEC
        if (lid != self._lid_applied and (not self._restore_failed or recheck)) or (lid and recheck):
            self._lid_checked = now
            if lid:
                self._restore_failed = False
                before = self.lid.state
                self.lid.enable()
                if self.lid.state == "on" and self.kind == "windows" and not self._uninstaller_checked:
                    self._uninstaller_checked = True
                    try:
                        if patch_uninstaller(self._app_dir()):
                            log.info("uninstall.ps1 now also puts the lid setting back")
                    except OSError as e:
                        log.warning("Could not add the lid restore to uninstall.ps1: %s", e)
                if self.lid.state != before or self._lid_applied is not True:
                    log.warning("lid guard: %s%s", self.lid.state, f" ({self.lid.reason})" if self.lid.reason else "",
                                extra={"ship": True})
            elif self._lid_applied is not None or self.lid.file.exists():
                self.lid.disable()
                if self.lid.state == "failed":         # not restored: try again at the next re-check (60 s)
                    if not self._restore_failed:
                        log.warning("lid guard: %s", self.lid.reason, extra={"ship": True})
                    self._restore_failed = True
                    return
                self._restore_failed = False
            self._lid_applied = lid

    def _acquire(self, now: float) -> None:
        if self.backend is None:
            self.state, self.reason, self._retry_at = "unsupported", f"not supported on {self.kind}", float("inf")
            log.warning("sleep guard: unsupported (%s)", self.kind, extra={"ship": True})
            return
        try:
            self.backend.acquire()
        except Unsupported as e:
            self.state, self.reason, self._retry_at = "unsupported", str(e)[:160], float("inf")
            log.warning("sleep guard: unsupported (%s)", e, extra={"ship": True})
            return
        except Exception as e:  # noqa: BLE001
            self.state, self.reason = "failed", str(e)[:160] or type(e).__name__
            self._retry_at = now + 600                 # try again in 10 minutes, not every 5 s
            log.warning("sleep guard: failed: %s", self.reason, extra={"ship": True})
            return
        self.held, self.state, self.reason = True, "ok", ""
        try:
            self.verified = self.backend.verify()
        except Exception:  # noqa: BLE001
            self.verified = None
        seen = {True: "; seen by the system", False: "; NOT seen by the system tool", None: ""}[self.verified]
        log.warning("sleep guard: on (%s%s)", self.backend.how, seen, extra={"ship": True})

    def _release(self, why: str) -> None:
        try:
            if self.backend is not None:
                self.backend.release()
        except Exception as e:  # noqa: BLE001
            log.warning("sleep guard: release failed: %s", e)
        self.held = False
        self.state, self.reason, self.verified = "off", "", None
        log.warning("sleep guard: off (%s)", why, extra={"ship": True})

    def _check_sleep(self, now: float) -> None:
        s = self._suspended()
        prev, self._susp_prev = self._susp_prev, s
        if s is None or prev is None:
            return
        gap = s - prev
        if gap >= SLEEP_GAP_SEC:
            t0 = datetime.fromtimestamp(now - gap).astimezone()
            t1 = datetime.fromtimestamp(now).astimezone()
            self.last_sleep = {"from": t0.isoformat(timespec="seconds"), "to": t1.isoformat(timespec="seconds"),
                               "sec": int(gap)}
            log.warning("Computer was asleep from %s to %s (%s) - cameras could not be sent meanwhile",
                        t0.strftime("%d %b %H:%M"), t1.strftime("%H:%M"), _dur(gap), extra={"ship": True})
