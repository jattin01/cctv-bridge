"""Devices the portal assigned to this bridge: stream addresses, connection tests, previews."""
from __future__ import annotations

import base64
import logging
import time

from . import channels, onvif
from . import profiles as prof
from .connectors import SourceError
from .connectors.builtin import grab_one
from .discovery import port_open

log = logging.getLogger("cctv-bridge")
PREVIEW_HEIGHT = 360


def source_for(dev: dict, channel: int, stream: str, password: str, extra_profiles: list[dict]) -> str:
    """Address with login for one channel of a device (ONVIF addresses are looked up and cached in dev)."""
    p = prof.get(dev["profile"], extra_profiles)
    if p["id"] == "onvif":
        uris = ((dev.get("options") or {}).get("onvif_uris") or {}).get(str(channel)) or {}
        uri = uris.get(stream) or uris.get("main")
        if not uri:
            rep = onvif.inspect(dev["host"], dev.get("username", ""), password,
                                ports=[dev["onvif_port"] or dev.get("http_port") or 80], timeout=8)
            dev.setdefault("options", {})["onvif_uris"] = {str(ch): {k: s.uri for k, s in v.items()}
                                                           for ch, v in rep.channels.items()}
            uris = dev["options"]["onvif_uris"].get(str(channel)) or {}
            uri = uris.get(stream) or uris.get("main")
            if not uri:
                raise SourceError(f"the device has no channel {channel}")
        return onvif.with_login(uri, dev.get("username", ""), password)
    return prof.stream_url(p, host=dev["host"], port=dev.get("rtsp_port"), channel=channel, stream=stream,
                           user=dev.get("username", ""), password=password, custom_template=dev.get("rtsp_template", ""))


AUTH_WORDS = ("401", "unauthori", "wrong username", "password", "403 forbidden")


def is_auth_error(text: str) -> bool:
    t = (text or "").lower()
    return any(w in t for w in AUTH_WORDS)


def grab_with_retry(registry, url: str, opts: dict, tries: int = 2, wait: float = 2.0, grab=None):
    """One picture; a failure that is not a login problem (timeout, network blip, the recorder busy) is tried
    again. Login errors are never retried: recorders lock the account after a few wrong logins."""
    grab = grab or grab_one
    last: Exception | None = None
    for i in range(max(1, tries)):
        try:
            return grab(registry, url, opts)
        except SourceError as e:
            last = e
            if is_auth_error(str(e)) or i == tries - 1:
                raise
            log.info("No picture yet (%s) - trying once more", str(e)[:80])
            time.sleep(wait)
    raise last or SourceError("no picture")


def test(args: dict, password: str, registry, settings: dict, extra_profiles: list[dict]) -> tuple[bool, dict]:
    """Connection test for the portal's wizard: ports, ONVIF (model + channels), one picture of a channel."""
    import cv2
    t0 = time.time()
    host = args["host"]
    steps, info, chans = [], {}, []
    rtsp_port = int(args.get("rtsp_port") or 554)
    web_port = int(args.get("onvif_port") or args.get("http_port") or 80)
    p = prof.get(args.get("profile") or "onvif", extra_profiles)
    rtsp_open = port_open(host, rtsp_port, 3) if not p.get("snapshot") else True
    steps.append({"name": f"RTSP port {rtsp_port}", "ok": rtsp_open,
                  "detail": "open" if rtsp_open else "closed or not answering - is RTSP on in the device menu?"})
    dev = {"profile": p["id"], "host": host, "rtsp_port": rtsp_port, "http_port": int(args.get("http_port") or 80),
           "onvif_port": args.get("onvif_port"), "username": args.get("username", ""),
           "rtsp_template": args.get("rtsp_template", ""), "options": {}}
    if args.get("inspect", True) and (p.get("onvif") or p["id"] == "onvif"):
        if port_open(host, web_port, 3):
            try:
                rep = onvif.inspect(host, dev["username"], password, ports=[web_port], timeout=6)
                info, chans = rep.info, sorted(rep.channels)
                dev["options"]["onvif_uris"] = {str(ch): {k: s.uri for k, s in v.items()} for ch, v in rep.channels.items()}
                steps.append({"name": "ONVIF", "ok": True,
                              "detail": f"{info.get('manufacturer', '')} {info.get('model', '')} - {len(chans)} channel(s)".strip()})
            except onvif.OnvifAuthError:
                steps.append({"name": "ONVIF", "ok": False, "detail": "wrong username or password"})
            except onvif.OnvifError as e:
                steps.append({"name": "ONVIF", "ok": False, "detail": str(e)})
        else:
            steps.append({"name": f"ONVIF / web port {web_port}", "ok": False, "detail": "closed"})
    channel, stream = int(args.get("channel") or 1), args.get("stream") or "sub"
    snapshot, w, h, url = None, None, None, ""
    try:
        url = source_for(dev, channel, stream, password, extra_profiles)
        to = settings.get("timeouts") or {}
        frame = grab_with_retry(registry, url, {"transport": settings.get("transport", "tcp"),
                                                "connect_sec": to.get("connect_sec", 8), "read_sec": to.get("read_sec", 8)})
        h, w = frame.shape[:2]
        if h > PREVIEW_HEIGHT:
            frame = cv2.resize(frame, (int(w * PREVIEW_HEIGHT / h) // 2 * 2, PREVIEW_HEIGHT), interpolation=cv2.INTER_AREA)
        good, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if good:
            snapshot = base64.b64encode(buf.tobytes()).decode()
        steps.append({"name": f"Video channel {channel} ({stream})", "ok": True, "detail": f"{w}x{h}"})
    except (SourceError, prof.ProfileError, onvif.OnvifError) as e:
        steps.append({"name": f"Video channel {channel} ({stream})", "ok": False, "detail": str(e)})
    if snapshot is not None and not chans and args.get("inspect", True) and not p.get("snapshot"):
        # ONVIF off / no channel list: ask the maker's web API, else probe the channel addresses (RTSP DESCRIBE)
        found, how = channels.discover(p, host, rtsp_port, int(args.get("http_port") or 80), dev["username"], password,
                                       stream, args.get("rtsp_template", ""))
        if found:
            chans = found
            steps.append({"name": "Channels", "ok": True, "detail": f"{len(found)} channel(s) found ({how})"})
    names: dict[str, str] = {}
    if snapshot is not None and args.get("inspect", True) and p["id"] in ("hikvision", "dahua"):
        names = channels.names(p, host, int(args.get("http_port") or 80), dev["username"], password)
    ok = snapshot is not None
    return ok, {"channel_names": names, "ok": ok, "message": "Connected - picture received" if ok else "Not connected yet - see the steps",
                "steps": steps, "snapshot": snapshot, "width": w, "height": h, "info": info,
                "channels_found": chans, "onvif_uris": dev["options"].get("onvif_uris", {}),
                "url": prof.mask(url), "seconds": round(time.time() - t0, 1)}
