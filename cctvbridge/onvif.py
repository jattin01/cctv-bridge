"""Small ONVIF client (no extra packages): WS-Discovery, device information, media profiles, stream addresses.

Used by the bridge (inside the customer's network) and by the portal for direct-mode devices. Passwords go only
into the WS-Security digest / HTTP digest; they are never logged.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import socket
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit, urlunsplit

log = logging.getLogger("cctv-bridge.onvif")

WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
NONCE_ENC = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-security-1.0#Base64Binary"


class OnvifError(Exception):
    pass


class OnvifAuthError(OnvifError):
    pass


@dataclass
class Stream:
    channel: int
    source: str
    profile: str
    width: int
    height: int
    encoding: str
    uri: str                                   # without login


@dataclass
class DeviceReport:
    service: str = ""
    info: dict = field(default_factory=dict)            # manufacturer, model, firmware, serial
    channels: dict[int, dict[str, Stream]] = field(default_factory=dict)   # ch -> {"main": Stream, "sub": Stream}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element, name: str) -> ET.Element | None:
    return next((e for e in el.iter() if _local(e.tag) == name), None)


def _text(el: ET.Element | None, name: str, default: str = "") -> str:
    f = _find(el, name) if el is not None else None
    return (f.text or "").strip() if f is not None and f.text else default


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _envelope(body: str, user: str, password: str) -> str:
    header = ""
    if user:
        nonce = os.urandom(16)
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + password.encode()).digest()).decode()
        header = (f'<s:Header><Security s:mustUnderstand="1" xmlns="{WSSE}"><UsernameToken>'
                  f'<Username>{_xml(user)}</Username><Password Type="{DIGEST}">{digest}</Password>'
                  f'<Nonce EncodingType="{NONCE_ENC}">{base64.b64encode(nonce).decode()}</Nonce>'
                  f'<Created xmlns="{WSU}">{created}</Created></UsernameToken></Security></s:Header>')
    return f'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope">{header}<s:Body>{body}</s:Body></s:Envelope>'


def soap(url: str, body: str, user: str, password: str, timeout: float = 6.0) -> ET.Element:
    import requests
    from requests.auth import HTTPDigestAuth
    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
    try:
        r = requests.post(url, data=_envelope(body, user, password).encode(), timeout=timeout, headers=headers,
                          allow_redirects=False)
        if r.status_code == 401 and user:              # some devices want HTTP digest instead of WS-Security
            r = requests.post(url, data=_envelope(body, "", "").encode(), timeout=timeout, headers=headers,
                              auth=HTTPDigestAuth(user, password), allow_redirects=False)
    except requests.RequestException as e:
        raise OnvifError(f"no answer from {urlsplit(url).netloc} ({type(e).__name__})") from e
    if r.status_code == 401 or b"NotAuthorized" in r.content or b"ter:NotAuthorized" in r.content:
        raise OnvifAuthError("wrong username or password")
    if r.status_code != 200:
        raise OnvifError(f"ONVIF answered HTTP {r.status_code}")
    try:
        return ET.fromstring(r.content)
    except ET.ParseError as e:
        raise OnvifError("not an ONVIF answer") from e


def device_urls(host: str, ports: list[int] | None = None, xaddrs: list[str] | None = None) -> list[str]:
    out = [x for x in (xaddrs or []) if urlsplit(x).hostname == host]
    out += [f"http://{host}:{p}/onvif/device_service" if p != 80 else f"http://{host}/onvif/device_service"
            for p in (ports or [80, 8000, 2020, 8899, 8080, 888])]
    return list(dict.fromkeys(out))


def _fix_host(uri: str, host: str) -> str:
    """Devices behind NAT sometimes answer with their own LAN address: keep the address we reached them on."""
    u = urlsplit(uri)
    if not u.hostname:
        return uri
    port = f":{u.port}" if u.port else ""
    return urlunsplit((u.scheme, f"{host}{port}", u.path, u.query, u.fragment))


def inspect(host: str, user: str, password: str, ports: list[int] | None = None, xaddrs: list[str] | None = None,
            timeout: float = 6.0, keep_host: bool = True) -> DeviceReport:
    """Ask a device for its info and, per video input (channel), its largest (main) and smallest (sub) stream."""
    last: Exception | None = None
    for dev in device_urls(host, ports, xaddrs):
        try:
            rep = DeviceReport(service=dev)
            try:
                di = soap(dev, '<GetDeviceInformation xmlns="http://www.onvif.org/ver10/device/wsdl"/>', user, password, timeout)
                rep.info = {k: _text(di, n) for k, n in (("manufacturer", "Manufacturer"), ("model", "Model"),
                                                         ("firmware", "FirmwareVersion"), ("serial", "SerialNumber"))}
            except OnvifAuthError:
                raise
            except OnvifError:
                pass
            caps = soap(dev, '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl"><Category>Media</Category>'
                             '</GetCapabilities>', user, password, timeout)
            media_el = _find(caps, "Media")
            media = _text(media_el, "XAddr") or dev
            if keep_host:
                media = _fix_host(media, urlsplit(dev).hostname or host) if urlsplit(media).hostname != host else media
            profiles = soap(media, '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>', user, password, timeout)
            per_source: dict[str, list[tuple[int, str, int, int, str]]] = {}
            for p in profiles.iter():
                if _local(p.tag) != "Profiles":
                    continue
                token = p.get("token") or ""
                src = _text(p, "SourceToken") or token
                w, h = _text(p, "Width"), _text(p, "Height")
                px = int(w) * int(h) if w.isdigit() and h.isdigit() else 0
                per_source.setdefault(src, []).append((px, token, int(w or 0) if w.isdigit() else 0,
                                                       int(h or 0) if h.isdigit() else 0, _text(p, "Encoding")))
            for ch, (src, profs) in enumerate(sorted(per_source.items()), 1):
                profs.sort()
                picks = {"main": profs[-1], "sub": profs[0]}
                rep.channels[ch] = {}
                for kind, (px, token, w, h, enc) in picks.items():
                    uri_el = soap(media, '<GetStreamUri xmlns="http://www.onvif.org/ver10/media/wsdl"><StreamSetup>'
                                         '<Stream xmlns="http://www.onvif.org/ver10/schema">RTP-Unicast</Stream>'
                                         '<Transport xmlns="http://www.onvif.org/ver10/schema"><Protocol>RTSP</Protocol>'
                                         f'</Transport></StreamSetup><ProfileToken>{_xml(token)}</ProfileToken>'
                                         '</GetStreamUri>', user, password, timeout)
                    uri = _text(uri_el, "Uri")
                    if uri:
                        uri = _fix_host(uri, host) if keep_host else uri
                        rep.channels[ch][kind] = Stream(ch, src, token, w, h, enc, strip_login(uri))
                if not rep.channels[ch]:
                    del rep.channels[ch]
            if rep.channels:
                return rep
            last = OnvifError("the device has no video profiles")
        except OnvifAuthError:
            raise
        except OnvifError as e:
            last = e
    raise last or OnvifError("ONVIF not reachable")


def strip_login(uri: str) -> str:
    u = urlsplit(uri)
    if "@" not in u.netloc:
        return uri
    return urlunsplit((u.scheme, u.netloc.rsplit("@", 1)[1], u.path, u.query, u.fragment))


def with_login(uri: str, user: str, password: str) -> str:
    if not user:
        return uri
    u = urlsplit(strip_login(uri))
    return urlunsplit((u.scheme, f"{quote(user, safe='')}:{quote(password, safe='')}@{u.netloc}", u.path, u.query,
                       u.fragment))


# ---------------------------------------------------------------- WS-Discovery (LAN only)
def discover(bind_ip: str = "", wait: float = 3.0) -> dict[str, dict]:
    """ONVIF devices on this network: {ip: {"xaddrs": [...], "scopes": {...}}} (name / hardware when announced)."""
    probe = (f'<?xml version="1.0"?><e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
             'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
             'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery" '
             'xmlns:dn="http://www.onvif.org/ver10/network/wsdl"><e:Header>'
             f'<w:MessageID>uuid:{uuid.uuid4()}</w:MessageID><w:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>'
             '<w:Action>http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header><e:Body><d:Probe>'
             '<d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>')
    found: dict[str, dict] = {}
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        s.bind((bind_ip, 0))
        for _ in range(2):                                   # UDP may drop one probe
            s.sendto(probe.encode(), ("239.255.255.250", 3702))
        end = time.time() + wait
        while time.time() < end:
            try:
                data, addr = s.recvfrom(65535)
            except socket.timeout:
                continue
            text = data.decode(errors="ignore")
            xaddrs = [x for a in re.findall(r"XAddrs>([^<]+)<", text) for x in a.split()]
            scopes = " ".join(re.findall(r"Scopes>([^<]+)<", text)).split()
            meta = {}
            for sc in scopes:
                m = re.match(r"onvif://www\.onvif\.org/(name|hardware|location)/(.+)", sc)
                if m:
                    meta[m.group(1)] = m.group(2).replace("%20", " ")[:80]
            found[addr[0]] = {"xaddrs": xaddrs, "scopes": meta}
    except OSError as e:
        log.debug("WS-Discovery failed: %s", e)
    finally:
        s.close()
    return found
