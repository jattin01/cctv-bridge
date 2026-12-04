"""Connector profiles: how to reach the video of one make of DVR / NVR / IP camera.

A profile is plain data (JSON-compatible), so customers and the service team can add their own in the portal
(Settings -> Bridge rules -> Connector profiles) without a new bridge release. The same code renders stream
addresses on the bridge and on the portal (direct mode).

Template placeholders (user / password are URL-encoded before they are put in):
  {user} {password} {host} {port}
  {channel}   1, 2, 3 ...        {channel0}  0, 1, 2 ...      {channel2}  01, 02, 03 ...
  {stream}    main | sub         {stream_no} 1 main / 2 sub   {subtype}   0 main / 1 sub
"""
from __future__ import annotations

import re
from copy import deepcopy
from urllib.parse import quote

BUILTIN: list[dict] = [
    {"id": "onvif", "label": "Automatic (ONVIF)", "kinds": ["dvr", "nvr", "ipcam"], "rtsp_port": 554, "http_port": 80,
     "onvif": True, "templates": {},
     "note": "Asks the device for its stream addresses (ONVIF). Works with most cameras made after 2015; turn ONVIF "
             "on in the device menu and make an ONVIF user if it asks for one."},
    {"id": "hikvision", "label": "Hikvision / Prama / HiLook / EZVIZ (pro)", "kinds": ["dvr", "nvr", "ipcam"],
     "rtsp_port": 554, "http_port": 80, "onvif": True, "max_channels": 64,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/Streaming/Channels/{channel}01",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/Streaming/Channels/{channel}02"},
     "match": {"ports": [8000], "http": ["hikvision", "webcomponents", "doc/page/login.asp"]},
     "note": "101 = camera 1 main stream, 102 = camera 1 sub stream. Default RTSP port 554, SDK port 8000."},
    {"id": "dahua", "label": "Dahua / CP Plus / Amcrest / Lorex", "kinds": ["dvr", "nvr", "ipcam"],
     "rtsp_port": 554, "http_port": 80, "onvif": True, "max_channels": 64,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/cam/realmonitor?channel={channel}&subtype=0",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/cam/realmonitor?channel={channel}&subtype=1"},
     "match": {"ports": [37777], "http": ["dahua", "cp plus", "/rpc2_login"]},
     "note": "subtype=0 main stream, subtype=1 sub stream. TCP port 37777 is the Dahua SDK port."},
    {"id": "uniview", "label": "Uniview (UNV)", "kinds": ["dvr", "nvr", "ipcam"], "rtsp_port": 554, "http_port": 80,
     "onvif": True, "max_channels": 64,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/unicast/c{channel}/s0/live",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/unicast/c{channel}/s1/live"},
     "match": {"http": ["uniview", "unv"]}},
    {"id": "tapo", "label": "TP-Link Tapo / VIGI", "kinds": ["ipcam"], "rtsp_port": 554, "http_port": 443,
     "onvif": True, "max_channels": 1,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/stream1",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/stream2"},
     "match": {"ports": [2020]},
     "note": "Use the Camera Account made in the Tapo app (Advanced settings -> Camera account), not the TP-Link ID."},
    {"id": "reolink", "label": "Reolink", "kinds": ["nvr", "ipcam"], "rtsp_port": 554, "http_port": 80, "onvif": True,
     "max_channels": 36,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/h264Preview_{channel2}_main",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/h264Preview_{channel2}_sub"},
     "match": {"ports": [9000], "http": ["reolink"]},
     "note": "Turn RTSP on: Settings -> Network -> Advanced -> Port settings."},
    {"id": "xmeye", "label": "XMEye / generic Chinese DVR (port 34567)", "kinds": ["dvr", "nvr", "ipcam"],
     "rtsp_port": 554, "http_port": 80, "onvif": True, "max_channels": 32,
     "templates": {"main": "rtsp://{host}:{port}/user={user}&password={password}&channel={channel}&stream=0.sdp",
                   "sub": "rtsp://{host}:{port}/user={user}&password={password}&channel={channel}&stream=1.sdp"},
     "match": {"ports": [34567]}},
    {"id": "axis", "label": "Axis", "kinds": ["ipcam", "nvr"], "rtsp_port": 554, "http_port": 80, "onvif": True,
     "max_channels": 8,
     "templates": {"main": "rtsp://{user}:{password}@{host}:{port}/axis-media/media.amp?camera={channel}",
                   "sub": "rtsp://{user}:{password}@{host}:{port}/axis-media/media.amp?camera={channel}&resolution=640x360"},
     "match": {"http": ["axis"]}},
    {"id": "ipwebcam", "label": "Android phone (IP Webcam app)", "kinds": ["ipcam"], "rtsp_port": 8080,
     "http_port": 8080, "onvif": False, "max_channels": 1, "snapshot": True,
     "templates": {"main": "http://{user}:{password}@{host}:{port}/shot.jpg",
                   "sub": "http://{user}:{password}@{host}:{port}/shot.jpg"},
     "note": "Phone and bridge on the same Wi-Fi. Without a login in the app, leave username and password empty."},
    {"id": "custom", "label": "Other (my own RTSP / HTTP address)", "kinds": ["dvr", "nvr", "ipcam"],
     "rtsp_port": 554, "http_port": 80, "onvif": False, "templates": {},
     "note": "Write the address with placeholders, e.g. rtsp://{user}:{password}@{host}:{port}/live/ch{channel}."},
]

PLACEHOLDERS = ("user", "password", "host", "port", "channel", "channel0", "channel2", "stream", "stream_no", "subtype")
_FIELD = re.compile(r"{(\w+)}")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")


class ProfileError(ValueError):
    pass


def validate_template(t: str) -> str:
    t = (t or "").strip()
    if not t:
        raise ProfileError("The address template is empty")
    if not t.lower().startswith(("rtsp://", "rtsps://", "http://", "https://")):
        raise ProfileError("The address must start with rtsp://, rtsps://, http:// or https://")
    bad = sorted(set(_FIELD.findall(t)) - set(PLACEHOLDERS))
    if bad:
        raise ProfileError(f"Unknown placeholder(s): {', '.join('{' + b + '}' for b in bad)}")
    if "{host}" not in t:
        raise ProfileError("The address must contain {host}")
    if len(t) > 400:
        raise ProfileError("The address template is too long")
    return t


def validate_profile(p: dict) -> dict:
    """A customer-made profile: only known fields, checked templates."""
    pid = str(p.get("id", "")).strip().lower()
    if not ID_RE.match(pid):
        raise ProfileError("Profile id: 2-40 letters, digits, - or _")
    if pid in {b["id"] for b in BUILTIN}:
        raise ProfileError(f"'{pid}' is a built-in profile; pick another id")
    tpl = p.get("templates") or {}
    out = {"id": pid, "label": str(p.get("label") or pid)[:80], "kinds": [k for k in p.get("kinds") or ["dvr", "nvr", "ipcam"]
                                                                       if k in ("dvr", "nvr", "ipcam")] or ["ipcam"],
           "rtsp_port": _port(p.get("rtsp_port", 554)), "http_port": _port(p.get("http_port", 80)),
           "onvif": bool(p.get("onvif", False)), "max_channels": max(1, min(int(p.get("max_channels") or 16), 256)),
           "templates": {"main": validate_template(tpl.get("main", "")),
                         "sub": validate_template(tpl.get("sub") or tpl.get("main", ""))},
           "note": str(p.get("note") or "")[:300], "custom": True}
    return out


def _port(v) -> int:
    v = int(v)
    if not 1 <= v <= 65535:
        raise ProfileError("Port must be 1-65535")
    return v


def all_profiles(extra: list[dict] | None = None) -> list[dict]:
    out = deepcopy(BUILTIN)
    have = {p["id"] for p in out}
    for p in extra or []:
        if p.get("id") not in have:
            out.append(deepcopy(p))
    return out


def get(profile_id: str, extra: list[dict] | None = None) -> dict:
    for p in all_profiles(extra):
        if p["id"] == profile_id:
            return p
    raise ProfileError(f"Unknown connector profile '{profile_id}'")


def render(template: str, *, host: str, port: int, channel: int = 1, stream: str = "sub", user: str = "",
           password: str = "") -> str:
    """Fill a template. An empty user leaves out 'user:password@' (cameras without login)."""
    stream = "main" if stream == "main" else "sub"
    values = {"user": quote(user, safe=""), "password": quote(password, safe=""), "host": host, "port": str(int(port)),
              "channel": str(channel), "channel0": str(channel - 1), "channel2": f"{channel:02d}", "stream": stream,
              "stream_no": "1" if stream == "main" else "2", "subtype": "0" if stream == "main" else "1"}
    if not user:
        template = template.replace("{user}:{password}@", "")
    return _FIELD.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def stream_url(profile: dict, *, host: str, port: int | None = None, channel: int = 1, stream: str = "sub",
               user: str = "", password: str = "", custom_template: str = "") -> str:
    tpl = custom_template if profile["id"] == "custom" else (profile.get("templates") or {}).get(stream) \
        or (profile.get("templates") or {}).get("main", "")
    if not tpl:
        raise ProfileError(f"{profile['label']}: no address template (use ONVIF or a custom address)")
    return render(validate_template(tpl), host=host, port=port or profile.get("rtsp_port", 554), channel=channel,
                  stream=stream, user=user, password=password)


def guess(open_ports: list[int], http_text: str = "") -> list[str]:
    """Likely profile ids for a device from its open ports and web page text (best first)."""
    text = (http_text or "").lower()
    scored = []
    for p in BUILTIN:
        m = p.get("match") or {}
        s = sum(2 for port in m.get("ports", []) if port in open_ports) + sum(3 for w in m.get("http", []) if w in text)
        if s:
            scored.append((s, p["id"]))
    return [pid for _, pid in sorted(scored, reverse=True)]


_MASK = re.compile(r"(://[^:/@]+):[^@]*@")
_MASK_Q = re.compile(r"(password=)[^&]*", re.I)


def mask(url: str) -> str:
    """Address safe for logs and screens (password replaced by ***)."""
    return _MASK_Q.sub(r"\1***", _MASK.sub(r"\1:***@", url or ""))
