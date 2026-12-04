"""Where the bridge keeps its files, and what it remembers between restarts.

    <home>/identity.json     server, bridge id, token, the portal's signing key (mode 600)
    <home>/box.key           X25519 private key: opens device passwords sealed by the portal (mode 600)
    <home>/local.key         AES key for passwords typed on this machine (local UI) (mode 600)
    <home>/config.json       last signed config from the portal (kept so cameras run while the portal is down)
    <home>/local.json        cameras found / logged in on this machine (passwords encrypted with local.key)
    <home>/logs/bridge.log   rotating log (passwords masked)
    <home>/plugins/*.py      optional extensions (only files an administrator of this machine put there)

<home>: $CCTV_BRIDGE_HOME, else Windows %ProgramData%\\CCTVBridge, macOS /Library/Application Support/CCTVBridge
(service) or ~/Library/Application Support/CCTVBridge, Linux /var/lib/cctv-bridge (root) or ~/.config/cctv-bridge.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import crypto

_LOCK = threading.RLock()


def home() -> Path:
    env = os.environ.get("CCTV_BRIDGE_HOME")
    if env:
        p = Path(env)
    elif os.name == "nt":
        p = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "CCTVBridge"
    elif sys.platform == "darwin":
        p = (Path("/Library/Application Support/CCTVBridge") if os.geteuid() == 0
             else Path.home() / "Library" / "Application Support" / "CCTVBridge")
    else:
        p = Path("/var/lib/cctv-bridge") if os.geteuid() == 0 else Path.home() / ".config" / "cctv-bridge"
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def write_json(path: Path, data: dict, private: bool = True) -> None:
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@dataclass
class Identity:
    server: str = ""
    bridge_id: str = ""
    token: str = ""
    signing_pub: str = ""          # pinned at pairing: configs / updates must be signed with this key
    site: str = ""
    name: str = ""
    claim_poll: str = ""           # while waiting for an admin to type our claim code
    claim_code: str = ""
    claim_expires: float = 0.0

    @property
    def paired(self) -> bool:
        return bool(self.token and self.bridge_id and self.signing_pub)

    @classmethod
    def load(cls, h: Path) -> "Identity":
        d = read_json(h / "identity.json")
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})

    def save(self, h: Path) -> None:
        write_json(h / "identity.json", asdict(self))


@dataclass
class LocalCamera:
    """A camera added on this machine (auto-found webcam / phone, or logged in from the local page)."""
    key: str
    name: str
    kind: str                       # webcam | ipwebcam | ipcam | dvr | custom
    source: str = ""                # address without password ({user}/{password} filled in when opened)
    username: str = ""
    secret: str = ""                # encrypted with local.key
    enabled: bool = True


@dataclass
class LocalState:
    cameras: list[LocalCamera] = field(default_factory=list)
    found: list[dict] = field(default_factory=list)      # last scan

    @classmethod
    def load(cls, h: Path) -> "LocalState":
        d = read_json(h / "local.json")
        return cls(cameras=[LocalCamera(**c) for c in d.get("cameras", [])], found=d.get("found", []))

    def save(self, h: Path) -> None:
        write_json(h / "local.json", {"cameras": [asdict(c) for c in self.cameras], "found": self.found})


class Keys:
    def __init__(self, h: Path) -> None:
        self.box = crypto.load_or_create_x25519(h / "box.key")
        self.box_pub = crypto.public_b64(self.box)
        self.local = crypto.load_or_create_aes(h / "local.key")

    def open_sealed(self, sealed: str, bridge_id: str) -> str:
        return crypto.unseal(self.box, sealed, bridge_id) if sealed else ""

    def enc_local(self, s: str) -> str:
        return crypto.encrypt(self.local, s, "local") if s else ""

    def dec_local(self, s: str) -> str:
        return crypto.decrypt(self.local, s, "local") if s else ""
