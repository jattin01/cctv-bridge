"""Find cameras on the bridge's own network: ONVIF WS-Discovery + a quick port check + the device's web page
(to guess the make). Only private networks are scanned, at most /22 (1022 addresses) each."""
from __future__ import annotations

import concurrent.futures as cf
import ipaddress
import logging
import re
import socket
import time

from . import onvif
from . import profiles as prof

log = logging.getLogger("cctv-bridge")
DEFAULT_PORTS = [554, 8554, 80, 8000, 8080, 2020, 37777, 34567, 9000]
RTSP_PORTS = {554, 8554, 5543}


MOBILE_IFACE = re.compile(r"^(rmnet|ccmni|pdp|wwan|rev_rmnet|v4-rmnet|clat|seth_|radio)", re.I)
WIFI_IFACE = re.compile(r"^(wl|wifi|wi-fi|wlan|ath|ra\d|airport)", re.I)
ETH_IFACE = re.compile(r"^(eth|en[ospx]|ethernet|lan|br|end\d)", re.I)
CGNAT = ipaddress.ip_network("100.64.0.0/10")
_addr_cache: tuple[float, list[dict]] = (0.0, [])


def _env_addresses() -> list[dict]:
    """Addresses the Android app passes: "192.168.1.23/24/wifi,10.12.0.5/30/mobile" (older apps: "192.168.1.23")."""
    import os
    out = []
    for item in os.environ.get("CCTV_BRIDGE_LAN_IPS", "").split(","):
        parts = [x.strip() for x in item.strip().split("/")]
        if not parts or not parts[0]:
            continue
        prefix = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() and 8 <= int(parts[1]) <= 32 else None
        kind = (parts[2] if len(parts) > 2 else "wifi").lower() or "wifi"
        out.append({"ip": parts[0], "prefix": prefix, "type": kind, "iface": ""})
    return out


def _mac_ports() -> dict[str, str]:
    """macOS: device (en0) -> "Wi-Fi" / "Ethernet" / "Thunderbolt Bridge" from networksetup."""
    import subprocess
    import sys
    if sys.platform != "darwin":
        return {}
    try:
        text = subprocess.run(["networksetup", "-listallhardwareports"], capture_output=True, text=True, timeout=4).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    out, port = {}, ""
    for line in text.splitlines():
        if line.startswith("Hardware Port:"):
            port = line.split(":", 1)[1].strip()
        elif line.startswith("Device:") and port:
            out[line.split(":", 1)[1].strip()] = port
    return out


def iface_type(name: str, mac_ports: dict[str, str] | None = None) -> str:
    """wifi / ethernet / mobile / vpn / other, from the interface name."""
    label = (mac_ports or {}).get(name, "")
    if label:
        lo = label.lower()
        return "wifi" if "wi-fi" in lo or "airport" in lo else "ethernet" if "ethernet" in lo or "lan" in lo else "other"
    if MOBILE_IFACE.match(name):
        return "mobile"
    if re.match(r"^(utun|tun|tap|ppp|wg|tailscale|zt|ipsec|vpn)", name, re.I):
        return "vpn"
    if re.match(r"^(docker|br-|p2p|veth|virbr|vmnet|vboxnet|bridge\d|llw|awdl|anpi|ap\d|vethernet)", name, re.I):
        return "virtual"
    if WIFI_IFACE.match(name):
        return "wifi"
    if ETH_IFACE.match(name):
        return "ethernet"
    return "other"


def addresses(cache_sec: float = 0) -> list[dict]:
    """IPv4 addresses of this machine: [{ip, prefix, type (wifi/ethernet/mobile/vpn/virtual/other), iface}]
    (loopback and link-local left out). On Android the app says which ones are Wi-Fi / Ethernet / mobile data."""
    global _addr_cache
    if cache_sec and time.time() - _addr_cache[0] < cache_sec:
        return [dict(a) for a in _addr_cache[1]]
    out: list[dict] = _env_addresses()
    android = bool(out) or _is_android()
    try:
        import psutil
        ports = _mac_ports()
        for name, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family == socket.AF_INET:
                    prefix = None
                    try:
                        prefix = ipaddress.ip_network(f"0.0.0.0/{a.netmask}").prefixlen if a.netmask else None
                    except ValueError:
                        pass
                    out.append({"ip": a.address, "prefix": prefix, "type": iface_type(name, ports), "iface": name[:30]})
    except Exception:  # noqa: BLE001 - psutil is optional (or not allowed on Android)
        pass
    t = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        t.connect(("192.0.2.1", 80))                    # TEST-NET: no packet is sent, only the route is chosen
        out.append({"ip": t.getsockname()[0], "prefix": None, "type": "mobile" if android else "other", "iface": "",
                    "route": True})
    except OSError:
        pass
    finally:
        t.close()
    seen: dict[str, dict] = {}
    for a in out:
        ip = a["ip"]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if addr.version != 4 or addr.is_loopback or ip.startswith("169.254."):
            continue
        if ip in seen:                                   # first (most exact) wins, keep a known prefix / route flag
            old = seen[ip]
            old["prefix"] = old["prefix"] or a.get("prefix")
            old["route"] = old.get("route") or a.get("route", False)
            if old["type"] in ("other", "mobile") and a["type"] in ("wifi", "ethernet") and not android:
                old["type"] = a["type"]
            continue
        seen[ip] = {"ip": ip, "prefix": a.get("prefix"), "type": a["type"], "iface": a.get("iface", ""),
                    "route": bool(a.get("route"))}
    res = sorted(seen.values(), key=lambda a: (not a["route"], a["type"] in ("mobile", "vpn", "virtual")))
    _addr_cache = (time.time(), res)
    return [dict(a) for a in res]


def _is_android() -> bool:
    import os
    return "android" in os.environ.get("CCTV_BRIDGE_OS", "").lower() or "ANDROID_ROOT" in os.environ


def lan_usable(a: dict) -> bool:
    """A private address on a network that can hold cameras (not mobile data / CGNAT / VPN / virtual)."""
    try:
        addr = ipaddress.ip_address(a["ip"])
    except ValueError:
        return False
    return addr.is_private and addr not in CGNAT and a.get("type") not in ("mobile", "vpn", "virtual")


def local_ips() -> list[str]:
    """IPv4 addresses of this machine on private networks (the one with the default route first)."""
    return [a["ip"] for a in addresses() if lan_usable(a)]


def networks(settings: dict, addrs: list[dict] | None = None) -> list[ipaddress.IPv4Network]:
    """Networks to scan: the subnets set in the portal, else each LAN address's own network (a /22 or /23 is
    scanned whole; a bigger one only its /24 around this machine)."""
    given = (settings.get("discovery") or {}).get("subnets") or []
    nets = []
    for s in given:
        n = ipaddress.ip_network(s, strict=False)
        if n.is_private and n.prefixlen >= 22:
            nets.append(n)
    if not nets:
        for a in (addrs if addrs is not None else addresses()):
            if lan_usable(a):
                p = a.get("prefix") or 24
                nets.append(ipaddress.ip_network(f"{a['ip']}/{p if 22 <= p <= 30 else 24}", strict=False))
    return list(dict.fromkeys(nets))


def port_open(ip: str, port: int, timeout: float = 0.6) -> bool:
    return probe(ip, port, timeout) == "open"


def probe(ip: str, port: int, timeout: float = 0.6) -> str:
    """open / refused (the device is there, nothing listens on that port) / "" (no answer)."""
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return "open"
    except ConnectionRefusedError:
        return "refused"
    except OSError:
        return ""


def web_title(ip: str, port: int) -> str:
    import requests
    try:
        r = requests.get(f"http://{ip}:{port}/", timeout=2.5, allow_redirects=True)
        t = re.search(r"<title>([^<]{0,120})", r.text, re.I)
        return ((t.group(1) if t else "") + " " + r.headers.get("Server", "") + " " + r.text[:3000]).lower()
    except Exception:  # noqa: BLE001
        return ""


CAMERA_HINT_PORTS = {37777, 34567, 8000, 2020, 9000}
CAMERA_WORDS = re.compile(r"dvr|nvr|xvr|ipc|camera|cctv|hikvision|dahua|cp ?plus|uniview|netsurveillance|webs|web ?service|"
                          r"surveillance|hi3|xmeye|tvt|godrej|honeywell|prama|imou|ezviz|tapo|reolink", re.I)


def web_label(ip: str, port: int = 80) -> str:
    """The device's web page title or server name ("EPSON HTTP Server", "WEB SERVICE"), to tell devices apart."""
    import requests
    try:
        r = requests.get(f"http://{ip}:{port}/", timeout=2.5, allow_redirects=False)
    except Exception:  # noqa: BLE001
        return ""
    t = re.search(r"<title>\s*([^<]{1,80})", r.text[:20000], re.I)
    label = (t.group(1).strip() if t else "") or r.headers.get("Server", "")
    return re.sub(r"\s+", " ", label)[:60]
MAX_OTHERS = 30
TYPE_LABEL = {"wifi": "Wi-Fi", "ethernet": "Ethernet", "mobile": "mobile data", "vpn": "VPN", "virtual": "virtual",
              "other": "network"}


def _ipkey(x: str) -> tuple:
    try:
        return tuple(int(n) for n in x.split("."))
    except ValueError:
        return (999,)


def scan(settings: dict, registry=None, progress=None) -> list[dict]:
    """[{host, ports, onvif, xaddrs, name, hardware, guess, kind}] for the bridge's networks (about a minute)."""
    return scan_with_diag(settings, registry, progress)[0]


def scan_with_diag(settings: dict, registry=None, progress=None) -> tuple[list[dict], dict]:
    """Like scan(), plus what was scanned and the likely reason when nothing was found (see diagnose())."""
    t0 = time.time()
    disc = settings.get("discovery") or {}
    ports = sorted(set(disc.get("ports") or DEFAULT_PORTS))
    addrs = addresses()
    me = {a["ip"] for a in addrs}
    nets = networks(settings, addrs)
    if progress:
        progress(f"Scanning {', '.join(map(str, nets)) or 'no private network found'}")
    found_onvif: dict[str, dict] = {}
    onvif_tried = bool(disc.get("onvif", True)) and bool(nets)
    if onvif_tried:
        for ip in [a["ip"] for a in addrs if lan_usable(a)] or [""]:
            found_onvif.update(onvif.discover(ip, wait=3.0))
    hosts = [str(h) for n in nets for h in n.hosts() if str(h) not in me]
    open_ports: dict[str, list[int]] = {}
    alive: set[str] = set()
    with cf.ThreadPoolExecutor(max_workers=128) as ex:
        futs = {ex.submit(probe, h, p): (h, p) for h in hosts for p in ports}
        for f in cf.as_completed(futs):
            r = f.result()
            if r:
                h, p = futs[f]
                alive.add(h)
                if r == "open":
                    open_ports.setdefault(h, []).append(p)
    out, others = [], []
    candidates = sorted(set(open_ports) | set(found_onvif), key=_ipkey)
    for h in candidates:
        ps = sorted(open_ports.get(h, []))
        ov = found_onvif.get(h) or {}
        phone = ipwebcam(h) if 8080 in ps else None
        if not ov and not (RTSP_PORTS & set(ps)) and not CAMERA_HINT_PORTS & set(ps) and not phone:
            others.append({"host": h, "ports": ps})            # a PC / printer / router, not a camera
            continue
        text = web_title(h, 80) if 80 in ps else ""
        guess = prof.guess(ps, text + " " + " ".join(ov.get("scopes", {}).values()).lower())
        is_phone = phone is not None
        if is_phone:
            guess = ["ipwebcam"]
        kind = "ipcam" if is_phone or "tapo" in guess else ("dvr" if {37777, 34567} & set(ps) else "ipcam")
        hw = (ov.get("scopes") or {}).get("hardware", "")
        if re.search(r"nvr|dvr|xvr", hw + " " + text, re.I):
            kind = "nvr" if "nvr" in (hw + text).lower() else "dvr"
        name = (ov.get("scopes") or {}).get("name", "") or (host_name(h) if is_phone else "")
        out.append({"host": h, "ports": ps, "onvif": bool(ov), "xaddrs": ov.get("xaddrs", [])[:4],
                    "name": name[:60], "hardware": hw[:60],
                    "guess": guess[:3], "kind": kind, "rtsp_port": next((p for p in ps if p in RTSP_PORTS), 554),
                    "mac": mac_of(h), "auth": phone["auth"] if phone else None, "thumb": (phone or {}).get("thumb", "")})
    cameras = len(out)
    for fn in getattr(registry, "discovery", []) or []:
        try:
            out.extend(fn(settings) or [])
        except Exception:  # noqa: BLE001
            log.exception("extension discovery failed")
    if disc.get("webcams"):
        out.extend(find_webcams())
    diag = diagnose(addrs, nets, ports, hosts=len(hosts), answered=len(alive | set(found_onvif)),
                    open_hosts=len(open_ports), onvif_tried=onvif_tried, onvif_replies=len(found_onvif),
                    cameras=cameras, others=_describe_others(others[:MAX_OTHERS]), others_total=len(others),
                    duration=time.time() - t0, subnets_given=bool(disc.get("subnets")))
    log.info("Scan done in %.0f s: %d device(s). %s", time.time() - t0, len(out), diag["summary"])
    return out, diag


def _describe_others(others: list[dict]) -> list[dict]:
    """Name (from the router / mDNS) and network card of the devices that are not cameras, a few seconds at most."""
    if not others:
        return []
    ex = cf.ThreadPoolExecutor(max_workers=16)
    try:
        names = {o["host"]: ex.submit(host_name, o["host"]) for o in others}
        macs = {o["host"]: ex.submit(mac_of, o["host"]) for o in others}
        webs = {o["host"]: ex.submit(web_label, o["host"], 80 if 80 in o["ports"] else 8080)
                for o in others if {80, 8080} & set(o["ports"])}
        cf.wait(list(names.values()) + list(macs.values()) + list(webs.values()), timeout=4)

        def got(f) -> str:
            return f.result() if f is not None and f.done() and not f.exception() else ""
        for o in others:
            o["name"], o["mac"], o["web"] = got(names[o["host"]]), got(macs[o["host"]]), got(webs.get(o["host"]))
            o["maybe_camera"] = bool(CAMERA_WORDS.search(o["web"] + " " + o["name"]))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return others


def diagnose(addrs: list[dict], nets: list, ports: list[int], hosts: int, answered: int, open_hosts: int,
             onvif_tried: bool, onvif_replies: int, cameras: int, others: list[dict], others_total: int,
             duration: float, subnets_given: bool = False, android: bool | None = None) -> dict:
    """What a scan looked at, and the likely reason when it found nothing (plain words, shown in the portal)."""
    android = _is_android() if android is None else android
    lan = [a for a in addrs if lan_usable(a)]
    problems: list[dict] = []

    def add(code: str, text: str) -> None:
        problems.append({"code": code, "text": text})

    where = "this phone" if android else "this computer"
    if not nets:
        mobile = [a for a in addrs if a.get("type") == "mobile" or _cgnat(a["ip"])]
        if mobile or android:
            add("mobile_only", f"{where.capitalize()} is only on mobile data"
                + (f" ({', '.join(a['ip'] for a in mobile[:2])})" if mobile else "")
                + ", not on a Wi-Fi or cable network, so there was nothing to scan. "
                + ("Turn on Wi-Fi and join the Wi-Fi of the router the DVR is cabled to." if android
                   else "Connect it to the router the DVR is cabled to."))
        else:
            add("no_network", f"{where.capitalize()} has no private network address (192.168.x.x, 10.x.x.x or "
                "172.16-31.x.x), so there was nothing to scan. Connect it to the router the DVR is cabled to.")
    elif answered == 0:
        add("no_answer", "No device on the network answered at all - not even the router. "
            + ("The Wi-Fi probably keeps devices apart (guest Wi-Fi, 'client isolation' or 'AP isolation'), or this "
               "phone is not on the DVR's Wi-Fi. Use the main Wi-Fi of the router the DVR is cabled to."
               if android else "A firewall on this computer, or a guest network that keeps devices apart, does this. "
               "Use the main network of the router the DVR is cabled to."))
    elif answered == 1 and cameras == 0:
        add("few_answer", "Only one device answered (probably the router itself). This looks like a guest Wi-Fi or a "
            "network that keeps devices apart; the DVR is probably on another network.")
    for a in lan:
        p = a.get("prefix")
        if p and p < 22 and not subnets_given:
            add("big_network", f"The network of {a['ip']} is bigger (/{p}) than what was scanned (only its /24). If the "
                "DVR's address is outside that range, type it by hand.")
    return {"v": 1, "platform": "android" if android else _platform(),
            "addresses": [{k: a.get(k) for k in ("ip", "prefix", "type", "iface")} for a in addrs[:8]],
            "networks": [str(n) for n in nets][:8], "hosts_scanned": hosts, "ports": list(ports)[:30],
            "answered": answered, "open_hosts": open_hosts,
            "onvif": {"tried": onvif_tried, "replies": onvif_replies}, "duration_sec": round(duration, 1),
            "cameras": cameras, "others": others[:MAX_OTHERS], "others_total": others_total,
            "problems": problems, "summary": _summary(where, lan, nets, answered, cameras, problems)}


def _cgnat(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in CGNAT
    except ValueError:
        return False


def _platform() -> str:
    import sys
    return "windows" if sys.platform.startswith("win") else "mac" if sys.platform == "darwin" else "linux"


def _summary(where: str, lan: list[dict], nets: list, answered: int, cameras: int, problems: list[dict]) -> str:
    if not nets:
        return problems[0]["text"] if problems else "No network to scan."
    mine = "; ".join(f"{a['ip']}, {TYPE_LABEL.get(a.get('type') or 'other', 'network')}" for a in lan[:2])
    s = f"Scanned {', '.join(map(str, nets))} from {where}" + (f" ({mine})" if mine else "") + ". "
    if answered == 0:
        return s + "No device answered."
    return s + f"{answered} device(s) answered, " + (f"{cameras} camera / DVR among them." if cameras
                                                      else "no camera or DVR among them.")


def ipwebcam(ip: str, port: int = 8080) -> dict | None:
    """IP Webcam app (or another phone camera app with /shot.jpg): None if not, else {auth, thumb}.
    auth True = the app has a login (HTTP 401); thumb = small JPEG (base64) when it is open."""
    import requests
    try:
        r = requests.get(f"http://{ip}:{port}/shot.jpg", timeout=3)
    except Exception:  # noqa: BLE001
        return None
    if r.status_code == 401:
        return {"auth": True, "thumb": ""}
    if r.status_code == 200 and r.content[:2] == b"\xff\xd8":
        return {"auth": False, "thumb": thumbnail(r.content)}
    return None


def _is_ipwebcam(ip: str) -> bool:                      # kept for plug-ins written against 2.0
    return ipwebcam(ip) is not None


def thumbnail(jpeg: bytes, width: int = 200) -> str:
    """Small picture for the portal's list of found cameras (base64 JPEG, a few KB)."""
    import base64
    try:
        import cv2
        import numpy as np
        img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return ""
        h, w = img.shape[:2]
        if w > width:
            img = cv2.resize(img, (width, max(2, int(h * width / w))), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 60])
        data = base64.b64encode(buf.tobytes()).decode() if ok else ""
        return data if len(data) <= 40000 else ""
    except Exception:  # noqa: BLE001 - no OpenCV: no thumbnail
        return ""


def host_name(ip: str) -> str:
    """The name the router knows for this address (e.g. "Galaxy-A12"), if any."""
    try:
        name = socket.gethostbyaddr(ip)[0].split(".")[0]
    except (OSError, UnicodeError):
        return ""
    return "" if not name or name.replace("-", "").isdigit() or name == ip else name[:60]


_MAC = re.compile(r"([0-9a-f]{1,2}[:-]){5}[0-9a-f]{1,2}", re.I)


def mac_of(ip: str) -> str:
    """Network card (MAC) of a device on the same network, from this machine's ARP table: lets the portal follow a
    phone that got a new address from the router. "" when unknown (e.g. Android does not allow reading it)."""
    import os
    import subprocess
    text = ""
    try:
        with open("/proc/net/arp") as f:                 # Linux / Raspberry Pi / Docker (host network)
            for line in f.read().splitlines()[1:]:
                parts = line.split()
                if parts and parts[0] == ip and len(parts) > 3:
                    text = parts[3]
                    break
    except OSError:
        pass
    if not text:
        try:
            cmd = ["arp", "-a", ip] if os.name == "nt" else ["arp", "-n", ip]
            text = subprocess.run(cmd, capture_output=True, text=True, timeout=3,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    m = _MAC.search(text or "")
    if not m:
        return ""
    mac = ":".join(p.zfill(2) for p in re.split(r"[:-]", m.group(0).lower()))
    return "" if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff") else mac


def find_webcams(max_index: int = 4) -> list[dict]:
    import os
    try:
        import cv2
    except ImportError:
        return []
    out = []
    for i in range(max_index):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW) if os.name == "nt" else cv2.VideoCapture(i)
        ok = cap.isOpened() and cap.read()[0]
        cap.release()
        if ok:
            out.append({"host": "this machine", "webcam": i, "kind": "webcam", "name": f"Camera {i + 1} of this machine",
                        "ports": [], "onvif": False, "guess": []})
    return out
