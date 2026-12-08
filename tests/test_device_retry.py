"""Connection test retries: a passing network blip is tried again; a wrong login never (recorders lock the account)."""
import pytest

from cctvbridge import devices
from cctvbridge.connectors import SourceError


def flaky(errors):
    calls = []

    def grab(registry, url, opts):
        calls.append(url)
        if len(calls) <= len(errors):
            raise SourceError(errors[len(calls) - 1])
        return "frame"
    return grab, calls


def test_transient_error_is_retried():
    grab, calls = flaky(["the camera did not answer (address, port, login or RTSP turned off) - Connection timed out"])
    assert devices.grab_with_retry(None, "rtsp://x", {}, wait=0, grab=grab) == "frame"
    assert len(calls) == 2


@pytest.mark.parametrize("err", ["the camera did not answer (address, port, login or RTSP turned off) - "
                                 "method DESCRIBE failed: 401 Unauthorized", "wrong username or password (401)"])
def test_login_error_is_not_retried(err):
    grab, calls = flaky([err, err])
    with pytest.raises(SourceError):
        devices.grab_with_retry(None, "rtsp://x", {}, wait=0, grab=grab)
    assert len(calls) == 1


def test_gives_up_after_the_retries():
    grab, calls = flaky(["timeout"] * 5)
    with pytest.raises(SourceError):
        devices.grab_with_retry(None, "rtsp://x", {}, tries=2, wait=0, grab=grab)
    assert len(calls) == 2


def test_auth_words():
    assert devices.is_auth_error("method DESCRIBE failed: 401 Unauthorized")
    assert not devices.is_auth_error("the camera did not answer (address, port, login or RTSP turned off) - Connection timed out")
