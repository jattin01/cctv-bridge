"""Connectors read pictures from one kind of source. Extensions add their own.

Built in:  rtsp / rtsps (DVR, NVR, IP camera)  ·  http(s) MJPEG / HLS stream  ·  http(s) snapshot (.jpg)  ·
           webcam:N (camera of this machine)

Extensions: a Python file in <home>/plugins/ with

    def register(registry):
        registry.add_connector(MyConnector())          # reads a new kind of source
        registry.add_profile({...})                    # a connector profile (see profiles.py)
        registry.add_discovery(my_finder)              # my_finder(settings) -> [found device dicts]

Only files an administrator of this machine copied there are loaded; the portal can never send code.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import time
from pathlib import Path
from typing import Callable, Iterator, Protocol

log = logging.getLogger("cctv-bridge")


class SourceError(Exception):
    """The source could not be opened / stopped sending. The message is shown in the portal."""


class Connector(Protocol):
    name: str

    def handles(self, source: str) -> bool: ...

    def frames(self, source: str, opts: dict, stop) -> Iterator: ...   # yields BGR numpy frames


class Registry:
    def __init__(self) -> None:
        self.connectors: list = []
        self.profiles: list[dict] = []
        self.discovery: list[Callable[[dict], list[dict]]] = []
        self.plugins: list[str] = []

    def add_connector(self, c) -> None:
        self.connectors.insert(0, c)            # extensions win over built-ins for the same source

    def add_profile(self, p: dict) -> None:
        self.profiles.append(p)

    def add_discovery(self, fn) -> None:
        self.discovery.append(fn)

    def for_source(self, source: str):
        for c in self.connectors:
            try:
                if c.handles(source):
                    return c
            except Exception:  # noqa: BLE001 - a broken extension must not stop the others
                log.exception("connector %s failed in handles()", getattr(c, "name", c))
        raise SourceError(f"no connector for this kind of address ({source.split(':', 1)[0]})")


def default_registry(plugins_dir: Path | None = None) -> Registry:
    from .builtin import HttpStream, Rtsp, Snapshot, Webcam
    r = Registry()
    for c in (Webcam(), HttpStream(), Snapshot(), Rtsp()):
        r.connectors.append(c)
    if plugins_dir:
        load_plugins(plugins_dir, r)
    return r


def load_plugins(d: Path, r: Registry) -> None:
    if not d.is_dir():
        return
    for f in sorted(d.glob("*.py")):
        if not _safe_file(f):
            log.warning("Extension %s skipped: it must belong to the administrator and not be writable by others", f.name)
            continue
        try:
            spec = importlib.util.spec_from_file_location(f"cctvbridge_plugin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)            # type: ignore[union-attr]
            mod.register(r)
            r.plugins.append(f.stem)
            log.info("Extension loaded: %s", f.stem)
        except Exception:  # noqa: BLE001
            log.exception("Extension %s failed to load", f.name)


def _safe_file(f: Path) -> bool:
    if os.name == "nt":
        return True                                 # ProgramData ACLs: only administrators can write there
    st = f.stat()
    return st.st_uid in (0, os.geteuid()) and not (st.st_mode & 0o022)


def backoff_waits(initial: float, maximum: float):
    """3, 6, 12 ... up to maximum seconds (reset by the caller after a working period)."""
    w = initial
    while True:
        yield w
        w = min(maximum, w * 2)


def sleep_until(stop, seconds: float) -> bool:
    """Wait; True when stop was set meanwhile."""
    end = time.time() + seconds
    while time.time() < end:
        if stop.wait(min(0.5, end - time.time())):
            return True
    return stop.is_set()
