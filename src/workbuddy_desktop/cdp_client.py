"""Zero-dependency RFC 6455 loopback WebSocket CDP client."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from .errors import CdpConnectionError
from .workbuddy_host import (
    DEFAULT_CDP_HOST,
    DEFAULT_CDP_PORT,
    find_workbuddy_renderer_target,
    validate_loopback_host,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_PEER_IPS = frozenset({"127.0.0.1", "::1"})


def _validate_ws_url(ws_url: str, expected_port: int) -> tuple[str, int, str]:
    parsed = urlparse(ws_url)
    if parsed.scheme != "ws":
        raise CdpConnectionError("cdp_invalid_ws_url", f"Unexpected WebSocket scheme in {ws_url!r}", retryable=False)
    host = validate_loopback_host(parsed.hostname or "")
    port = parsed.port or expected_port
    if int(port) != int(expected_port):
        raise CdpConnectionError(
            "cdp_port_mismatch",
            f"CDP WebSocket port {port} does not match expected port {expected_port}",
            retryable=False,
        )
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    return host, int(port), path


class LoopbackCdpSession:
    """Minimal, thread-isolated RFC 6455 CDP client bound strictly to loopback."""

    def __init__(self, ws_url: str, *, expected_port: int, connect_timeout_sec: float = 5.0) -> None:
        self.ws_url = ws_url
        self._host, self._port, self._path = _validate_ws_url(ws_url, expected_port)
        self._sock: Optional[socket.socket] = None
        self._recv_buf = bytearray()
        self._next_id = 0
        self._connect(connect_timeout_sec)

    @classmethod
    def connect_workbuddy(
        cls,
        *,
        host: str = DEFAULT_CDP_HOST,
        port: int = DEFAULT_CDP_PORT,
        connect_timeout_sec: float = 5.0,
    ) -> "LoopbackCdpSession":
        safe_host = validate_loopback_host(host)
        target = find_workbuddy_renderer_target(safe_host, port, timeout_sec=min(connect_timeout_sec, 3.0))
        if not target:
            raise CdpConnectionError(
                "cdp_renderer_not_found",
                f"No WorkBuddy renderer page target found on {safe_host}:{port}",
                retryable=True,
                details={"cdp_host": safe_host, "cdp_port": int(port)},
            )
        ws_url = str(target.get("webSocketDebuggerUrl") or "")
        if not ws_url:
            raise CdpConnectionError(
                "cdp_missing_ws_url",
                f"WorkBuddy renderer target on {safe_host}:{port} did not expose webSocketDebuggerUrl",
                retryable=True,
            )
        return cls(ws_url, expected_port=int(port), connect_timeout_sec=connect_timeout_sec)

    def _connect(self, timeout_sec: float) -> None:
        sock = socket.create_connection((self._host, self._port), timeout=timeout_sec)
        try:
            peer_ip = sock.getpeername()[0]
            if peer_ip not in _LOOPBACK_PEER_IPS:
                raise CdpConnectionError(
                    "non_loopback_peer",
                    f"Connected CDP socket peer {peer_ip!r} is not loopback; refusing connection.",
                    retryable=False,
                )
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            origin = f"http://{self._host}:{self._port}"
            req = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {self._host}:{self._port}\r\n"
                f"Origin: {origin}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)

            header_bytes = bytearray()
            while b"\r\n\r\n" not in header_bytes:
                chunk = sock.recv(4096)
                if not chunk:
                    raise CdpConnectionError("cdp_handshake_eof", "EOF during CDP WebSocket handshake", retryable=True)
                header_bytes.extend(chunk)
                if len(header_bytes) > 65536:
                    raise CdpConnectionError("cdp_handshake_oversize", "Oversized HTTP response during CDP handshake", retryable=False)

            idx = header_bytes.index(b"\r\n\r\n")
            raw_headers = bytes(header_bytes[:idx]).decode("latin-1")
            leftover = header_bytes[idx + 4 :]
            lines = raw_headers.split("\r\n")
            if not lines or "101" not in lines[0]:
                raise CdpConnectionError(
                    "cdp_handshake_rejected",
                    f"CDP WebSocket upgrade rejected: {lines[0] if lines else 'empty'}",
                    retryable=True,
                )
            headers: Dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            expected_accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
            if headers.get("sec-websocket-accept") != expected_accept:
                raise CdpConnectionError("cdp_handshake_bad_accept", "Invalid Sec-WebSocket-Accept from CDP endpoint", retryable=False)

            self._sock = sock
            self._recv_buf = bytearray(leftover)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> "LoopbackCdpSession":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if self._sock is None:
            raise CdpConnectionError("cdp_closed", "CDP WebSocket session is closed", retryable=True)
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _read_exact(self, n: int, deadline: float) -> bytes:
        assert self._sock is not None
        while len(self._recv_buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise CdpConnectionError("cdp_timeout", "Timed out waiting for CDP response frame", retryable=True)
            self._sock.settimeout(min(rem, 2.0))
            try:
                chunk = self._sock.recv(max(4096, n - len(self._recv_buf)))
            except socket.timeout:
                continue
            except OSError as exc:
                raise CdpConnectionError("cdp_socket_error", f"CDP socket read failed: {exc}", retryable=True) from exc
            if not chunk:
                raise CdpConnectionError("cdp_closed", "CDP WebSocket closed unexpectedly", retryable=True)
            self._recv_buf.extend(chunk)
        out = bytes(self._recv_buf[:n])
        del self._recv_buf[:n]
        return out

    def _recv_message(self, deadline: float) -> str:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask_key = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == 0x9:  # Ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x8:  # Close
                raise CdpConnectionError("cdp_closed", "CDP peer closed WebSocket connection", retryable=True)
            fragments.append(payload)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, *, timeout_sec: float = 30.0) -> Dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        body = json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        self._send_frame(0x1, body)
        deadline = time.monotonic() + float(timeout_sec)
        while True:
            raw = self._recv_message(deadline)
            msg = json.loads(raw)
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                err = msg["error"]
                raise CdpConnectionError(
                    "cdp_protocol_error",
                    f"CDP method {method} failed: {err}",
                    retryable=False,
                    details={"method": method, "cdp_error": err},
                )
            return msg.get("result") or {}

    def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        timeout_sec: float = 30.0,
    ) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": bool(await_promise),
                "returnByValue": True,
                "userGesture": True,
            },
            timeout_sec=timeout_sec,
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            exc_obj = details.get("exception") or {}
            desc = exc_obj.get("description") or details.get("text") or "JS evaluation error"
            raise CdpConnectionError(
                "cdp_js_exception",
                str(desc),
                retryable=False,
                details={"exceptionDetails": details},
            )
        remote = result.get("result") or {}
        if remote.get("type") == "undefined":
            return None
        if "value" in remote:
            return remote["value"]
        return remote
