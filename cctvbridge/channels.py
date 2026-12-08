"""How many video channels a DVR / NVR has, when ONVIF does not say (ONVIF off, or answers 404).

Order: the maker's own web API (Hikvision ISAPI, Dahua CGI), then an RTSP DESCRIBE probe of the profile's channel
address (no video is read: one short request per channel). The password is only sent to the device itself and is
never logged or returned.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import socket
import time
from urllib.parse import urlsplit

log = logging.getLogger("cctv-bridge")

HTTP_TIMEOUT = 4.0
RTSP_TIMEOUT = 2.5
BUDGET_SEC = 15.0
MAX_PROBE = 32


# ---------------------------------------------------------------- maker web APIs
def _http_get(url: str, user: str, password: str, timeout: float = HTTP_TIMEOUT):
    """GET with Digest login (most DVRs), Basic as a fallback. Returns the response or None."""
    import requests
    from requests.auth import HTTPBasicAuth, HTTPDigestAuth
    try:
        r = requests.get(url, auth=HTTPDigestAuth(user, password), timeout=timeout)
        if r.status_code == 401 and "basic" in (r.headers.get("www-authenticate") or "").lower():
            r = requests.get(url, auth=HTTPBasicAuth(user, password), timeout=timeout)
        return r
    except Exception as e:  # noqa: BLE001 - any network problem: no answer
        log.debug("channel query %s: %s", urlsplit(url).path, type(e).__name__)
        return None


def _hik_channels(host: str, port: int, user: str, password: str) -> dict[int, str]:
    """{channel: name} - analog / local channels (DVR) + IP channels (NVR) from ISAPI."""
    found: dict[int, str] = {}
    for path, tag in (("/ISAPI/System/Video/inputs/channels", "VideoInputChannel"),
                      ("/ISAPI/ContentMgmt/InputProxy/channels", "InputProxyChannel")):
        r = _http_get(f"http://{host}:{port}{path}", user, password)
        if r is None or r.status_code != 200:
            continue
        for block in re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}>", r.text, re.S):
            m = re.search(r"<id>\s*(\d+)\s*</id>", block)
            if m and 0 < int(m.group(1)) <= 256:
                n = re.search(r"<name>(.*?)</name>", block, re.S)
                found.setdefault(int(m.group(1)), clean_name(n.group(1)) if n else "")
    return found


def hikvision(host: str, port: int, user: str, password: str) -> list[int]:
    return sorted(_hik_channels(host, port, user, password))


def clean_name(s: str) -> str:
    """A channel name as the user typed it on the recorder: no markup / control characters, 40 characters."""
    import html
    s = html.unescape(re.sub(r"<[^>]*>", "", s or ""))
    return "".join(ch for ch in " ".join(s.split()) if ch.isprintable())[:40]


def dahua_names(host: str, port: int, user: str, password: str) -> dict[int, str]:
    r = _http_get(f"http://{host}:{port}/cgi-bin/configManager.cgi?action=getConfig&name=ChannelTitle", user, password)
    out: dict[int, str] = {}
    if r is not None and r.status_code == 200:
        for idx, name in re.findall(r"ChannelTitle\[(\d+)\]\.Name=(.*)", r.text):
            if int(idx) < 256:
                out[int(idx) + 1] = clean_name(name)
    return out


DEFAULT_NAME = re.compile(r"^(camera|cam|channel|ch|ipcamera|ipcam|ip camera|d|a)\s*0*\d+$", re.I)


def names(profile: dict, host: str, http_port: int, user: str, password: str) -> dict[str, str]:
    """{"1": "Gate", ...}: the names set on the recorder (Hikvision ISAPI / Dahua CGI). Factory names
    ("Camera 01", "IPCamera 02", "CH3") are left out - the portal then says "Camera N"."""
    pid = profile.get("id")
    try:
        got = (_hik_channels(host, http_port, user, password) if pid == "hikvision"
               else dahua_names(host, http_port, user, password) if pid == "dahua" else {})
    except Exception as e:  # noqa: BLE001
        log.debug("channel names: %s", type(e).__name__)
        return {}
    return {str(ch): n for ch, n in sorted(got.items()) if n and not DEFAULT_NAME.match(n)}


def dahua(host: str, port: int, user: str, password: str) -> list[int]:
    r = _http_get(f"http://{host}:{port}/cgi-bin/devVideoInput.cgi?action=getCollect", user, password)
    if r is not None and r.status_code == 200:
        m = re.search(r"result\s*=\s*(\d+)", r.text)
        if m and 0 < int(m.group(1)) <= 256:
            return list(range(1, int(m.group(1)) + 1))
    r = _http_get(f"http://{host}:{port}/cgi-bin/magicBox.cgi?action=getProductDefinition&name=MaxRemoteInputChannels",
                  user, password)
    if r is not None and r.status_code == 200:
        m = re.search(r"MaxRemoteInputChannels\s*=\s*(\d+)", r.text)
        if m and 0 < int(m.group(1)) <= 256:
            return list(range(1, int(m.group(1)) + 1))
    return []


# ---------------------------------------------------------------- RTSP DESCRIBE probe
def _auth_header(challenge: str, method: str, uri: str, user: str, password: str) -> str | None:
    c = challenge.strip()
    if c.lower().startswith("digest"):
        f = dict(re.findall(r'(\w+)="?([^",]*)"?', c[6:]))
        realm, nonce = f.get("realm", ""), f.get("nonce", "")
        ha1 = hashlib.md5(f"{user}:{realm}:{password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
        if "auth" in (f.get("qop") or "").split(","):
            nc, cnonce = "00000001", os.urandom(8).hex()
            resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}".encode()).hexdigest()
            return (f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{resp}", '
                    f'qop=auth, nc={nc}, cnonce="{cnonce}"')
        resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
        return f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{resp}"'
    if c.lower().startswith("basic"):
        return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    return None


def _describe_once(host: str, port: int, uri: str, auth: str | None, cseq: int, timeout: float) -> tuple[int, dict]:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        req = f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: {cseq}\r\nAccept: application/sdp\r\nUser-Agent: cctv-bridge\r\n"
        if auth:
            req += f"Authorization: {auth}\r\n"
        s.sendall((req + "\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 16384:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    m = re.match(r"RTSP/1\.\d\s+(\d{3})", lines[0] if lines else "")
    if not m:
        raise OSError("no RTSP answer")
    hdrs: dict = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs.setdefault(k.strip().lower(), []).append(v.strip())
    return int(m.group(1)), hdrs


def describe(url: str, user: str, password: str, timeout: float = RTSP_TIMEOUT) -> int:
    """RTSP status of DESCRIBE for this address (login done like a player would). 0 = no answer."""
    u = urlsplit(url)
    host, port = u.hostname or "", u.port or 554
    netloc = host + (f":{u.port}" if u.port else "")
    uri = f"rtsp://{netloc}{u.path or '/'}" + (f"?{u.query}" if u.query else "")
    try:
        code, hdrs = _describe_once(host, port, uri, None, 1, timeout)
        if code == 401:
            for ch in sorted(hdrs.get("www-authenticate", []), key=lambda c: not c.lower().startswith("digest")):
                a = _auth_header(ch, "DESCRIBE", uri, user, password)
                if a:
                    code, _ = _describe_once(host, port, uri, a, 2, timeout)
                    break
        return code
    except OSError:
        return 0


def rtsp_probe(url_for, user: str, password: str, budget: float = BUDGET_SEC, max_ch: int = MAX_PROBE) -> list[int]:
    """Channels whose address answers DESCRIBE with 200. Sequential from 1; stops after 2 misses in a row past the
    last channel found, or when the time budget is used up. `url_for(ch)` gives the address WITHOUT login."""
    end = time.monotonic() + budget
    found: list[int] = []
    misses = 0
    for ch in range(1, max_ch + 1):
        if time.monotonic() > end:
            break
        code = describe(url_for(ch), user, password)
        if code == 200:
            found.append(ch)
            misses = 0
        else:
            if code in (0, 401, 403) and not found:     # no RTSP / wrong login: the probe cannot tell anything
                break
            misses += 1
            if misses >= 2:
                break
    return found


# ---------------------------------------------------------------- one entry point
def discover(profile: dict, host: str, rtsp_port: int, http_port: int, user: str, password: str,
             stream: str = "sub", custom_template: str = "") -> tuple[list[int], str]:
    """(channels, how) - how is "ISAPI" / "Dahua CGI" / "RTSP" or "" when nothing was found."""
    from . import profiles as prof
    pid = profile.get("id")
    try:
        if pid == "hikvision":
            ch = hikvision(host, http_port, user, password)
            if ch:
                return ch, "ISAPI"
        elif pid == "dahua":
            ch = dahua(host, http_port, user, password)
            if ch:
                return ch, "Dahua CGI"
    except Exception as e:  # noqa: BLE001
        log.debug("maker channel query failed: %s", type(e).__name__)
    if int(profile.get("max_channels") or 1) <= 1 or profile.get("snapshot"):
        return [], ""
    tpl = custom_template if pid == "custom" else ((profile.get("templates") or {}).get(stream)
                                                    or (profile.get("templates") or {}).get("main", ""))
    if not tpl or "{channel" not in tpl or "{password}" in tpl.replace("{user}:{password}@", ""):
        return [], ""                                  # no channel in the address, or login inside the path
    try:
        url_for = lambda ch: prof.stream_url(profile, host=host, port=rtsp_port, channel=ch, stream=stream,  # noqa: E731
                                             custom_template=custom_template)
        ch = rtsp_probe(url_for, user, password, max_ch=min(MAX_PROBE, int(profile.get("max_channels") or MAX_PROBE)))
    except Exception as e:  # noqa: BLE001
        log.debug("rtsp channel probe failed: %s", type(e).__name__)
        return [], ""
    return (ch, "RTSP") if ch else ([], "")
