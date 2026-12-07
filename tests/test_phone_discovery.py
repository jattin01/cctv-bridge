"""Phone cameras (IP Webcam app) found by a scan: open or with a login, a small picture, MAC lookup never fails."""
import base64
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np
import pytest

from cctvbridge import discovery


def _jpeg() -> bytes:
    img = np.zeros((480, 640, 3), np.uint8)
    img[:, :, 1] = 200
    return cv2.imencode(".jpg", img)[1].tobytes()


class Phone(BaseHTTPRequestHandler):
    mode = "open"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.mode == "login" and self.headers.get("Authorization") is None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="IP Webcam"')
            self.end_headers()
            return
        if self.mode == "router" or self.path != "/shot.jpg":
            body = b"<html>router</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = _jpeg()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def phone():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Phone)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def test_open_phone_has_a_small_picture(phone):
    Phone.mode = "open"
    f = discovery.ipwebcam("127.0.0.1", phone)
    assert f["auth"] is False
    raw = base64.b64decode(f["thumb"])
    img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[1] == 200 and len(f["thumb"]) < 40000


def test_phone_with_login_is_marked(phone):
    Phone.mode = "login"
    assert discovery.ipwebcam("127.0.0.1", phone) == {"auth": True, "thumb": ""}


def test_router_page_is_not_a_phone(phone):
    Phone.mode = "router"
    assert discovery.ipwebcam("127.0.0.1", phone) is None
    assert discovery.ipwebcam("127.0.0.1", 1) is None          # nothing listening


def test_mac_and_name_lookups_never_fail():
    assert discovery.mac_of("127.0.0.1") in ("", ) or len(discovery.mac_of("127.0.0.1")) == 17
    assert isinstance(discovery.host_name("192.0.2.1"), str)
