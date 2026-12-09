"""Read / change a recorder channel's SUB-stream (the one the bridge sends): picture size, pictures a second, bitrate.

Portal command "stream_settings" (admins only, audit-logged in the portal): args {"device_id", "channel", "set"}.
Without "set" it only reads. With "set" ({"width", "height", "fps", "bitrate_kbps"}, any of them) it reads first,
changes only those values, writes and reads again: the answer has "before" and "after", so the portal can restore.

Hikvision: ISAPI  GET/PUT /ISAPI/Streaming/channels/<ch>02  (digest login, the device's web port).
Dahua:     CGI    configManager.cgi getConfig/setConfig name=Encode, ExtraFormat[0] (= sub-stream 1).
Other brands: "unsupported". The password stays on this machine; it is never sent back or logged.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET

log = logging.getLogger("cctv-bridge")
TIMEOUT = 8
SIZES = {(352, 288), (352, 240), (640, 360), (640, 480), (704, 576), (704, 480), (960, 576), (1280, 720)}


class StreamSettingsError(RuntimeError):
    pass


class Unsupported(StreamSettingsError):
    pass


def clean_wanted(want: dict) -> dict:
    """Only known keys with sane values (the portal checks too)."""
    out: dict = {}
    if want.get("width") is not None or want.get("height") is not None:
        w, h = int(want.get("width") or 0), int(want.get("height") or 0)
        if (w, h) not in SIZES:
            raise StreamSettingsError(f"picture size {w}x{h} is not offered")
        out["width"], out["height"] = w, h
    if want.get("fps") is not None:
        f = float(want["fps"])
        if not 1 <= f <= 30:
            raise StreamSettingsError("pictures a second must be 1-30")
        out["fps"] = f
    if want.get("bitrate_kbps") is not None:
        b = int(want["bitrate_kbps"])
        if not 32 <= b <= 8192:
            raise StreamSettingsError("bitrate must be 32-8192 kbit/s")
        out["bitrate_kbps"] = b
    return out


def _session(dev: dict, password: str, digest: bool = True):
    import requests
    from requests.auth import HTTPBasicAuth, HTTPDigestAuth
    s = requests.Session()
    user = dev.get("username") or "admin"
    s.auth = HTTPDigestAuth(user, password) if digest else HTTPBasicAuth(user, password)
    return s


def _base(dev: dict) -> str:
    host = dev["host"]
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = int(dev.get("http_port") or 80)
    return f"https://{host}" if port == 443 else f"http://{host}:{port}"


def _call(dev: dict, password: str, method: str, path: str, **kw):
    """One request with digest login (basic if the device only offers that). Login errors are not retried."""
    import requests
    url = _base(dev) + path
    try:
        s = _session(dev, password)
        r = s.request(method, url, timeout=TIMEOUT, verify=False, **kw)
        if r.status_code == 401 and "basic" in (r.headers.get("WWW-Authenticate") or "").lower() \
                and "digest" not in (r.headers.get("WWW-Authenticate") or "").lower():
            r = _session(dev, password, digest=False).request(method, url, timeout=TIMEOUT, verify=False, **kw)
    except requests.RequestException as e:
        raise StreamSettingsError(f"recorder not reachable ({type(e).__name__})") from None
    if r.status_code == 401:
        raise StreamSettingsError("wrong username or password for the recorder (401)")
    if r.status_code == 403:
        raise StreamSettingsError("this recorder user may not change settings (403)")
    if r.status_code == 404:
        raise Unsupported("the recorder does not offer this setting (404)")
    if r.status_code >= 400:
        raise StreamSettingsError(f"recorder answered HTTP {r.status_code}")
    return r


# ---------------------------------------------------------------- Hikvision ISAPI
def _ns(root) -> str:
    m = re.match(r"^\{([^}]+)\}", root.tag)
    return m.group(1) if m else ""


def _find(el, path: str, ns: str):
    if ns:
        path = "/".join(f"{{{ns}}}{p}" for p in path.split("/"))
    return el.find(path)


def _hik_read_xml(dev, password, channel):
    r = _call(dev, password, "GET", f"/ISAPI/Streaming/channels/{int(channel)}02")
    try:
        root = ET.fromstring(r.content)
    except ET.ParseError:
        raise StreamSettingsError("recorder answer is not readable (XML)") from None
    return root


def _hik_values(root) -> dict:
    ns = _ns(root)
    v = _find(root, "Video", ns)
    if v is None:
        raise StreamSettingsError("the recorder's answer has no video part")

    def num(tag, kind=int):
        e = _find(v, tag, ns)
        try:
            return kind(e.text) if e is not None and e.text else None
        except ValueError:
            return None
    fps = num("maxFrameRate")
    mode = (_find(v, "videoQualityControlType", ns).text or "").upper() if _find(v, "videoQualityControlType", ns) is not None else ""
    rate = num("vbrUpperCap") if mode == "VBR" and num("vbrUpperCap") else num("constantBitRate")
    codec = _find(v, "videoCodecType", ns)
    return {"width": num("videoResolutionWidth"), "height": num("videoResolutionHeight"),
            "fps": round(fps / 100, 2) if fps else None, "bitrate_kbps": rate, "bitrate_mode": mode or None,
            "codec": codec.text if codec is not None else None}


def _hik_set(root, want: dict) -> None:
    ns = _ns(root)
    v = _find(root, "Video", ns)

    def put(tag, value):
        e = _find(v, tag, ns)
        if e is None:
            e = ET.SubElement(v, f"{{{ns}}}{tag}" if ns else tag)
        e.text = str(value)
    if "width" in want:
        put("videoResolutionWidth", want["width"])
        put("videoResolutionHeight", want["height"])
    if "fps" in want:
        put("maxFrameRate", int(round(want["fps"] * 100)))
    if "bitrate_kbps" in want:
        if _find(v, "constantBitRate", ns) is not None:
            put("constantBitRate", want["bitrate_kbps"])
        if _find(v, "vbrUpperCap", ns) is not None:
            put("vbrUpperCap", want["bitrate_kbps"])


def _hik_options(dev, password, channel) -> dict:
    """Sizes / rates the channel offers (best effort: older recorders have no capabilities page)."""
    try:
        r = _call(dev, password, "GET", f"/ISAPI/Streaming/channels/{int(channel)}02/capabilities")
        txt = r.text
    except StreamSettingsError:
        return {}
    out = {}
    w = re.search(r"<videoResolutionWidth[^>]*opt=\"([^\"]+)\"", txt)
    h = re.search(r"<videoResolutionHeight[^>]*opt=\"([^\"]+)\"", txt)
    if w and h:
        ws, hs = w.group(1).split(","), h.group(1).split(",")
        if len(ws) == len(hs):
            out["sizes"] = [f"{a}x{b}" for a, b in zip(ws, hs) if a.isdigit() and b.isdigit()][:20]
    f = re.search(r"<maxFrameRate[^>]*opt=\"([^\"]+)\"", txt)
    if f:
        out["fps"] = [round(int(x) / 100, 2) for x in f.group(1).split(",") if x.strip().isdigit()][:40]
    return out


def hikvision(dev: dict, password: str, channel: int, want: dict | None) -> dict:
    root = _hik_read_xml(dev, password, channel)
    before = _hik_values(root)
    out = {"brand": "hikvision", "channel": int(channel), "current": before}
    if not want:
        out["options"] = _hik_options(dev, password, channel)
        return out
    _hik_set(root, want)
    if _ns(root):
        ET.register_namespace("", _ns(root))     # written back with the plain xmlns (some firmware refuses ns0:)
    body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    r = _call(dev, password, "PUT", f"/ISAPI/Streaming/channels/{int(channel)}02", data=body,
              headers={"Content-Type": "application/xml"})
    code = re.search(r"<statusCode>(\d+)</statusCode>", r.text or "")
    if code and code.group(1) not in ("1", "7"):                   # 1 OK, 7 OK but the recorder restarts the stream
        sub = re.search(r"<subStatusCode>([^<]+)</subStatusCode>", r.text or "")
        raise StreamSettingsError(f"recorder refused the change ({sub.group(1) if sub else 'status ' + code.group(1)})")
    after = _hik_values(_hik_read_xml(dev, password, channel))
    out.update({"before": before, "after": after, "current": after})
    return out


# ---------------------------------------------------------------- Dahua CGI
def _dahua_table(text: str, channel: int) -> dict:
    pre = f"table.Encode[{int(channel) - 1}].ExtraFormat[0].Video."
    vals = {}
    for line in (text or "").splitlines():
        if line.startswith(pre) and "=" in line:
            k, v = line[len(pre):].split("=", 1)
            vals[k.strip()] = v.strip()
    if not vals:
        raise Unsupported("the recorder has no sub-stream settings for this channel")

    def num(k, kind=int):
        try:
            return kind(vals[k])
        except (KeyError, ValueError):
            return None
    return {"width": num("Width"), "height": num("Height"), "fps": num("FPS", float), "bitrate_kbps": num("BitRate"),
            "bitrate_mode": vals.get("BitRateControl"), "codec": vals.get("Compression")}


def dahua(dev: dict, password: str, channel: int, want: dict | None) -> dict:
    get = "/cgi-bin/configManager.cgi?action=getConfig&name=Encode"
    before = _dahua_table(_call(dev, password, "GET", get).text, channel)
    out = {"brand": "dahua", "channel": int(channel), "current": before}
    if not want:
        return out
    pre = f"Encode[{int(channel) - 1}].ExtraFormat[0].Video."
    parts = []
    if "width" in want:
        parts += [f"{pre}Width={want['width']}", f"{pre}Height={want['height']}"]
    if "fps" in want:
        parts.append(f"{pre}FPS={int(round(want['fps']))}")
    if "bitrate_kbps" in want:
        parts.append(f"{pre}BitRate={want['bitrate_kbps']}")
    r = _call(dev, password, "GET", "/cgi-bin/configManager.cgi?action=setConfig&" + "&".join(parts))
    if "OK" not in (r.text or ""):
        raise StreamSettingsError(f"recorder refused the change ({(r.text or '').strip()[:80]})")
    after = _dahua_table(_call(dev, password, "GET", get).text, channel)
    out.update({"before": before, "after": after, "current": after})
    return out


def run(dev: dict, password: str, channel: int, want: dict | None) -> dict:
    """Read (want None) or change the sub-stream of one channel."""
    want = clean_wanted(want) if want else None
    brand = (dev.get("profile") or "").lower()
    if brand in ("hikvision", "hikvision-nvr", "hilook"):
        return hikvision(dev, password, channel, want)
    if brand in ("dahua", "cpplus", "amcrest"):
        return dahua(dev, password, channel, want)
    raise Unsupported(f"changing the sub-stream is not supported for '{brand or 'this'}' recorders yet "
                      "(Hikvision and Dahua only) - change it in the recorder's own menu")
