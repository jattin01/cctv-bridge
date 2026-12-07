"""Channel count of a DVR without ONVIF: Hikvision ISAPI, Dahua CGI, RTSP DESCRIBE probe (with Digest login)."""
import hashlib
import re
import socket
import threading

import pytest

from cctvbridge import channels as chn
from cctvbridge import profiles as prof

USER, PASSWORD = "admin", "s3cret-Pw"


class FakeDvr:
    """RTSP server answering DESCRIBE: 200 for channels 1..n (Hikvision addresses), 404 others; Digest login."""

    def __init__(self, n: int, digest: bool = True, password: str = PASSWORD):
        self.n, self.digest, self.password = n, digest, password
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.requests = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                req = data.decode()
                self.requests.append(req)
                cseq = re.search(r"CSeq: (\d+)", req).group(1)
                uri = req.split(" ")[1]
                auth = re.search(r"Authorization: (.*)\r\n", req)
                if self.digest and not (auth and self._ok(auth.group(1), uri)):
                    c.sendall(f'RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Digest realm="dvr", '
                              f'nonce="abc123"\r\n\r\n'.encode())
                    continue
                m = re.search(r"/Streaming/Channels/(\d+)0[12]$", uri)
                code = "200 OK" if m and 1 <= int(m.group(1)) <= self.n else "404 Not Found"
                c.sendall(f"RTSP/1.0 {code}\r\nCSeq: {cseq}\r\nContent-Length: 0\r\n\r\n".encode())

    def _ok(self, header: str, uri: str) -> bool:
        f = dict(re.findall(r'(\w+)="?([^",]*)"?', header[6:]))
        ha1 = hashlib.md5(f"{USER}:dvr:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"DESCRIBE:{uri}".encode()).hexdigest()
        return f.get("response") == hashlib.md5(f"{ha1}:abc123:{ha2}".encode()).hexdigest()

    def close(self):
        self.sock.close()


@pytest.fixture
def no_http(monkeypatch):
    monkeypatch.setattr(chn, "_http_get", lambda *a, **k: None)      # ISAPI off: only the RTSP probe can tell


def test_rtsp_probe_finds_8_channels_with_digest(no_http):
    dvr = FakeDvr(8)
    try:
        found, how = chn.discover(prof.get("hikvision"), "127.0.0.1", dvr.port, 1, USER, PASSWORD)
    finally:
        dvr.close()
    assert found == list(range(1, 9)) and how == "RTSP"
    assert not any(PASSWORD in r for r in dvr.requests)              # only the Digest hash goes over the wire


def test_rtsp_probe_wrong_password_stops_at_once(no_http):
    dvr = FakeDvr(8, password="other")
    try:
        found, how = chn.discover(prof.get("hikvision"), "127.0.0.1", dvr.port, 1, USER, PASSWORD)
    finally:
        dvr.close()
    assert found == [] and how == ""
    assert len(dvr.requests) == 2                                    # channel 1 (+ login), then gave up


def test_rtsp_probe_without_login_and_4_channels(no_http):
    dvr = FakeDvr(4, digest=False)
    try:
        assert chn.discover(prof.get("hikvision"), "127.0.0.1", dvr.port, 1, "", "")[0] == [1, 2, 3, 4]
    finally:
        dvr.close()


def test_nothing_listening(no_http):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    assert chn.discover(prof.get("hikvision"), "127.0.0.1", port, 1, USER, PASSWORD) == ([], "")


def test_single_camera_profiles_are_not_probed():
    assert chn.discover(prof.get("ipwebcam"), "127.0.0.1", 8080, 8080, "", "") == ([], "")


class Resp:
    def __init__(self, code, text):
        self.status_code, self.text, self.headers = code, text, {}


def test_hikvision_isapi_counts_local_and_ip_channels(monkeypatch):
    local = "<VideoInputChannelList>" + "".join(
        f"<VideoInputChannel><id>{i}</id><name>Camera {i}</name></VideoInputChannel>" for i in range(1, 9)) + "</VideoInputChannelList>"
    proxy = "<InputProxyChannelList><InputProxyChannel><id>33</id></InputProxyChannel></InputProxyChannelList>"
    pages = {"/ISAPI/System/Video/inputs/channels": Resp(200, local), "/ISAPI/ContentMgmt/InputProxy/channels": Resp(200, proxy)}
    monkeypatch.setattr(chn, "_http_get", lambda url, *a, **k: pages[url.split(":80", 1)[1]])
    assert chn.discover(prof.get("hikvision"), "10.0.0.5", 554, 80, USER, PASSWORD) == ([*range(1, 9), 33], "ISAPI")


def test_dahua_cgi(monkeypatch):
    monkeypatch.setattr(chn, "_http_get", lambda url, *a, **k: Resp(200, "result=16") if "getCollect" in url else None)
    found, how = chn.discover(prof.get("dahua"), "10.0.0.6", 554, 80, USER, PASSWORD)
    assert found == list(range(1, 17)) and how == "Dahua CGI"
