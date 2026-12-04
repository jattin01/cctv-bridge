"""Crypto shared by the CCTV Bridge and the portal (the portal keeps an identical copy in src/bridgehub/crypto.py).

- Signed documents (configs, update manifests): canonical JSON + Ed25519. The bridge pins the portal's public
  signing key at pairing time and refuses anything that is not signed by it.
- Sealed secrets (device passwords sent to one bridge): X25519 (ephemeral) + HKDF-SHA256 + AES-256-GCM.
  Only the bridge's private key can open them; the portal keeps no readable copy.
- Local secrets (direct-mode device passwords on the portal, passwords on the bridge PC): AES-256-GCM with a
  random key file readable only by the service user.

Format of a sealed / encrypted value: "v1." + base64url(bytes). Never log these values.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SEAL_INFO = b"cctv-bridge-seal-v1"
PREFIX = "v1."


class CryptoError(ValueError):
    pass


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def canonical(doc: dict) -> bytes:
    """The exact bytes that are signed: sorted keys, no spaces, UTF-8."""
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


# ---------------------------------------------------------------- key files
def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_or_create_ed25519(path: Path) -> Ed25519PrivateKey:
    if path.exists():
        return Ed25519PrivateKey.from_private_bytes(b64d(path.read_text().strip()))
    key = Ed25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    _write_private(path, b64e(raw).encode())
    return key


def load_or_create_x25519(path: Path) -> X25519PrivateKey:
    if path.exists():
        return X25519PrivateKey.from_private_bytes(b64d(path.read_text().strip()))
    key = X25519PrivateKey.generate()
    raw = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    _write_private(path, b64e(raw).encode())
    return key


def load_or_create_aes(path: Path) -> bytes:
    if path.exists():
        key = b64d(path.read_text().strip())
        if len(key) != 32:
            raise CryptoError(f"{path} is not a 256-bit key")
        return key
    key = AESGCM.generate_key(bit_length=256)
    _write_private(path, b64e(key).encode())
    return key


def public_b64(key: Ed25519PrivateKey | X25519PrivateKey) -> str:
    return b64e(key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def fingerprint(pub_b64: str) -> str:
    """Short, human-comparable id of a public key (shown in the portal and the bridge)."""
    h = hashes.Hash(hashes.SHA256())
    h.update(b64d(pub_b64))
    d = h.finalize().hex().upper()
    return "-".join(d[i:i + 4] for i in range(0, 16, 4))


# ---------------------------------------------------------------- signatures
def sign(key: Ed25519PrivateKey, doc: dict) -> dict:
    """{"doc": doc, "sig": base64url(Ed25519(canonical(doc)))}"""
    return {"doc": doc, "sig": b64e(key.sign(canonical(doc)))}


def verify(pub_b64: str, signed: dict) -> dict:
    """The signed document, or CryptoError when the signature is not from this key."""
    try:
        doc, sig = signed["doc"], b64d(signed["sig"])
        Ed25519PublicKey.from_public_bytes(b64d(pub_b64)).verify(sig, canonical(doc))
        return doc
    except (KeyError, TypeError, ValueError, InvalidSignature) as e:
        raise CryptoError("signature check failed") from e


def verify_bytes(pub_b64: str, data: bytes, sig_b64: str) -> None:
    try:
        Ed25519PublicKey.from_public_bytes(b64d(pub_b64)).verify(b64d(sig_b64), data)
    except (ValueError, InvalidSignature) as e:
        raise CryptoError("signature check failed") from e


# ---------------------------------------------------------------- sealed box (to one bridge)
def _seal_key(shared: bytes, eph_pub: bytes, rcpt_pub: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + rcpt_pub, info=SEAL_INFO).derive(shared)


def seal(recipient_pub_b64: str, plaintext: str, aad: str = "") -> str:
    rcpt = b64d(recipient_pub_b64)
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _seal_key(eph.exchange(X25519PublicKey.from_public_bytes(rcpt)), eph_pub, rcpt)
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode(), aad.encode())
    return PREFIX + b64e(eph_pub + nonce + ct)


def unseal(private: X25519PrivateKey, sealed: str, aad: str = "") -> str:
    if not sealed.startswith(PREFIX):
        raise CryptoError("unknown sealed format")
    raw = b64d(sealed[len(PREFIX):])
    if len(raw) < 32 + 12 + 16:
        raise CryptoError("sealed value too short")
    eph_pub, nonce, ct = raw[:32], raw[32:44], raw[44:]
    my_pub = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _seal_key(private.exchange(X25519PublicKey.from_public_bytes(eph_pub)), eph_pub, my_pub)
    try:
        return AESGCM(key).decrypt(nonce, ct, aad.encode()).decode()
    except InvalidTag as e:
        raise CryptoError("sealed value cannot be opened with this key") from e


# ---------------------------------------------------------------- local encryption (one key file)
def encrypt(key: bytes, plaintext: str, aad: str = "") -> str:
    nonce = os.urandom(12)
    return PREFIX + b64e(nonce + AESGCM(key).encrypt(nonce, plaintext.encode(), aad.encode()))


def decrypt(key: bytes, value: str, aad: str = "") -> str:
    if not value:
        return ""
    if not value.startswith(PREFIX):
        raise CryptoError("unknown encrypted format")
    raw = b64d(value[len(PREFIX):])
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], aad.encode()).decode()
    except InvalidTag as e:
        raise CryptoError("wrong key or the value was changed") from e
