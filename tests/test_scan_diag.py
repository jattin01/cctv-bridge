"""Scan diagnostics: what was scanned, who answered, other devices seen, and the reason when nothing was found."""
import ipaddress

import pytest

from cctvbridge import discovery as d


def wifi(ip="192.168.1.23", prefix=24, kind="wifi"):
    return {"ip": ip, "prefix": prefix, "type": kind, "iface": "wlan0", "route": True}


def test_android_addresses_from_the_app(monkeypatch):
    monkeypatch.setenv("CCTV_BRIDGE_LAN_IPS", "192.168.1.23/24/wifi,10.71.4.9/30/mobile")
    got = d._env_addresses()
    assert got[0] == {"ip": "192.168.1.23", "prefix": 24, "type": "wifi", "iface": ""}
    assert got[1]["type"] == "mobile"
    monkeypatch.setenv("CCTV_BRIDGE_LAN_IPS", "192.168.0.5")                 # apps before 2.1.1
    assert d._env_addresses() == [{"ip": "192.168.0.5", "prefix": None, "type": "wifi", "iface": ""}]


@pytest.mark.parametrize("name,kind", [("wlan0", "wifi"), ("Wi-Fi 2", "wifi"), ("eth0", "ethernet"), ("enp3s0", "ethernet"),
                                       ("Ethernet", "ethernet"), ("rmnet_data0", "mobile"), ("ccmni1", "mobile"),
                                       ("utun4", "vpn"), ("docker0", "virtual"), ("br-1a2b", "virtual"), ("p2p0", "virtual")])
def test_interface_kinds(name, kind):
    assert d.iface_type(name) == kind


def test_mac_hardware_port_names_win():
    assert d.iface_type("en0", {"en0": "Wi-Fi"}) == "wifi"
    assert d.iface_type("en5", {"en5": "USB 10/100/1000 LAN"}) == "ethernet"


def test_networks_skip_mobile_data_and_scan_the_real_subnet():
    addrs = [wifi("192.168.1.23", 24), wifi("10.71.4.9", 30, "mobile"), wifi("100.76.42.90", 32, "vpn"),
             wifi("192.168.4.7", 23, "ethernet"), wifi("10.0.5.9", 16, "ethernet")]
    nets = [str(n) for n in d.networks({}, addrs)]
    assert nets == ["192.168.1.0/24", "192.168.4.0/23", "10.0.5.0/24"]
    assert [str(n) for n in d.networks({"discovery": {"subnets": ["192.168.9.0/24"]}}, addrs)] == ["192.168.9.0/24"]


def _diag(addrs, nets, android=False, **kw):
    base = dict(ports=[554, 80], hosts=len(nets) * 253, answered=0, open_hosts=0, onvif_tried=bool(nets),
                onvif_replies=0, cameras=0, others=[], others_total=0, duration=13.2, android=android)
    base.update(kw)
    return d.diagnose(addrs, [ipaddress.ip_network(n) for n in nets], **base)


def test_summary_in_plain_words():
    g = _diag([wifi()], ["192.168.1.0/24"], android=True, answered=6, open_hosts=4)
    assert g["summary"] == ("Scanned 192.168.1.0/24 from this phone (192.168.1.23, Wi-Fi). "
                            "6 device(s) answered, no camera or DVR among them.")
    assert g["problems"] == [] and g["platform"] == "android" and g["duration_sec"] == 13.2
    assert g["networks"] == ["192.168.1.0/24"] and g["ports"] == [554, 80] and g["onvif"] == {"tried": True, "replies": 0}


def test_phone_only_on_mobile_data():
    g = _diag([wifi("10.71.4.9", 30, "mobile")], [], android=True)
    assert [p["code"] for p in g["problems"]] == ["mobile_only"]
    assert "Turn on Wi-Fi" in g["problems"][0]["text"] and "10.71.4.9" in g["problems"][0]["text"]
    assert g["summary"] == g["problems"][0]["text"]


def test_computer_with_cgnat_address_only():
    g = _diag([wifi("100.70.1.2", 10, "ethernet")], [])
    assert g["problems"][0]["code"] == "mobile_only"


def test_no_private_network():
    g = _diag([wifi("85.10.1.2", 24, "ethernet")], [])
    assert g["problems"][0]["code"] == "no_network"


def test_nobody_answered_on_a_phone_means_isolation_or_other_wifi():
    g = _diag([wifi()], ["192.168.1.0/24"], android=True)
    assert g["problems"][0]["code"] == "no_answer"
    assert "isolation" in g["problems"][0]["text"] and "not on the DVR's Wi-Fi" in g["problems"][0]["text"]
    assert g["summary"].endswith("No device answered.")


def test_only_the_router_answered():
    assert _diag([wifi()], ["192.168.1.0/24"], answered=1)["problems"][0]["code"] == "few_answer"


def test_big_network_is_mentioned():
    g = _diag([wifi("10.0.5.9", 16, "ethernet")], ["10.0.5.0/24"], answered=8)
    assert [p["code"] for p in g["problems"]] == ["big_network"]


def test_scan_reports_other_devices_and_counts(monkeypatch):
    monkeypatch.setattr(d, "addresses", lambda cache_sec=0: [wifi("192.168.1.23", 24)])
    monkeypatch.setattr(d.onvif, "discover", lambda ip, wait=3.0: {})
    monkeypatch.setattr(d, "ipwebcam", lambda ip, port=8080: None)
    monkeypatch.setattr(d, "web_title", lambda ip, port: "")
    monkeypatch.setattr(d, "web_label", lambda ip, port=80: "WEB SERVICE" if ip.endswith(".64") else "")
    monkeypatch.setattr(d, "host_name", lambda ip: "")
    monkeypatch.setattr(d, "mac_of", lambda ip: "")
    lan = {f"192.168.1.{i}": [80] for i in range(100, 140)}               # 40 PCs / printers with a web page
    lan["192.168.1.64"] = [80, 6036]                                        # DVR with an unusual RTSP port
    lan["192.168.1.70"] = [554, 80]                                         # a real camera

    def probe(ip, port, timeout=0.6):
        if port in lan.get(ip, []):
            return "open"
        return "refused" if ip in ("192.168.1.1", "192.168.1.2") else ""
    monkeypatch.setattr(d, "probe", probe)
    found, g = d.scan_with_diag({"discovery": {"ports": [554, 80], "onvif": True}})
    assert [f["host"] for f in found] == ["192.168.1.70"]
    assert g["answered"] == 2 + 40 + 2 and g["open_hosts"] == 42 and g["cameras"] == 1
    assert g["others_total"] == 41 and len(g["others"]) == d.MAX_OTHERS
    dvr = next(o for o in g["others"] if o["host"] == "192.168.1.64")
    assert dvr["ports"] == [80] and dvr["web"] == "WEB SERVICE" and dvr["maybe_camera"] is True
    assert g["hosts_scanned"] == 253 and g["networks"] == ["192.168.1.0/24"]


def test_scan_result_stays_backward_compatible(monkeypatch):
    """The scan command keeps devices + message and adds diag."""
    from cctvbridge import agent as ag
    fake = type("A", (), {})()
    fake.settings, fake.registry, fake.local, fake.home = {}, None, type("L", (), {"save": lambda s, h: None})(), None
    fake.scanning = False
    monkeypatch.setattr(d, "scan_with_diag", lambda s, r=None, progress=None: ([{"host": "x"}], {"summary": "s"}))
    found = ag.Agent.scan(fake)
    assert found == [{"host": "x"}] and fake.last_diag == {"summary": "s"} and fake.pending_discovered == found
