"""Android Wi-Fi binding: LAN connections go to the Wi-Fi when mobile data is the default network (8 Dec: a phone
switched to mobile data and all 8 DVR channels timed out). The binder stands in for the app's Network.bindSocket."""
import socket
import threading

import pytest

from cctvbridge import channels as chn
from cctvbridge import netbind
from cctvbridge import profiles as prof

from test_channels import PASSWORD, USER, FakeDvr


@pytest.fixture
def binder(monkeypatch):
    bound = []
    monkeypatch.setattr(netbind, "_binder", lambda fd: bound.append(fd) or True)
    monkeypatch.setattr(netbind, "_state", dict(netbind._state))
    netbind.install()
    return bound


def wifi(default: str, state: str = "ok", ssid: str = "Home", camera_ssid: str = "Home"):
    netbind.set_state({"wifi": True, "default": default, "state": state, "ssid": ssid, "camera_ssid": camera_ssid})


@pytest.mark.parametrize("host,lan", [("192.168.0.102", True), ("10.1.2.3", True), ("172.16.5.5", True),
                                      ("169.254.1.1", True), ("239.255.255.250", True), ("8.8.8.8", False),
                                      ("100.72.1.1", False), ("127.0.0.1", False), ("cctv.example.com", False),
                                      ("fe80::1", False)])
def test_is_lan(host, lan):
    assert netbind.is_lan(host) is lan


def test_not_active_while_wifi_is_default(binder):
    wifi("wifi")
    assert not netbind.active()
    wifi("ethernet")
    assert not netbind.active()
    wifi("cellular")
    assert netbind.active()
    netbind.set_state({"wifi": False, "default": "cellular", "state": "left"})
    assert not netbind.active()                       # no Wi-Fi at all: nothing to bind to


def test_lan_connect_is_bound_only_when_mobile_is_default(binder, monkeypatch):
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(4)
    port = srv.getsockname()[1]
    monkeypatch.setattr(netbind, "is_lan", lambda h: h == "127.0.0.1")
    try:
        wifi("wifi")
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        assert binder == []                           # Wi-Fi default: untouched (the normal case)
        wifi("cellular")
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        assert len(binder) == 1                       # mobile default: bound to the Wi-Fi before connect
    finally:
        srv.close()


def test_public_addresses_are_never_bound(binder):
    wifi("cellular")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 53))                    # UDP connect sends nothing
    finally:
        s.close()
    assert binder == []


def test_multicast_sendto_bound_once(binder):
    wifi("cellular")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(3):
            try:
                s.sendto(b"probe", ("239.255.255.250", 3702))
            except OSError:
                pass                                  # no multicast route on the test machine
    finally:
        s.close()
    assert len(binder) == 1


def test_bind_failure_falls_back_to_a_normal_connect(monkeypatch):
    monkeypatch.setattr(netbind, "_binder", lambda fd: (_ for _ in ()).throw(RuntimeError("network gone")))
    monkeypatch.setattr(netbind, "_state", dict(netbind._state))
    monkeypatch.setattr(netbind, "is_lan", lambda h: h == "127.0.0.1")
    netbind.install()
    wifi("cellular")
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
    try:
        socket.create_connection(("127.0.0.1", srv.getsockname()[1]), timeout=2).close()
    finally:
        srv.close()


def test_relay_not_used_on_wifi(binder):
    wifi("wifi")
    url = "rtsp://admin:pw@192.168.0.102:554/Streaming/Channels/102"
    assert netbind.relay_for(url) == (url, None)


def test_relay_carries_rtsp_digest_login(binder, monkeypatch):
    """FFmpeg's camera connection through the relay: login (Digest over the rewritten address) and channels work."""
    monkeypatch.setattr(chn, "_http_get", lambda *a, **k: None)
    dvr = FakeDvr(4)
    monkeypatch.setattr(netbind, "is_lan", lambda h: h == "127.0.0.1")
    wifi("cellular")
    url = f"rtsp://{USER}:{PASSWORD}@127.0.0.1:{dvr.port}/Streaming/Channels/102"
    try:
        local, relay = netbind.relay_for(url)
        assert relay is not None and local != url
        assert local.startswith(f"rtsp://{USER}:{PASSWORD}@127.0.0.1:{relay.local_port}/Streaming/Channels/102")
        assert chn.describe(local, USER, PASSWORD) == 200
        bad = local.replace("/102", "/902")
        assert chn.describe(bad, USER, PASSWORD) == 404
        relay.close()
    finally:
        dvr.close()
    assert len(binder) >= 2                           # every camera connection went out bound to the Wi-Fi


def test_wifi_report():
    netbind.set_state({"wifi": True, "default": "wifi", "state": "ok", "ssid": '"Home 5G"', "camera_ssid": "Home 5G"})
    assert netbind.wifi_report() == {"wifi_state": "ok", "wifi_ssid": "Home 5G"}
    netbind.set_state({"wifi": False, "default": "cellular", "state": "left", "ssid": "", "camera_ssid": "Home 5G"})
    assert netbind.wifi_report() == {"wifi_state": "left", "wifi_ssid": "Home 5G"}
    netbind.set_state({"wifi": False, "default": "cellular", "state": "off", "ssid": "<unknown ssid>", "camera_ssid": ""})
    assert netbind.wifi_report() == {"wifi_state": "off"}
    netbind.set_state({"state": ""})
    assert netbind.wifi_report() == {}


def test_relay_survives_many_connections(binder, monkeypatch):
    """HTTP video opens several connections: each one is relayed."""
    srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(8)

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                c.sendall(c.recv(100).upper())
    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(netbind, "is_lan", lambda h: h == "127.0.0.1")
    wifi("cellular")
    local, relay = netbind.relay_for(f"http://127.0.0.1:{srv.getsockname()[1]}/video")
    try:
        port = int(local.split(":")[2].split("/")[0])
        for word in (b"one", b"two", b"three"):
            with socket.create_connection(("127.0.0.1", port), timeout=3) as c:
                c.sendall(word)
                assert c.recv(100) == word.upper()
    finally:
        relay.close()
        srv.close()


def test_channel_names_hikvision(monkeypatch):
    class Resp:
        def __init__(self, text):
            self.status_code, self.text, self.headers = 200, text, {}
    xml = ("<VideoInputChannelList>"
           "<VideoInputChannel><id>1</id><name>Gate &amp; Road</name></VideoInputChannel>"
           "<VideoInputChannel><id>2</id><name>Camera 02</name></VideoInputChannel>"
           "<VideoInputChannel><id>3</id><name>  Back\tdoor </name></VideoInputChannel>"
           "<VideoInputChannel><id>4</id><name><![CDATA[x]]></name></VideoInputChannel>"
           "</VideoInputChannelList>")
    monkeypatch.setattr(chn, "_http_get", lambda url, *a, **k: Resp(xml) if "inputs" in url else None)
    assert chn.names(prof.get("hikvision"), "10.0.0.5", 80, USER, PASSWORD) == {"1": "Gate & Road", "3": "Back door"}


def test_channel_names_dahua(monkeypatch):
    class Resp:
        status_code, headers = 200, {}
        text = "table.ChannelTitle[0].Name=Shop\r\ntable.ChannelTitle[1].Name=Channel2\r\ntable.ChannelTitle[2].Name=Cash <b>desk</b>\r\n"
    monkeypatch.setattr(chn, "_http_get", lambda *a, **k: Resp())
    assert chn.names(prof.get("dahua"), "10.0.0.6", 80, USER, PASSWORD) == {"1": "Shop", "3": "Cash desk"}


def test_channel_names_other_makes_and_errors(monkeypatch):
    monkeypatch.setattr(chn, "_http_get", lambda *a, **k: None)
    assert chn.names(prof.get("hikvision"), "10.0.0.5", 80, USER, PASSWORD) == {}
    assert chn.names(prof.get("onvif"), "10.0.0.5", 80, USER, PASSWORD) == {}
