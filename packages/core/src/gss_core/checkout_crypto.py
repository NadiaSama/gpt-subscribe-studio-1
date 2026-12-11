"""Shared-key AES-256-GCM encryption compatible with redeem-worker and redeem-agent.

Wire format: ``base64(iv[12] || ciphertext || tag[16])``, matching
``vendor/recharge/executor-mac/redeem-agent/lib/crypto.js`` and
``vendor/recharge/redeem-worker/src/worker/lib/agent.ts`` (WebCrypto AES-GCM).
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from typing import Any, Dict

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

IV_LEN = 12
TAG_LEN = 16
KEY_LEN = 32
_HEX_KEY_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def key_to_bytes(key_str: str) -> bytes:
    """Decode a 32-byte shared key from 64-char hex or base64."""

    cleaned = str(key_str or "").strip()
    if not cleaned:
        raise ValueError("缺少共享密钥（CHECKOUT_SERVICE_KEY）")
    if _HEX_KEY_RE.fullmatch(cleaned):
        raw = bytes.fromhex(cleaned)
    else:
        try:
            raw = base64.b64decode(cleaned, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("共享密钥格式无效，须为 64 位 hex 或 base64") from exc
    if len(raw) != KEY_LEN:
        raise ValueError(f"共享密钥必须是 32 字节（hex 64 位或 base64），当前 {len(raw)} 字节")
    return raw


def encrypt_text(plaintext: str, key_str: str) -> str:
    """Encrypt UTF-8 plaintext into ``base64(iv[12] || ct || tag[16])``."""

    key = key_to_bytes(key_str)
    iv = os.urandom(IV_LEN)
    # AESGCM.encrypt returns ciphertext || tag (16 bytes), matching WebCrypto.
    ct_and_tag = AESGCM(key).encrypt(iv, str(plaintext).encode("utf-8"), None)
    return base64.b64encode(iv + ct_and_tag).decode("ascii")


def decrypt_text(b64_ciphertext: str, key_str: str) -> str:
    """Decrypt ``base64(iv[12] || ct || tag[16])`` back into UTF-8 text."""

    key = key_to_bytes(key_str)
    cleaned = str(b64_ciphertext or "").strip()
    if not cleaned:
        raise ValueError("密文为空")
    try:
        buf = base64.b64decode(cleaned, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("密文 base64 解码失败") from exc
    if len(buf) < IV_LEN + TAG_LEN:
        raise ValueError("密文过短")
    iv = buf[:IV_LEN]
    ct_and_tag = buf[IV_LEN:]
    pt = AESGCM(key).decrypt(iv, ct_and_tag, None)
    return pt.decode("utf-8")


def encrypt_json(obj: Any, key_str: str) -> str:
    """Serialize *obj* to JSON and encrypt with AES-256-GCM."""

    return encrypt_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")), key_str)


def decrypt_json(b64_ciphertext: str, key_str: str) -> Any:
    """Decrypt AES-256-GCM ciphertext and parse JSON."""

    return json.loads(decrypt_text(b64_ciphertext, key_str))


def generate_key_hex() -> str:
    """Generate a new random 32-byte key encoded as 64 lowercase hex chars."""

    return os.urandom(KEY_LEN).hex()


class NonceReplayCache:
    """In-memory TTL set for rejecting replayed envelope nonces within a window."""

    def __init__(self, window_ms: int = 5 * 60_000, max_entries: int = 10_000) -> None:
        self._window_ms = window_ms
        self._max_entries = max_entries
        self._seen: Dict[str, int] = {}
        self._lock = threading.Lock()

    def check_and_record(self, nonce: str, now_ms: int | None = None) -> bool:
        """Return ``True`` if *nonce* is fresh (and record it); ``False`` on replay."""

        now = int(time.time() * 1000) if now_ms is None else int(now_ms)
        cutoff = now - self._window_ms
        with self._lock:
            expired = [k for k, seen_at in self._seen.items() if seen_at < cutoff]
            for k in expired:
                self._seen.pop(k, None)
            if nonce in self._seen:
                return False
            if len(self._seen) >= self._max_entries:
                oldest = min(self._seen.items(), key=lambda item: item[1])[0]
                self._seen.pop(oldest, None)
            self._seen[nonce] = now
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


__all__ = [
    "IV_LEN",
    "TAG_LEN",
    "KEY_LEN",
    "NonceReplayCache",
    "decrypt_json",
    "decrypt_text",
    "encrypt_json",
    "encrypt_text",
    "generate_key_hex",
    "key_to_bytes",
]
