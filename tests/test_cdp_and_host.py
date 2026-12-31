"""Tests for WorkBuddy install discovery, loopback guards, and RFC 6455 CDP client."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
from pathlib import Path

import pytest

from workbuddy_desktop.cdp_client import LoopbackCdpSession
from workbuddy_desktop.errors import CdpConnectionError
from workbuddy_desktop.workbuddy_host import (
    discover_workbuddy_install,
    is_workbuddy_renderer_url,
    validate_loopback_host,
)

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _ws_server_send_text(conn: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    header = bytearray([0x81])
    if len(payload) < 126:
        header.append(len(payload))
    elif len(payload) < 65536:
        header.append(126)
        header.extend(struct.pack("!H", len(payload)))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", len(payload)))
    conn.sendall(bytes(header) + payload)


def _ws_server_recv_frame(conn: socket.socket) -> tuple[int, bytes]:
    def read_exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    b1, b2 = read_exact(2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", read_exact(8))[0]
    mask = read_exact(4) if masked else b""
    payload = read_exact(length)
    if masked:
        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def test_validate_loopback_host_and_renderer_url() -> None:
    assert validate_loopback_host("127.0.0.1") == "127.0.0.1"
    assert validate_loopback_host("localhost") == "127.0.0.1"
    with pytest.raises(CdpConnectionError) as exc:
        validate_loopback_host("192.168.1.50")
    assert exc.value.reason_code == "non_loopback_cdp_host"

    assert is_workbuddy_renderer_url(
        "file:///C:/Program%20Files/WorkBuddy/versions/5.13.2/resources/app.asar/renderer/index.html?locale=zh-CN"
    )
    assert not is_workbuddy_renderer_url("https://example.com/index.html")
    assert not is_workbuddy_renderer_url("file:///C:/temp/evil.html")


def test_discover_workbuddy_install_prefers_last_launch_and_semver(tmp_path: Path) -> None:
    install_root = tmp_path / "WorkBuddy"
    cfg_dir = tmp_path / ".workbuddy"
    cfg_dir.mkdir()
    for ver in ("5.12.0", "5.13.2", "5.9.9"):
        vdir = install_root / "versions" / ver
        vdir.mkdir(parents=True)
        (vdir / "WorkBuddy-app.exe").write_bytes(b"MZ")

    info = discover_workbuddy_install(install_root=install_root, config_dir=cfg_dir)
    assert info is not None
    assert info.version == "5.13.2"

    (cfg_dir / "last-launch.json").write_text(json.dumps({"version": "5.12.0"}), encoding="utf-8")
    info2 = discover_workbuddy_install(install_root=install_root, config_dir=cfg_dir)
    assert info2 is not None
    assert info2.version == "5.12.0"


def test_loopback_cdp_session_evaluate_and_exception() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def worker() -> None:
        conn, _ = srv.accept()
        with conn:
            req = b""
            while b"\r\n\r\n" not in req:
                req += conn.recv(4096)
            headers = {}
            for line in req.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            accept = base64.b64encode(
                hashlib.sha1((headers["sec-websocket-key"] + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            conn.sendall(
                (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                ).encode("ascii")
            )
            while True:
                try:
                    opcode, payload = _ws_server_recv_frame(conn)
                except EOFError:
                    break
                if opcode == 0x8:
                    break
                msg = json.loads(payload.decode("utf-8"))
                expr = msg.get("params", {}).get("expression", "")
                if "THROW" in expr:
                    resp = {
                        "id": msg["id"],
                        "result": {
                            "exceptionDetails": {"text": "Boom", "exception": {"description": "Error: Boom"}}
                        },
                    }
                else:
                    # Send an unrelated event first to verify id filtering
                    _ws_server_send_text(conn, json.dumps({"method": "Runtime.consoleAPICalled", "params": {}}))
                    resp = {"id": msg["id"], "result": {"result": {"type": "object", "value": {"sum": 42}}}}
                _ws_server_send_text(conn, json.dumps(resp))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        with LoopbackCdpSession(f"ws://127.0.0.1:{port}/devtools/page/abc", expected_port=port) as sess:
            assert sess.evaluate("1 + 1") == {"sum": 42}
            with pytest.raises(CdpConnectionError) as exc:
                sess.evaluate("THROW")
            assert exc.value.reason_code == "cdp_js_exception"
    finally:
        srv.close()
        t.join(timeout=3)
