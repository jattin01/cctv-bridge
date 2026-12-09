"""Bridge command "stream_settings": read / change a recorder channel's sub-stream against a fake Hikvision ISAPI
and a fake Dahua CGI (local HTTP server with digest login, like the real recorders). No real recorder is touched."""
import hashlib
import http.server
import re
import threading

import pytest

try:
    from cctvbridge import dvrstream as D
except ImportError:
    from bridge.cctvbridge import dvrstream as D

USER, PASSWORD, REALM, NONCE = "admin", "s3cret!", "DS-7208", "abc123nonce"
HIK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<StreamingChannel version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">
<id>502</id><channelName>Camera 05</channelName><enabled>true</enabled>
<Video><enabled>true</enabled><videoInputChannelID>5</videoInputChannelID><videoCodecType>H.264</videoCodecType>
<videoScanType>progressive</videoScanType><videoResolutionWidth>352</videoResolutionWidth>
<videoResolutionHeight>288</videoResolutionHeight><videoQualityControlType>VBR</videoQualityControlType>
<constantBitRate>256</constantBitRate><fixedQuality>60</fixedQuality><vbrUpperCap>256</vbrUpperCap>
<maxFrameRate>1500</maxFrameRate><GovLength>30</GovLength></Video>
<Audio><enabled>false</enabled></Audio></StreamingChannel>"""
CAPS = ('<StreamingChannel><Video><videoResolutionWidth opt="352,640,704">352</videoResolutionWidth>'
        '<videoResolutionHeight opt="288,360,576">288</videoResolutionHeight>'
        '<maxFrameRate opt="2500,1500,1000,500,100">1500</maxFrameRate></Video></StreamingChannel>')


def _md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


class Fake(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), H)
        self.xml = {"502": HIK_XML}
        self.dahua = {"Width": "352", "Height": "288", "FPS": "15", "BitRate": "256", "BitRateControl": "VBR",
                      "Compression": "H.264"}
        self.puts = []
        self.unauth = 0


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _authed(self) -> bool:
        a = self.headers.get("Authorization") or ""
        if a.startswith("Digest "):
            f = dict(re.findall(r'(\w+)="?([^",]+)"?', a))
            ha1 = _md5(f"{USER}:{REALM}:{PASSWORD}")
            ha2 = _md5(f"{self.command}:{f.get('uri')}")
            want = _md5(f"{ha1}:{NONCE}:{f.get('nc')}:{f.get('cnonce')}:auth:{ha2}")
            if f.get("username") == USER and f.get("response") == want:
                return True
        self.server.unauth += 1
        self._send(401, b"", {"WWW-Authenticate": f'Digest realm="{REALM}", qop="auth", nonce="{NONCE}"'})
        return False

    def _send(self, code, body: bytes, headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authed():
            return
        srv: Fake = self.server
        m = re.match(r"^/ISAPI/Streaming/channels/(\d+)(/capabilities)?$", self.path)
        if m:
            if m.group(2):
                return self._send(200, CAPS.encode())
            x = srv.xml.get(m.group(1))
            return self._send(200, x.encode()) if x else self._send(404, b"")
        if self.path.startswith("/cgi-bin/configManager.cgi?action=getConfig&name=Encode"):
            body = "\r\n".join(f"table.Encode[4].ExtraFormat[0].Video.{k}={v}" for k, v in srv.dahua.items())
            return self._send(200, body.encode())
        if self.path.startswith("/cgi-bin/configManager.cgi?action=setConfig&"):
            for part in self.path.split("&")[1:]:
                k, v = part.split("=", 1)
                srv.dahua[k.rsplit(".", 1)[-1]] = v
            return self._send(200, b"OK\r\n")
        self._send(404, b"")

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        if not self._authed():
            return
        self.server.puts.append(body)
        m = re.match(r"^/ISAPI/Streaming/channels/(\d+)$", self.path)
        if "<videoResolutionWidth>1280<" in body:          # a size the channel does not offer
            return self._send(200, b"<ResponseStatus><statusCode>6</statusCode><subStatusCode>badParameters"
                                   b"</subStatusCode></ResponseStatus>")
        self.server.xml[m.group(1)] = body
        self._send(200, b"<ResponseStatus><statusCode>1</statusCode><statusString>OK</statusString></ResponseStatus>")


@pytest.fixture()
def fake():
    srv = Fake()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def _dev(srv, profile="hikvision"):
    return {"id": 9, "profile": profile, "host": "127.0.0.1", "http_port": srv.server_address[1], "username": USER}


def test_hikvision_read_shows_current_and_options(fake):
    out = D.run(_dev(fake), PASSWORD, 5, None)
    assert out["current"] == {"width": 352, "height": 288, "fps": 15.0, "bitrate_kbps": 256, "bitrate_mode": "VBR",
                              "codec": "H.264"}
    assert out["options"]["sizes"] == ["352x288", "640x360", "704x576"] and 25.0 in out["options"]["fps"]
    assert fake.puts == []                                  # reading never writes


def test_hikvision_set_changes_only_what_was_asked_and_reports_before_after(fake):
    out = D.run(_dev(fake), PASSWORD, 5, {"width": 704, "height": 576, "bitrate_kbps": 512})
    assert out["before"]["width"] == 352 and out["after"] == {**out["before"], "width": 704, "height": 576,
                                                              "bitrate_kbps": 512}
    put = fake.puts[-1]
    assert "<maxFrameRate>1500</maxFrameRate>" in put and "<GovLength>30</GovLength>" in put   # rest kept as it was
    assert "<constantBitRate>512</constantBitRate>" in put and "<vbrUpperCap>512</vbrUpperCap>" in put
    # restore = set the "before" values again
    back = D.run(_dev(fake), PASSWORD, 5, {k: out["before"][k] for k in ("width", "height", "fps", "bitrate_kbps")})
    assert back["after"] == out["before"]


def test_hikvision_errors(fake):
    with pytest.raises(D.StreamSettingsError, match="401"):
        D.run(_dev(fake), "wrong", 5, None)
    assert fake.unauth <= 3                                 # a wrong password is not retried (recorder lock-out)
    with pytest.raises(D.Unsupported):
        D.run(_dev(fake), PASSWORD, 7, None)                # no such channel
    with pytest.raises(D.StreamSettingsError, match="not offered"):
        D.run(_dev(fake), PASSWORD, 5, {"width": 1234, "height": 5})
    with pytest.raises(D.StreamSettingsError, match="1-30"):
        D.run(_dev(fake), PASSWORD, 5, {"fps": 60})
    with pytest.raises(D.Unsupported, match="not supported"):
        D.run(_dev(fake, "reolink"), PASSWORD, 5, None)
    with pytest.raises(D.StreamSettingsError, match="refused"):
        D.run(_dev(fake), PASSWORD, 5, {"width": 1280, "height": 720})


def test_dahua_read_and_set(fake):
    dev = _dev(fake, "dahua")
    assert D.run(dev, PASSWORD, 5, None)["current"]["fps"] == 15.0
    out = D.run(dev, PASSWORD, 5, {"width": 640, "height": 360, "fps": 10})
    assert out["before"]["width"] == 352 and out["after"]["width"] == 640 and out["after"]["fps"] == 10.0
    assert fake.dahua["BitRate"] == "256"                   # not asked: unchanged
