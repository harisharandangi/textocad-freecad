# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""Frames and pairing proofs, byte-compatible with packages/cad-bridge/src/frame.ts and auth.ts."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import struct
from pathlib import Path
from typing import Any

HEADER = struct.Struct("<II")
MAX_JSON_BYTES = 8 * 1024 * 1024
MAX_BINARY_BYTES = 512 * 1024 * 1024

_SCHEMA_PATH = Path(__file__).with_name("contract.schema.json")
_CONTRACT: dict[str, Any] = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
PROTOCOL: str = _CONTRACT["x-protocol"]
CONTRACT: dict[str, Any] = _CONTRACT
CONTRACT_VERSION: str = _CONTRACT["x-contract"]
ERROR_CODES: frozenset[str] = frozenset(_CONTRACT["$defs"]["BridgeErrorCode"]["enum"])
METHODS: frozenset[str] = frozenset(_CONTRACT["$defs"]["BridgeMethod"]["enum"])

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


class BridgeFailure(Exception):
    """A refusal with a stable contract error code."""

    def __init__(self, code: str, message: str) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"{code} is not a contract error code")
        super().__init__(message)
        self.code = code
        self.message = message


def encode_frame(payload: dict[str, Any], binary: bytes | None = None) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    attachment = binary or b""
    if len(body) > MAX_JSON_BYTES or len(attachment) > MAX_BINARY_BYTES:
        raise BridgeFailure("INTERNAL", "reply is over the frame limit")
    return HEADER.pack(len(body), len(attachment)) + body + attachment


class FrameDecoder:
    def __init__(self) -> None:
        self._buffer = bytearray()

    def push(self, chunk: bytes) -> list[tuple[Any, bytes | None]]:
        self._buffer.extend(chunk)
        frames: list[tuple[Any, bytes | None]] = []
        while len(self._buffer) >= HEADER.size:
            json_length, bin_length = HEADER.unpack_from(self._buffer, 0)
            if json_length == 0 or json_length > MAX_JSON_BYTES or bin_length > MAX_BINARY_BYTES:
                raise ValueError("bad frame header")
            total = HEADER.size + json_length + bin_length
            if len(self._buffer) < total:
                break
            body = bytes(self._buffer[HEADER.size : HEADER.size + json_length])
            attachment = bytes(self._buffer[HEADER.size + json_length : total]) if bin_length else None
            del self._buffer[:total]
            frames.append((json.loads(body.decode("utf-8")), attachment))
        return frames


def normalise_code(code: str) -> str:
    return re.sub(r"[^0-9A-Z]", "", code.upper())


def new_pairing_code() -> str:
    raw = "".join(_ALPHABET[b % 32] for b in os.urandom(8))
    return f"{raw[:4]}-{raw[4:]}"


def new_nonce() -> str:
    return secrets.token_urlsafe(24)


def client_proof(code: str, server_nonce: str, client_nonce: str) -> str:
    message = f"textocad-bridge/pair/client\n{server_nonce}\n{client_nonce}".encode()
    return hmac.new(normalise_code(code).encode(), message, hashlib.sha256).hexdigest()


def server_proof(code: str, server_nonce: str, client_nonce: str) -> str:
    message = f"textocad-bridge/pair/server\n{client_nonce}\n{server_nonce}".encode()
    return hmac.new(normalise_code(code).encode(), message, hashlib.sha256).hexdigest()
