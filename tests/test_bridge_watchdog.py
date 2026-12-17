"""Bridge 2.7.0 connection watchdog: restarts itself when the portal has not been reached for a while."""
import json
import threading
from types import SimpleNamespace

import pytest

from cctvbridge import watchdog as wd
from cctvbridge.watchdog import Watchdog, limit_sec, reason

REAL_HARD_STOP = Watchdog._hard_stop
REAL_NET_CHECK = wd.net_check


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_agent(tmp_path, settings=None, paired=True):
    ag = SimpleNamespace(home=tmp_path, settings=settings if settings is not None else {"watchdog_min": 5},
                         ident=SimpleNamespace(paired=paired, server="https://portal.example"),
                         last_heartbeat=0.0, stop=threading.Event(), codes=[])
    ag.shutdown = lambda code=0: (ag.codes.append(code), ag.stop.set())
    return ag


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(wd, "net_check", lambda server, timeout=5.0: {"dns": True, "tcp": True, "https": 200})
    monkeypatch.setattr(wd.Watchdog, "_hard_stop", lambda self, code: None)


def test_limit_doubles_and_caps():
    assert limit_sec({"watchdog_min": 5}, 0) == 300
    assert limit_sec({"watchdog_min": 5}, 1) == 600
    assert limit_sec({"watchdog_min": 5}, 3) == 2400
    assert limit_sec({"watchdog_min": 5}, 9) == 3600
    assert limit_sec({"watchdog_min": 0}, 0) == 0
    assert limit_sec({}, 0) == 300
    assert limit_sec({"watchdog_min": "x"}, 0) == 300
    assert limit_sec({"watchdog_min": 0.1}, 0) == 60          # never faster than once a minute


def test_reason_texts():
    assert "internet" in reason({"dns": "gaierror"})
    assert "firewall" in reason({"dns": True, "tcp": "timeout"})
    assert "stuck" in reason({"dns": True, "tcp": True, "https": 200})
    assert "502" in reason({"dns": True, "tcp": True, "https": 502})


def test_healthy_bridge_never_restarts(tmp_path):
    c = Clock()
    ag = make_agent(tmp_path)
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: tmp_path)
    for i in range(100):
        c.t += 15
        ag.last_heartbeat = c.t - 10
        assert w.check() == ""
    assert ag.codes == []


def test_restarts_after_five_minutes_without_portal(tmp_path):
    c = Clock()
    ag = make_agent(tmp_path)
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: tmp_path)
    ag.last_heartbeat = c.t
    c.t += 299
    assert w.check() == ""
    c.t += 2
    assert w.check() == "restart"
    assert ag.codes == [3]
    st = json.loads((tmp_path / "watchdog.json").read_text())
    assert st["restarts"] == 1 and st["down_since"] == 1000.0 and "stuck" in st["last"]["reason"]
    assert w.check() == ""                                    # fires once per process


def test_backoff_after_restart_and_back_report(tmp_path, caplog):
    c = Clock()
    ag = make_agent(tmp_path)
    (tmp_path / "watchdog.json").write_text(json.dumps({"restarts": 1, "down_since": 400.0,
                                                        "last": {"reason": "no internet"}}))
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: tmp_path)   # the restarted process
    c.t += 400
    assert w.check() == ""                                    # second wait is 10 min, not 5
    c.t += 201
    assert w.check() == "restart"
    assert json.loads((tmp_path / "watchdog.json").read_text())["restarts"] == 2
    # next process: the portal answers again
    ag2 = make_agent(tmp_path)
    w2 = Watchdog(ag2, clock=c, app_dir_fn=lambda: tmp_path)
    c.t += 20
    ag2.last_heartbeat = c.t
    with caplog.at_level("WARNING", logger="cctv-bridge"):
        assert w2.check() == "back"
    assert "restarted the bridge 2 time(s)" in caplog.text
    st = json.loads((tmp_path / "watchdog.json").read_text())
    assert st["restarts"] == 0 and st["down_since"] is None
    assert w2.report()["watchdog_restarts"] == 0


def test_off_when_setting_zero_unpaired_or_not_installed(tmp_path):
    c = Clock()
    ag = make_agent(tmp_path, {"watchdog_min": 0})
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: tmp_path)
    c.t += 99999
    assert w.check() == "" and ag.codes == []
    ag = make_agent(tmp_path, paired=False)
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: tmp_path)
    c.t += 99999
    assert w.check() == "" and ag.codes == []
    (tmp_path / "watchdog.json").unlink(missing_ok=True)
    ag = make_agent(tmp_path)
    w = Watchdog(ag, clock=c, app_dir_fn=lambda: None)        # run from source: only logs
    c.t += 301
    assert w.check() == "" and ag.codes == []


def test_hard_stop_ends_the_process_when_clean_exit_hangs(tmp_path, monkeypatch):
    monkeypatch.setattr(wd, "STOP_GRACE_SEC", 0)
    monkeypatch.setattr(wd.time, "sleep", lambda s: None)
    ended = []
    w = Watchdog(make_agent(tmp_path), exit_fn=ended.append, app_dir_fn=lambda: tmp_path)
    REAL_HARD_STOP(w, 3)
    assert ended == [3]


def test_net_check_reports_dns_failure():
    d = REAL_NET_CHECK("https://name.invalid", timeout=1)
    assert d["dns"] is not True and d["tcp"] is None and d["https"] is None
