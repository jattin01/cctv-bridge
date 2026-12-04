"""Logging: a rotating file on this machine + warnings/errors shipped to the portal with the heartbeat.
Every line goes through mask(): camera passwords never reach a log file or the portal."""
from __future__ import annotations

import logging
import logging.handlers
import sys
import threading
import time
from collections import deque
from pathlib import Path

from .profiles import mask


class MaskFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        record.msg, record.args = mask(msg), ()
        return True


class Shipper(logging.Handler):
    """Keeps WARNING and above (and INFO lines marked ship=True) until the next heartbeat takes them."""

    def __init__(self, maxlen: int = 300) -> None:
        super().__init__(logging.INFO)
        self.q: deque = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING or getattr(record, "ship", False):
            with self._lock:
                self.q.append({"ts": record.created, "level": record.levelname, "message": mask(record.getMessage())[:500]})

    def drain(self, n: int = 200) -> list[dict]:
        with self._lock:
            out = [self.q.popleft() for _ in range(min(n, len(self.q)))]
        return out

    def give_back(self, lines: list[dict]) -> None:
        with self._lock:
            for ln in reversed(lines):
                self.q.appendleft(ln)


def setup(home: Path, level: str = "INFO") -> tuple[Path, Shipper]:
    d = home / "logs"
    d.mkdir(parents=True, exist_ok=True)
    path = d / "bridge.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    shipper = Shipper()
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    handlers: list[logging.Handler] = [fh, shipper]
    if sys.stderr and sys.stderr.isatty() or "--console" in sys.argv:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        handlers.append(sh)
    mf = MaskFilter()
    for h in handlers:
        h.addFilter(mf)
        root.addHandler(h)
    root.setLevel(getattr(logging, level, logging.INFO))
    for noisy in ("urllib3", "requests"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.Formatter.converter = time.localtime
    return path, shipper


def tail(path: Path, lines: int = 500) -> list[str]:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 400_000))
            data = f.read().decode("utf-8", errors="replace").splitlines()
        return [mask(x) for x in data[-lines:]]
    except OSError:
        return []
