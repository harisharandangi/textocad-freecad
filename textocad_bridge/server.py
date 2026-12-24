# SPDX-License-Identifier: LGPL-2.1-or-later
# SPDX-FileCopyrightText: 2026 GadiDokan Private Limited
"""The host-agnostic side of the adapter: connections, pairing, sessions, idempotency and dispatch (X1).

Threads: the pipe's accept and reader threads only move bytes and queue requests. Every request is handled on
the
host thread by ``pump`` (FreeCAD's GUI thread through a QTimer, or the main thread of a headless run), because
FreeCAD documents must only be touched there. No live FreeCAD object ever crosses to another thread.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import queue
import secrets
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from . import ADAPTER_VERSION
from .wire import (
    PROTOCOL,
    BridgeFailure,
    FrameDecoder,
    client_proof,
    encode_frame,
    new_nonce,
    new_pairing_code,
    server_proof,
)

PAIRING_CODE_TTL = timedelta(minutes=10)
TOKEN_TTL = timedelta(hours=8)
MAX_PAIRING_FAILURES = 5
UNAUTHENTICATED = frozenset({"hello", "pair"})


def _os_name() -> str:
    # platform.release() can spawn "cmd /c ver" on Windows (hundreds of ms); the version tuple is instant.
    if sys.platform == "win32":
        version = sys.getwindowsversion()
        return f"Windows {version.major}.{version.minor}.{version.build} {platform.machine()}"
    return f"{platform.system()} {platform.machine()}"


_OS = _os_name()


class Host(Protocol):
    """What a CAD host adapter provides. Every call runs on the host thread."""

    kind: str
    version: str
    session_id: str

    def capabilities(self) -> list[str]: ...

    def handle(
        self, method: str, params: dict[str, Any], attachment: bytes | None = None
    ) -> tuple[dict[str, Any], bytes | None]: ...

    def revision(self, document: dict[str, Any]) -> str: ...

    def log(self, message: str) -> None: ...


@dataclass
class _Client:
    connection: Any
    server_nonce: str = field(default_factory=new_nonce)


@dataclass
class _Applied:
    op_id: str
    key: str
    digest: str
    document: dict[str, Any]
    reply: dict[str, Any]
    undone: bool = False


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def hosts_directory() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "TextoCAD" / "bridge" / "hosts"
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/textocad-{os.getuid()}"  # noqa: S108
    return Path(runtime) / "textocad-bridge" / "hosts"


class BridgeServer:
    def __init__(self, host: Host, pairing_code: str | None = None) -> None:
        self.host = host
        self._requests: queue.Queue[tuple[_Client, Any, bytes | None]] = queue.Queue()
        self._tokens: dict[str, datetime] = {}
        self._code = pairing_code or new_pairing_code()
        self._code_expires = _now() + PAIRING_CODE_TTL
        self._failures = 0
        self._applied: dict[str, _Applied] = {}
        self._listener: Any = None
        self._record: Path | None = None
        self.endpoint = ""
        self.handled = 0

    # -- lifecycle
    # ---------------------------------------------------------------------------------------------

    @property
    def pairing_code(self) -> str:
        return self._code

    def start(self) -> str:
        if sys.platform != "win32":
            raise NotImplementedError("X2: the Unix socket transport of the FreeCAD adapter is not built yet")
        from .winpipe import PipeListener

        self._listener = PipeListener(f"textocad-bridge-{self.host.kind}-{os.getpid()}", self._accept)
        self._listener.start()
        self.endpoint = self._listener.path
        directory = hosts_directory()
        directory.mkdir(parents=True, exist_ok=True)
        self._record = directory / f"{self.host.kind}-{os.getpid()}.json"
        record = {
            "protocol": PROTOCOL,
            "host": self.host.kind,
            "hostVersion": self.host.version,
            "pid": os.getpid(),
            "endpoint": self.endpoint,
            "startedAt": _iso(_now()),
        }
        self._record.write_text(json.dumps(record), encoding="utf-8")
        self.host.log(f"TextoCAD bridge listening. Pairing code: {self._code} (valid 10 minutes)")
        return self.endpoint

    def stop(self) -> None:
        if self._listener is not None:
            self._listener.close()
            self._listener = None
        if self._record is not None:
            self._record.unlink(missing_ok=True)
            self._record = None

    def new_pairing_code(self) -> str:
        self._code = new_pairing_code()
        self._code_expires = _now() + PAIRING_CODE_TTL
        self._failures = 0
        self.host.log(f"TextoCAD bridge pairing code: {self._code} (valid 10 minutes)")
        return self._code

    # -- I/O threads
    # -------------------------------------------------------------------------------------------

    def _accept(self, connection: Any) -> None:
        client = _Client(connection)
        threading.Thread(
            target=self._read_loop, args=(client,), name="textocad-bridge-read", daemon=True
        ).start()

    def _read_loop(self, client: _Client) -> None:
        decoder = FrameDecoder()
        while True:
            chunk = client.connection.recv()
            if not chunk:
                break
            try:
                frames = decoder.push(chunk)
            except ValueError:
                break
            for payload, binary in frames:
                self._requests.put((client, payload, binary))
        client.connection.close()

    # -- host thread
    # -------------------------------------------------------------------------------------------

    def pump(self, max_items: int = 8, timeout: float = 0.0) -> int:
        """Handle up to ``max_items`` queued requests; wait up to ``timeout`` seconds for the first."""
        done = 0
        while done < max_items:
            try:
                if done == 0 and timeout > 0:
                    client, payload, attachment = self._requests.get(timeout=timeout)
                else:
                    client, payload, attachment = self._requests.get_nowait()
            except queue.Empty:
                break
            self._dispatch(client, payload, attachment)
            done += 1
        return done

    def _dispatch(self, client: _Client, payload: Any, attachment: bytes | None = None) -> None:
        request_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(request_id, str) or not request_id:
            client.connection.close()
            return
        binary: bytes | None = None
        try:
            if payload.get("v") != 0:
                raise BridgeFailure("BAD_REQUEST", "unknown frame version")
            method = payload.get("method")
            params = payload.get("params") or {}
            if not isinstance(method, str) or not isinstance(params, dict):
                raise BridgeFailure("BAD_REQUEST", "a request needs a method and a params object")
            if method not in UNAUTHENTICATED:
                self._check_token(payload.get("token"))
            result, binary = self._call(client, method, params, attachment)
            reply: dict[str, Any] = {"v": 0, "id": request_id, "ok": True, "result": result}
        except BridgeFailure as failure:
            reply = {
                "v": 0,
                "id": request_id,
                "ok": False,
                "error": {"code": failure.code, "message": failure.message},
            }
            binary = None
        except Exception as error:  # noqa: BLE001 (a host bug must not kill the bridge; the client gets a code)
            reply = {
                "v": 0,
                "id": request_id,
                "ok": False,
                "error": {"code": "INTERNAL", "message": repr(error)},
            }
            binary = None
        self.handled += 1
        try:
            frame = encode_frame(reply, binary)
        except BridgeFailure as failure:
            # A reply over the frame limit is refused with its code, not dropped (a whole hierarchy.read of a
            # very large assembly; the client reads it in pages instead).
            message = f"{failure.message}; read a large hierarchy in pages"
            error = {"code": failure.code, "message": message}
            frame = encode_frame({"v": 0, "id": request_id, "ok": False, "error": error})
        try:
            client.connection.send(frame)
        except OSError:
            client.connection.close()

    def _check_token(self, token: Any) -> None:
        if not isinstance(token, str) or token not in self._tokens:
            raise BridgeFailure("UNAUTHORIZED", "pair with the code shown in the host first")
        if self._tokens[token] <= _now():
            del self._tokens[token]
            raise BridgeFailure("SESSION_EXPIRED", "the session expired; pair again")

    def _call(
        self, client: _Client, method: str, params: dict[str, Any], attachment: bytes | None = None
    ) -> tuple[dict[str, Any], bytes | None]:
        if method == "hello":
            return self._hello(client, params), None
        if method == "pair":
            return self._pair(client, params), None
        if method not in self.host.capabilities():
            raise BridgeFailure("UNSUPPORTED", f"{method} is not implemented by the {self.host.kind} adapter")
        if method == "session.list":
            return self.host.handle(method, params)
        if method == "change.apply":
            return self._apply(params, attachment), None
        if method == "revision.get":
            return self._revision_get(params), None
        result, binary = self.host.handle(method, params)
        if method == "undo":
            for applied in self._applied.values():
                if applied.op_id == params.get("opId"):
                    applied.undone = True
        return result, binary

    def _hello(self, client: _Client, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("protocol") != PROTOCOL:
            raise BridgeFailure("UNSUPPORTED", f"this adapter speaks {PROTOCOL}")
        return {
            "protocol": PROTOCOL,
            "host": self.host.kind,
            "hostVersion": self.host.version,
            "os": _OS,
            "adapterVersion": ADAPTER_VERSION,
            "capabilities": ["hello", "pair", *self.host.capabilities()],
            "pid": os.getpid(),
            "serverNonce": client.server_nonce,
        }

    def _pair(self, client: _Client, params: dict[str, Any]) -> dict[str, Any]:
        if self._failures >= MAX_PAIRING_FAILURES:
            raise BridgeFailure("PAIRING_LOCKED", "too many wrong codes; show a new code in the host")
        if _now() >= self._code_expires:
            raise BridgeFailure("PAIRING_FAILED", "the pairing code expired; show a new code in the host")
        client_nonce = params.get("clientNonce")
        proof = params.get("proof")
        if not isinstance(client_nonce, str) or len(client_nonce) < 16 or not isinstance(proof, str):
            raise BridgeFailure("BAD_REQUEST", "pair needs clientNonce and proof")
        expected = client_proof(self._code, client.server_nonce, client_nonce)
        if not secrets.compare_digest(expected, proof):
            self._failures += 1
            raise BridgeFailure("PAIRING_FAILED", "the pairing code does not match")
        token = secrets.token_urlsafe(32)
        expires = _now() + TOKEN_TTL
        self._tokens[token] = expires
        result = {
            "token": token,
            "expiresAt": _iso(expires),
            "serverProof": server_proof(self._code, client.server_nonce, client_nonce),
        }
        self.new_pairing_code()  # One code, one pairing.
        return result

    def _apply(self, envelope: dict[str, Any], attachment: bytes | None = None) -> dict[str, Any]:
        key = envelope.get("idempotencyKey")
        op_id = envelope.get("opId")
        if not isinstance(key, str) or not key or not isinstance(op_id, str) or not op_id:
            raise BridgeFailure("BAD_REQUEST", "a mutation needs opId and idempotencyKey")
        digest = hashlib.sha256(json.dumps(envelope, sort_keys=True).encode()).hexdigest()
        earlier = self._applied.get(key)
        if earlier is not None:
            if earlier.digest != digest:
                raise BridgeFailure(
                    "IDEMPOTENCY_CONFLICT", "this idempotency key was used for a different change"
                )
            return {**earlier.reply, "replayed": True}
        if envelope.get("session") != self.host.session_id:
            raise BridgeFailure("WRONG_SESSION", "the change was planned against another host session")
        if len(envelope.get("targets") or []) != len(envelope.get("values") or []):
            raise BridgeFailure("BAD_REQUEST", "targets and values must pair up one to one")
        result, _ = self.host.handle("change.apply", envelope, attachment)
        reply = {**result, "opId": op_id, "replayed": False}
        self._applied[key] = _Applied(op_id, key, digest, envelope["document"], reply)
        return reply

    def _revision_get(self, params: dict[str, Any]) -> dict[str, Any]:
        document = params.get("document")
        if not isinstance(document, dict):
            raise BridgeFailure("BAD_REQUEST", "revision.get needs a document")
        revision = self.host.revision(document)
        keys = params.get("idempotencyKeys") or []
        applied = [
            {
                "opId": item.op_id,
                "idempotencyKey": item.key,
                "document": item.document,
                "appliedRevision": item.reply["appliedRevision"],
                "undoLabel": item.reply["undoLabel"],
                "undone": item.undone,
            }
            for key in keys
            if (item := self._applied.get(key)) is not None and item.document.get("id") == document.get("id")
        ]
        return {"revision": revision, "applied": applied}

    def serve(self, until: Any, poll: float = 0.05) -> None:
        """Headless loop on the calling thread: pump requests until ``until()`` is true."""
        while not until():
            self.pump(max_items=8, timeout=poll)
            time.sleep(0)
