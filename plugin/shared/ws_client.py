#!/usr/bin/env python3
"""Minimal pure-stdlib RFC 6455 WebSocket client (`ws://` and `wss://`)."""

from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
import urllib.parse

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(Exception):
    pass


class StdlibWebSocket:
    """Lightweight single-threaded RFC 6455 client suitable for daemon event loops."""

    def __init__(self, url: str, headers: dict[str, str] | None = None, timeout: float = 10.0):
        self.url = url
        self.headers = headers or {}
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()
        self.connected = False

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        if parsed.scheme not in ("ws", "wss"):
            raise WebSocketError(f"Unsupported scheme: {parsed.scheme}")
        host = parsed.hostname
        if not host:
            raise WebSocketError("Missing WebSocket host")
        use_tls = parsed.scheme == "wss"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += f"?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=self.timeout)
        if use_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        sock.settimeout(self.timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _GUID).encode("ascii")).digest()
        ).decode("ascii")

        host_hdr = host if (use_tls and port == 443) or (not use_tls and port == 80) else f"{host}:{port}"
        req_lines = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_hdr}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            "User-Agent: FamilyQuotaGuard/5.0.0",
        ]
        for k, v in self.headers.items():
            req_lines.append(f"{k}: {v}")
        req_bytes = ("\r\n".join(req_lines) + "\r\n\r\n").encode("latin-1")
        sock.sendall(req_bytes)

        resp = bytearray()
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise WebSocketError("Connection closed during WebSocket handshake")
            resp.extend(chunk)
            if len(resp) > 65536:
                sock.close()
                raise WebSocketError("Handshake response too large")

        head_end = resp.index(b"\r\n\r\n")
        head_text = resp[:head_end].decode("latin-1", errors="replace")
        self._buf = bytearray(resp[head_end + 4 :])
        lines = head_text.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            sock.close()
            raise WebSocketError(f"Handshake rejected: {lines[0] if lines else 'empty'}")

        hdr_map: dict[str, str] = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr_map[k.strip().lower()] = v.strip()
        if hdr_map.get("sec-websocket-accept") != expected_accept:
            sock.close()
            raise WebSocketError("Invalid Sec-WebSocket-Accept header")

        self._sock = sock
        self.connected = True

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        if not self._sock or not self.connected:
            raise WebSocketError("WebSocket is not connected")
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
        try:
            self._sock.sendall(bytes(header) + masked)
        except OSError as exc:
            self.close()
            raise WebSocketError(str(exc)) from exc

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_ping(self) -> None:
        self._send_frame(0x9, b"")

    def _recv_exact(self, n: int, timeout: float) -> bytes:
        assert self._sock is not None
        self._sock.settimeout(timeout)
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                self.close()
                raise WebSocketError("Socket closed by peer")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self, timeout: float = 1.0) -> str | None:
        """Read next text frame, returning None on socket timeout."""
        if not self._sock or not self.connected:
            raise WebSocketError("WebSocket is not connected")
        frag_buf = bytearray()
        in_frag = False
        try:
            while True:
                if len(self._buf) < 2:
                    self._sock.settimeout(timeout)
                    chunk = self._sock.recv(4096)
                    if not chunk:
                        self.close()
                        raise WebSocketError("Socket closed by peer")
                    self._buf.extend(chunk)
                    if len(self._buf) < 2:
                        continue
                b0, b1 = self._buf[0], self._buf[1]
                del self._buf[:2]
                fin = bool(b0 & 0x80)
                opcode = b0 & 0x0F
                masked = bool(b1 & 0x80)
                length = b1 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(2, max(timeout, 2.0)))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(8, max(timeout, 2.0)))[0]
                if length > 4 * 1024 * 1024:
                    self.close()
                    raise WebSocketError("Frame too large")
                mask_key = self._recv_exact(4, max(timeout, 2.0)) if masked else b""
                payload = self._recv_exact(length, max(timeout, 2.0)) if length > 0 else b""
                if masked:
                    payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                if opcode == 0x8:  # Close
                    self.close()
                    raise WebSocketError("Closed by server")
                if opcode == 0x9:  # Ping
                    self._send_frame(0xA, payload[:125])
                    continue
                if opcode == 0xA:  # Pong
                    continue
                if opcode == 0x1:  # Text
                    frag_buf = bytearray(payload)
                    if fin:
                        return frag_buf.decode("utf-8", errors="replace")
                    in_frag = True
                elif opcode == 0x0 and in_frag:  # Continuation
                    frag_buf.extend(payload)
                    if fin:
                        return frag_buf.decode("utf-8", errors="replace")
        except (socket.timeout, TimeoutError):
            return None
        except OSError as exc:
            self.close()
            raise WebSocketError(str(exc)) from exc

    def close(self) -> None:
        self.connected = False
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
