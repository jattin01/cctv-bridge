"""Automatic updates, safely:

1. the portal answers a manifest signed with its Ed25519 key (pinned at pairing) - anything else is refused;
2. the package is downloaded and its SHA-256 must match the signed manifest;
3. it is unpacked next to the running version (<app>/versions/<version>), tested (imports, right version);
4. <app>/current is switched and the bridge exits with code 3: the launcher starts the new version.
   If the new version crashes 3 times within a minute, the launcher switches back to <app>/previous.

<app> is CCTV_BRIDGE_APP, set by the launcher. Bridges run from source (developers) only report updates.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

from . import __version__, crypto

log = logging.getLogger("cctv-bridge")
RESTART_CODE = 3


class UpdateError(RuntimeError):
    pass


def app_dir() -> Path | None:
    p = os.environ.get("CCTV_BRIDGE_APP")
    return Path(p) if p and Path(p, "versions").is_dir() else None


def newer(a: str, b: str) -> bool:
    def parts(v):
        return tuple(int(x) if x.isdigit() else 0 for x in (v or "0").split("+")[0].split("."))
    return parts(a) > parts(b)


def check(portal, signing_pub: str) -> dict | None:
    """Verified manifest of a newer version, or None."""
    m = portal.update()
    if not m:
        return None
    doc = crypto.verify(signing_pub, m)                     # raises CryptoError
    if doc.get("product") != "cctv-bridge" or not newer(doc.get("version", ""), __version__):
        return None
    if doc["version"] in blocked():
        log.warning("Update %s is available but crashed here before - staying on %s", doc["version"], __version__)
        return None
    return doc


def blocked() -> set[str]:
    """Versions the launcher rolled back from (they crashed on this machine)."""
    app = app_dir()
    try:
        return set((app / "blocked_versions").read_text().split()) if app else set()
    except OSError:
        return set()


def _safe_extract(z: zipfile.ZipFile, dest: Path) -> None:
    root = dest.resolve()
    for m in z.infolist():
        target = (dest / m.filename).resolve()
        if not str(target).startswith(str(root) + os.sep) and target != root:
            raise UpdateError(f"unsafe path in the package: {m.filename}")
    z.extractall(dest)


def install(portal, doc: dict) -> str:
    """Download + verify + unpack + test + switch. Returns the new version (caller exits with RESTART_CODE)."""
    app = app_dir()
    if app is None:
        raise UpdateError("this bridge was not installed with the installer - update it by hand")
    ver = doc["version"]
    if not all(c.isdigit() or c == "." for c in ver):
        raise UpdateError("bad version in manifest")
    vdir = app / "versions"
    dl = vdir / f".download-{ver}.zip"
    portal.download(doc["url"], dl, max_bytes=int(doc.get("size") or 199_000_000) + 1024)
    h = hashlib.sha256(dl.read_bytes()).hexdigest()
    if h != doc["sha256"]:
        dl.unlink(missing_ok=True)
        raise UpdateError("downloaded package does not match the signed checksum - not installed")
    tmp = vdir / f".{ver}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    with zipfile.ZipFile(dl) as z:
        _safe_extract(z, tmp)
    dl.unlink(missing_ok=True)
    test = subprocess.run([sys.executable, "-c", "import cctvbridge, cctvbridge.agent; print(cctvbridge.__version__)"],
                          cwd=str(tmp), capture_output=True, text=True, timeout=120,
                          env={**os.environ, "PYTHONPATH": str(tmp)})
    if test.returncode != 0 or test.stdout.strip() != ver:
        shutil.rmtree(tmp, ignore_errors=True)
        raise UpdateError(f"new version failed its self-test: {(test.stderr or test.stdout)[-300:]}")
    final = vdir / ver
    shutil.rmtree(final, ignore_errors=True)
    tmp.rename(final)
    cur = (app / "current").read_text().strip() if (app / "current").exists() else __version__
    _write(app / "previous", cur)
    _write(app / "current", ver)
    _cleanup(vdir, keep={ver, cur})
    log.warning("Updated %s -> %s; restarting", cur, ver)
    return ver


def _write(p: Path, text: str) -> None:
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


def _cleanup(vdir: Path, keep: set[str]) -> None:
    for d in vdir.iterdir():
        if d.is_dir() and d.name not in keep and not d.name.startswith("."):
            shutil.rmtree(d, ignore_errors=True)
