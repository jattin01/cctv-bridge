"""Devices the portal assigned to this bridge: stream addresses, connection tests, previews."""
from __future__ import annotations

import base64
import logging
import re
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


# why the video step of a connection test failed, from FFmpeg's / the recorder's own words (bridge 2.6.0)
LOGIN_TEXT = "wrong username or password (the recorder may lock the account after several wrong tries)"
NOSTREAM_TEXT = "this channel/stream does not exist on the recorder - try channel 1 or main stream"
_LOGIN_WORDS = ("401", "unauthorized", "authorization failed", "403 forbidden")
_NOSTREAM_WORDS = ("404", "not found", "454", "session not found", "stream not found")


_LOGIN_RE = re.compile(r"\b401\b|unauthori[sz]ed|authorization failed")


def login_refused(text: str) -> bool:
    """FFmpeg / recorder text says the login was refused. "401" only as a word: FFmpeg's pointer addresses
    ([h264 @ 0x55d4401e2c0]) must not look like a refused login."""
    return bool(_LOGIN_RE.search((text or "").lower()))


def video_reason(text: str = "", rtsp_status: int | None = None) -> str | None:
    """Plain reason for a failed picture: wrong login / no such channel or stream; None = keep the usual message
    (connection refused, timeout ...). `text` = FFmpeg's error output, `rtsp_status` = the recorder's answer to an
    RTSP DESCRIBE (0 / None = no answer)."""
    t = (text or "").lower()
    if login_refused(t) or "403 forbidden" in t or rtsp_status in (401, 403):
        return LOGIN_TEXT
    if any(w in t for w in _NOSTREAM_WORDS) or rtsp_status in (404, 454):
        return NOSTREAM_TEXT
    return None


def safe_text(text: str, password: str = "") -> str:
    """Error text for screens / logs: passwords in addresses and the password itself replaced by ***."""
    out = prof.mask(text or "")
    if password and len(password) >= 3:
        out = out.replace(password, "***")
    return out


def explain_video_failure(err: str, url: str, user: str, password: str, describe=None) -> str:
    """Detail for a failed video step: the reason (from FFmpeg's words, else one RTSP DESCRIBE with the login, like a
    player) + the masked original message."""
    reason = video_reason(err)
    if reason is None and url.lower().startswith(("rtsp://", "rtsps://")) and not is_auth_error(err):
        try:
            code = (describe or channels.describe)(url, user, password)
        except Exception:  # noqa: BLE001
            code = 0
        reason = video_reason("", code)
    msg = safe_text(err, password)
    return f"{reason} ({msg})" if reason else msg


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
    capture = capture_of(p["id"], args.get("capture"))
    if capture != "snapshot":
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
    refused = False
    if capture in ("snapshot", "auto"):        # bridge 2.6.2: test the mode the device will really use
        from . import hikcapture
        data, detail, refused = hikcapture.test_snapshot(
            {**dev, "id": args.get("device_id") or 0, "name": args.get("name") or host}, password, channel, stream)
        frame = None
        if data is not None:
            import numpy as np
            frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is not None:
            h, w = frame.shape[:2]
            if h > PREVIEW_HEIGHT:
                frame = cv2.resize(frame, (int(w * PREVIEW_HEIGHT / h) // 2 * 2, PREVIEW_HEIGHT), interpolation=cv2.INTER_AREA)
            good, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if good:
                snapshot = base64.b64encode(buf.tobytes()).decode()
            url = f"http://{host}:{dev['http_port']}/ISAPI/Streaming/channels/{channel}0{1 if stream == 'main' else 2}/picture"
        elif data is not None:
            detail = "the recorder's picture could not be read"
        if capture == "auto" and snapshot is None and not refused:
            detail += " - automatic mode will use the RTSP video instead"
        steps.append({"name": f"Snapshot channel {channel} ({stream}, web port {dev['http_port']})",
                      "ok": snapshot is not None, "detail": safe_text(detail, password)})
    if snapshot is None and not refused and capture != "snapshot":
        snapshot, w, h, url = _video_step(registry, settings, dev, channel, stream, password, extra_profiles, steps)
    snap_ok = capture != "rtsp" and bool(steps) and steps[-1]["name"].startswith("Snapshot") and steps[-1]["ok"]
    ok, res = _finish_test(args, p, host, rtsp_port, dev, password, stream, snapshot, w, h, url, steps, info, chans, t0)
    res["capture"] = "snapshot" if snap_ok or capture == "snapshot" else "rtsp"
    return ok, res


def capture_of(profile_id: str, capture) -> str:
    """How a device's channels are read: snapshot / auto only for Hikvision (bridge 2.6.2), else RTSP."""
    from .hikcapture import CAPTURES
    return capture if profile_id == "hikvision" and capture in CAPTURES else "rtsp"


def _video_step(registry, settings, dev, channel, stream, password, extra_profiles, steps):
    import cv2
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
        detail = explain_video_failure(str(e), url, dev["username"], password) if url else safe_text(str(e), password)
        steps.append({"name": f"Video channel {channel} ({stream})", "ok": False, "detail": detail})
    return snapshot, w, h, url


def _finish_test(args, p, host, rtsp_port, dev, password, stream, snapshot, w, h, url, steps, info, chans, t0):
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
