"""Bridge 2.6.1 sleep guard (power.py), all system calls faked: the request is taken while a camera is switched on and
released with none / on exit; Windows / macOS / Linux / Android paths; failures are reported (not retried every 5 s);
the Windows lid option changes ONLY the AC (charger) value, remembers the old value BEFORE changing it, puts it back
when turned off (only where the value is still ours), never touches battery (DC); the uninstaller gets the restore
step once; "computer was asleep from X to Y" from the clocks."""
import json
import subprocess
import threading

import pytest

try:                                   # public bridge repository (cctvbridge at the top) / portal repository
    from cctvbridge import power as P
except ImportError:
    from bridge.cctvbridge import power as P


class FakeBackend(P.Backend):
    how = "fake"

    def __init__(self, fail=None, verified=True):
        self.calls, self.fail, self.verified = [], fail, verified

    def acquire(self):
        self.calls.append("acquire")
        if self.fail:
            raise self.fail

    def release(self):
        self.calls.append("release")

    def verify(self):
        return self.verified


class FakePlan:
    """Stands in for powrprof: AC values per power plan. There is deliberately no DC function at all."""

    def __init__(self, active="aaaa", values=None):
        self.active, self.ac = active, dict(values or {"aaaa": 1})
        self.writes, self.applied = [], []

    def active_scheme(self):
        return self.active

    def read_ac(self, scheme):
        if scheme not in self.ac:
            raise OSError("no such plan")
        return self.ac[scheme]

    def write_ac(self, scheme, value):
        self.writes.append((scheme, value))
        self.ac[scheme] = value

    def apply(self, scheme):
        self.applied.append(scheme)


def guard(tmp_path, kind="windows", backend=None, plan=None, susp=None, bat=(True, False), app=None):
    clock = {"s": 0.0} if susp is None else susp
    return P.PowerGuard(tmp_path, kind=kind, backend=backend if backend is not None else FakeBackend(),
                        lid=P.LidGuard(tmp_path, kind, plan or FakePlan()), suspended=lambda: clock["s"],
                        battery_fn=lambda: bat, app_dir_fn=lambda: app)


# ------------------------------------------------------------ idle sleep
def test_request_while_cameras_and_release_with_none(tmp_path):
    b = FakeBackend()
    g = guard(tmp_path, backend=b)
    g.step(1000)
    assert b.calls == [] and g.report()["sleep_guard"] == "off"
    g.set_wanted(awake=True)
    g.step(1001)
    assert b.calls == ["acquire"] and g.held
    r = g.report()
    assert r["sleep_guard"] == "ok" and r["sleep_guard_how"] == "fake" and r["sleep_guard_verified"] is True
    g.step(1002)
    assert b.calls == ["acquire"]                       # held: not asked again
    g.set_wanted(awake=False)                           # last camera switched off
    g.step(1003)
    assert b.calls == ["acquire", "release"] and not g.held and g.report()["sleep_guard"] == "off"


def test_release_on_exit(tmp_path):
    b = FakeBackend()
    g = guard(tmp_path, backend=b)
    g.set_wanted(awake=True)
    g.start()
    for _ in range(100):
        if g.held:
            break
        threading.Event().wait(0.02)
    assert g.held
    g.stop()
    assert b.calls[-1] == "release" and not g.held


def test_failure_is_reported_and_not_retried_every_tick(tmp_path):
    b = FakeBackend(fail=OSError("PowerCreateRequest error 5"))
    g = guard(tmp_path, backend=b)
    g.set_wanted(awake=True)
    g.step(1000)
    r = g.report()
    assert r["sleep_guard"] == "failed" and "error 5" in r["sleep_guard_reason"]
    g.step(1005)
    g.step(1100)
    assert b.calls == ["acquire"]                       # not every 5 s
    b.fail = None
    g.step(1000 + 601)                                  # tried again after 10 minutes
    assert g.report()["sleep_guard"] == "ok"


def test_unsupported_linux_without_systemd_inhibit(tmp_path, monkeypatch):
    import shutil
    monkeypatch.setattr(shutil, "which", lambda name: None)
    g = guard(tmp_path, kind="linux", backend=P.LinuxBackend())
    g.set_wanted(awake=True)
    g.step(1000)
    r = g.report()
    assert r["sleep_guard"] == "unsupported" and "systemd-inhibit" in r["sleep_guard_reason"]


def test_android_needs_nothing(tmp_path):
    b = FakeBackend()
    g = guard(tmp_path, kind="android", backend=b)
    g.set_wanted(awake=True, lid=True)
    g.step(1000)
    assert b.calls == [] and g.report()["sleep_guard"] == "ok"   # the app's wake lock does it


def test_platform_kind_android(monkeypatch):
    monkeypatch.setenv("CCTV_BRIDGE_OS", "Android 15")
    assert P.platform_kind() == "android"


# ------------------------------------------------------------ backends (system calls faked)
class FakePopen:
    instances = []

    def __init__(self, args, **kw):
        self.args, self.kw, self.pid, self.rc = args, kw, 4242, None
        self.stdin = self
        self.closed = False
        self.stderr = None
        FakePopen.instances.append(self)

    def poll(self):
        return self.rc

    def close(self):
        self.closed = True
        self.rc = 0

    def wait(self, t=None):
        return self.rc

    def terminate(self):
        self.rc = -15

    def kill(self):
        self.rc = -9


def test_linux_backend_holds_a_pipe_inhibitor(monkeypatch):
    import shutil
    FakePopen.instances = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/systemd-inhibit")
    monkeypatch.setattr(P.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    b = P.LinuxBackend()
    b.acquire()
    p = FakePopen.instances[0]
    assert p.args[0] == "/usr/bin/systemd-inhibit" and "--what=sleep:idle" in p.args and "--mode=block" in p.args
    assert p.kw["stdin"] == subprocess.PIPE and p.args[-1] == "cat"   # dies with the bridge (pipe closes)
    assert b.verify() is True
    b.release()
    assert p.closed


def test_linux_backend_reports_refusal(monkeypatch):
    import io
    import shutil

    class Refused(FakePopen):
        def __init__(self, args, **kw):
            super().__init__(args, **kw)
            self.rc, self.stderr = 1, io.BytesIO(b"Failed to inhibit: Access denied")
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/systemd-inhibit")
    monkeypatch.setattr(P.subprocess, "Popen", Refused)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    with pytest.raises(OSError, match="Access denied"):
        P.LinuxBackend().acquire()


def test_mac_backend_falls_back_to_caffeinate(monkeypatch):
    FakePopen.instances = []
    monkeypatch.setattr(P.MacBackend, "_iokit_acquire", lambda self: (_ for _ in ()).throw(OSError("no IOKit")))
    monkeypatch.setattr(P.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(P.time, "sleep", lambda s: None)
    b = P.MacBackend()
    b.acquire()
    p = FakePopen.instances[0]
    assert p.args[:3] == ["caffeinate", "-i", "-w"] and b.how == "macOS caffeinate -i"
    b.release()
    assert p.rc == -15


def test_windows_backend_uses_power_request_and_execution_state(monkeypatch):
    """The ctypes calls, with a fake kernel32 (this test runs on Linux / macOS too)."""
    import ctypes

    calls = []

    class Fn:
        def __init__(self, name, ret):
            self.name, self.ret, self.restype, self.argtypes = name, ret, None, None

        def __call__(self, *a):
            calls.append((self.name, a))
            return self.ret

    class K32:
        PowerCreateRequest = Fn("PowerCreateRequest", 77)
        PowerSetRequest = Fn("PowerSetRequest", 1)
        PowerClearRequest = Fn("PowerClearRequest", 1)
        CloseHandle = Fn("CloseHandle", 1)
        SetThreadExecutionState = Fn("SetThreadExecutionState", 0x80000000)

    if not hasattr(ctypes, "WinDLL"):
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: K32(), raising=False)
        monkeypatch.setattr(ctypes, "get_last_error", lambda: 0, raising=False)
    else:                                              # on Windows: never call the real thing in a test
        monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: K32())
    from ctypes import wintypes                         # noqa: F401 - importable everywhere
    b = P.WindowsBackend()
    b.acquire()
    names = [c[0] for c in calls]
    assert names == ["PowerCreateRequest", "PowerSetRequest", "SetThreadExecutionState"]
    assert calls[1][1] == (77, 1)                       # PowerRequestSystemRequired
    assert calls[2][1] == (0x80000001,)                 # ES_CONTINUOUS | ES_SYSTEM_REQUIRED (display may sleep)
    assert b.how == "Windows PowerSetRequest + SetThreadExecutionState"
    calls.clear()
    b.release()
    assert [c[0] for c in calls] == ["PowerClearRequest", "CloseHandle", "SetThreadExecutionState"]


def test_windows_verify_reads_powercfg(monkeypatch):
    out = "SYSTEM:\n[PROCESS] \\Device\\HarddiskVolume3\\Program Files\\CCTVBridge\\python\\pythonw.exe\n" \
          "CCTV Bridge: sending cameras to the CCTV portal\nAWAYMODE:\nNone.\n"
    monkeypatch.setattr(P.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert P.WindowsBackend().verify() is True
    monkeypatch.setattr(P.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "admin needed"))
    assert P.WindowsBackend().verify() is None


# ------------------------------------------------------------ lid close on charger (Windows)
def test_lid_on_saves_before_change_and_off_restores(tmp_path):
    plan = FakePlan(values={"aaaa": 1})                 # 1 = Sleep
    g = guard(tmp_path, plan=plan)
    g.step(1000)
    assert plan.writes == []                            # no config yet: lid left alone
    g.set_wanted(lid=True)
    g.step(1001)
    assert plan.writes == [("aaaa", 0)] and plan.applied == ["aaaa"]
    saved = json.loads((tmp_path / "lid_guard.json").read_text())
    assert saved["schemes"] == {"aaaa": 1}
    assert g.report()["lid_guard"] == "on"
    g.step(1001 + 61)                                   # re-check: already Do nothing, nothing written
    assert plan.writes == [("aaaa", 0)]
    g.set_wanted(lid=False)
    g.step(1100)
    assert plan.writes[-1] == ("aaaa", 1) and plan.ac["aaaa"] == 1
    assert not (tmp_path / "lid_guard.json").exists() and g.report()["lid_guard"] == "off"


def test_lid_restore_keeps_a_value_somebody_changed(tmp_path):
    plan = FakePlan(values={"aaaa": 1})
    lid = P.LidGuard(tmp_path, "windows", plan)
    lid.enable()
    plan.ac["aaaa"] = 3                                 # owner set "Shut down" by hand meanwhile
    lid.disable()
    assert plan.ac["aaaa"] == 3 and not lid.file.exists()


def test_lid_new_power_plan_also_remembered(tmp_path):
    plan = FakePlan(values={"aaaa": 1, "bbbb": 2})
    lid = P.LidGuard(tmp_path, "windows", plan)
    lid.enable()
    plan.active = "bbbb"                                # owner switched power plan
    lid.enable()
    assert json.loads(lid.file.read_text())["schemes"] == {"aaaa": 1, "bbbb": 2}
    lid.disable()
    assert plan.ac == {"aaaa": 1, "bbbb": 2}


def test_lid_already_do_nothing_is_not_remembered(tmp_path):
    plan = FakePlan(values={"aaaa": 0})
    lid = P.LidGuard(tmp_path, "windows", plan)
    lid.enable()
    assert plan.writes == [] and not lid.file.exists() and lid.state == "on"
    lid.disable()
    assert plan.ac["aaaa"] == 0


def test_lid_restored_at_start_when_turned_off_while_bridge_was_down(tmp_path):
    (tmp_path / "lid_guard.json").write_text(json.dumps({"schemes": {"aaaa": 1}}))
    plan = FakePlan(values={"aaaa": 0})
    g = guard(tmp_path, plan=plan)
    g.set_wanted(lid=False)
    g.step(1000)
    assert plan.ac["aaaa"] == 1 and not (tmp_path / "lid_guard.json").exists()


def test_lid_failure_reported(tmp_path):
    class Broken(FakePlan):
        def active_scheme(self):
            raise OSError("PowerGetActiveScheme error 5")
    lid = P.LidGuard(tmp_path, "windows", Broken())
    lid.enable()
    assert lid.state == "failed" and "error 5" in lid.reason


def test_lid_unsupported_off_windows(tmp_path):
    for kind in ("macos", "linux"):
        lid = P.LidGuard(tmp_path, kind, FakePlan())
        lid.enable()
        assert lid.state == "unsupported"


def test_unpair_restores_lid(tmp_path):
    plan = FakePlan(values={"aaaa": 2})                 # 2 = Hibernate
    g = guard(tmp_path, plan=plan)
    g.set_wanted(awake=True, lid=True)
    g.step(1000)
    assert plan.ac["aaaa"] == 0
    g.set_wanted(awake=False, lid=False)                # Agent._unpair
    g.step(1001)
    assert plan.ac["aaaa"] == 2 and not g.held


def test_never_touches_battery_settings():
    """Only AC functions of powrprof.dll are named anywhere in the bridge (DC = battery is never read or written)."""
    import inspect
    src = inspect.getsource(P)
    for dc in ("PowerWriteDCValueIndex", "PowerReadDCValueIndex", "setdcvalueindex", "SetDCValue"):
        assert dc.lower() not in src.lower()
    assert "PowerWriteACValueIndex" in src and "setacvalueindex" in src


def test_uninstaller_gets_restore_step_once(tmp_path):
    old = ("$ErrorActionPreference = 'SilentlyContinue'\r\nStop-ScheduledTask -TaskName 'CCTV Bridge'\r\n"
           "Get-CimInstance Win32_Process | Stop-Process\r\nStart-Sleep 3\r\nRemove-Item 'C:\\x' -Recurse\r\n")
    (tmp_path / "uninstall.ps1").write_bytes(b"\xef\xbb\xbf" + old.encode())
    assert P.patch_uninstaller(tmp_path) is True
    raw = (tmp_path / "uninstall.ps1").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    assert text.index("Stop-Process") < text.index(P.UNINSTALL_MARK) < text.index("Start-Sleep 3")
    assert "setacvalueindex" in text and "setdcvalueindex" not in text and "\r\n" in text
    assert P.patch_uninstaller(tmp_path) is False       # once
    assert P.patch_uninstaller(None) is False


def test_lid_option_patches_uninstaller(tmp_path):
    (tmp_path / "uninstall.ps1").write_text("Stop-ScheduledTask\nStart-Sleep 3\n")
    g = guard(tmp_path, app=tmp_path)
    g.set_wanted(lid=True)
    g.step(1000)
    assert P.UNINSTALL_MARK in (tmp_path / "uninstall.ps1").read_text()


# ------------------------------------------------------------ battery + sleep detection
def test_battery_in_report(tmp_path):
    g = guard(tmp_path, bat=(True, True))
    g.step(1000)
    r = g.report()
    assert r["has_battery"] is True and r["on_battery"] is True


def test_computer_was_asleep(tmp_path, caplog):
    clock = {"s": 100.0}
    g = guard(tmp_path, susp=clock)
    g.step(1000)
    clock["s"] += 2                                      # small hiccup: not sleep
    g.step(1005)
    assert g.last_sleep is None
    clock["s"] += 9000                                   # 2.5 h asleep
    with caplog.at_level("WARNING", logger="cctv-bridge"):
        g.step(20000)
    r = g.report()
    assert g.last_sleep["sec"] == 9000 and r["last_sleep_from"] < r["last_sleep_to"]
    assert any("Computer was asleep from" in m and "2 h 30 min" in m for m in caplog.messages)


def test_suspended_seconds_on_this_machine():
    v = P.suspended_seconds()
    assert v is None or v >= -1


def test_agent_wants_awake_only_with_cameras(tmp_path, monkeypatch):
    """Agent glue: keep_awake + camera count + lid only once a config is known."""
    try:
        from cctvbridge import agent as A
    except ImportError:
        from bridge.cctvbridge import agent as A
    seen = []

    class Ag:
        settings = {"keep_awake": True, "lid_guard": True}
        config = {}
        power = type("Pw", (), {"set_wanted": lambda self, **k: seen.append(k)})()
    A.Agent._power_wanted(Ag, 3)
    assert seen[-1] == {"awake": True, "lid": None}      # no config yet: lid left alone
    Ag.config = {"version": 4}
    A.Agent._power_wanted(Ag, 0)
    assert seen[-1] == {"awake": False, "lid": True}
    Ag.settings = {"keep_awake": False, "lid_guard": False}
    A.Agent._power_wanted(Ag, 5)
    assert seen[-1] == {"awake": False, "lid": False}


# ------------------------------------------------------------ after the independent review
def test_partial_restore_keeps_the_record_and_retries(tmp_path):
    class Flaky(FakePlan):
        broken = True

        def write_ac(self, scheme, value):
            if scheme == "bbbb" and self.broken:
                raise OSError("PowerWriteACValueIndex error 5")
            super().write_ac(scheme, value)
    plan = Flaky(values={"aaaa": 1, "bbbb": 2})
    (tmp_path / "lid_guard.json").write_text(json.dumps({"schemes": {"aaaa": 1, "bbbb": 2}}))
    plan.ac = {"aaaa": 0, "bbbb": 0}
    g = guard(tmp_path, plan=plan)
    g.set_wanted(lid=False)
    g.step(1000)
    assert plan.ac["aaaa"] == 1 and g.report()["lid_guard"] == "failed"
    assert json.loads((tmp_path / "lid_guard.json").read_text())["schemes"] == {"bbbb": 2}   # record kept
    g.step(1005)                                        # not every tick
    plan.broken = False
    g.step(1000 + 61)                                   # re-check: restored now
    assert plan.ac["bbbb"] == 2 and not (tmp_path / "lid_guard.json").exists() and g.report()["lid_guard"] == "off"


def test_windows_execution_state_alone_counts_as_held(monkeypatch):
    import ctypes
    calls = []

    class Fn:
        def __init__(self, name, ret):
            self.name, self.ret, self.restype, self.argtypes = name, ret, None, None

        def __call__(self, *a):
            calls.append(self.name)
            return self.ret

    class K32:
        PowerCreateRequest = Fn("PowerCreateRequest", 0)            # refused
        PowerSetRequest = Fn("PowerSetRequest", 1)
        PowerClearRequest = Fn("PowerClearRequest", 1)
        CloseHandle = Fn("CloseHandle", 1)
        SetThreadExecutionState = Fn("SetThreadExecutionState", 0x80000000)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: K32(), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 5, raising=False)
    b = P.WindowsBackend()
    b.acquire()                                          # no exception: STES holds
    assert "SetThreadExecutionState only" in b.how
    calls.clear()
    b.release()
    assert calls == ["SetThreadExecutionState"]          # cleared again with the last camera
