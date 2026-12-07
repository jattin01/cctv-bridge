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


def local_ips() -> list[str]:
    """IPv4 addresses of this machine on private networks (the one with the default route first)."""
    import os
    out = [ip.strip() for ip in os.environ.get("CCTV_BRIDGE_LAN_IPS", "").split(",") if ip.strip()]   # Android app: Wi-Fi address
    t = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        t.connect(("192.0.2.1", 80))                    # TEST-NET: no packet is sent, only the route is chosen
        out.append(t.getsockname()[0])
    except OSError:
        pass
    finally:
        t.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            out.append(info[4][0])
    except OSError:
        pass
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET:
                    out.append(a.address)
    except Exception:  # noqa: BLE001 - psutil is optional
        pass
    good = []
    for ip in dict.fromkeys(out):
        try:
            if ipaddress.ip_address(ip).is_private and not ip.startswith("127.") and not ip.startswith("169.254."):
                good.append(ip)
        except ValueError:
            pass
    return good


def networks(settings: dict) -> list[ipaddress.IPv4Network]:
    given = (settings.get("discovery") or {}).get("subnets") or []
    nets = []
    for s in given:
        n = ipaddress.ip_network(s, strict=False)
        if n.is_private and n.prefixlen >= 22:
            nets.append(n)
    if not nets:
        nets = [ipaddress.ip_network(f"{ip}/24", strict=False) for ip in local_ips()]
    return list(dict.fromkeys(nets))


def port_open(ip: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def web_title(ip: str, port: int) -> str:
    import requests
    try:
        r = requests.get(f"http://{ip}:{port}/", timeout=2.5, allow_redirects=True)
        t = re.search(r"<title>([^<]{0,120})", r.text, re.I)
        return ((t.group(1) if t else "") + " " + r.headers.get("Server", "") + " " + r.text[:3000]).lower()
    except Exception:  # noqa: BLE001
        return ""


def scan(settings: dict, registry=None, progress=None) -> list[dict]:
    """[{host, ports, onvif, xaddrs, name, hardware, guess, kind}] for the bridge's networks (about a minute)."""
    t0 = time.time()
    disc = settings.get("discovery") or {}
    ports = sorted(set(disc.get("ports") or DEFAULT_PORTS))
    me = set(local_ips())
    nets = networks(settings)
    if progress:
        progress(f"Scanning {', '.join(map(str, nets)) or 'no private network found'}")
    found_onvif: dict[str, dict] = {}
    if disc.get("onvif", True):
        for ip in me or [""]:
            found_onvif.update(onvif.discover(ip, wait=3.0))
    hosts = [str(h) for n in nets for h in n.hosts() if str(h) not in me]
    open_ports: dict[str, list[int]] = {}
    with cf.ThreadPoolExecutor(max_workers=128) as ex:
        futs = {ex.submit(port_open, h, p): (h, p) for h in hosts for p in ports}
        for f in cf.as_completed(futs):
            if f.result():
                h, p = futs[f]
                open_ports.setdefault(h, []).append(p)
    out = []
    candidates = sorted(set(open_ports) | set(found_onvif), key=lambda x: tuple(int(n) for n in x.split(".")))
    for h in candidates:
        ps = sorted(open_ports.get(h, []))
        ov = found_onvif.get(h) or {}
        phone = ipwebcam(h) if 8080 in ps else None
        if not ov and not (RTSP_PORTS & set(ps)) and not {37777, 34567, 8000, 2020, 9000} & set(ps) and not phone:
            continue                                            # a PC / printer / router, not a camera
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
    for fn in getattr(registry, "discovery", []) or []:
        try:
            out.extend(fn(settings) or [])
        except Exception:  # noqa: BLE001
            log.exception("extension discovery failed")
    if disc.get("webcams"):
        out.extend(find_webcams())
    log.info("Scan done in %.0f s: %d device(s)", time.time() - t0, len(out))
    return out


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
