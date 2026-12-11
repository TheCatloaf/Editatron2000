"""Minimal RFC 6455 (WebSocket) server support, no dependencies.

Handshake: perform_handshake validates an HTTP Upgrade request and writes the
101 response and returns the decoded Sec-WebSocket-Key peer.

Frames: read_message decodes one complete message (control frames included);
send_text/send_json/send_close frame outbound messages. Text frames only carry
UTF-8 JSON; binary frames are decoded but ignored by the collab server.
"""

import base64
import hashlib
import json
import struct

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 8 * 1024 * 1024

# Opcodes
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA


class WebSocketError(Exception):
    """Raised when the handshake fails or a peer violates the protocol."""


def perform_handshake(handler):
    """Validate `handler`'s Upgrade request, send 101, return the client key.

    `handler` must be a BaseHTTPRequestHandler. Raises WebSocketError on any
    missing header (the caller turns that into a 400).
    """
    key = handler.headers.get("Sec-WebSocket-Key")
    upgrade = (handler.headers.get("Upgrade") or "").lower()
    connection = (handler.headers.get("Connection") or "").lower()
    version = handler.headers.get("Sec-WebSocket-Version")
    if not key or upgrade != "websocket" or "upgrade" not in connection or version != "13":
        raise WebSocketError("not a valid WebSocket handshake")

    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
    handler.send_response(101, "Switching Protocols")
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    handler.wfile.flush()
    return key


def read_message(rfile):
    """Read one complete message. Returns (opcode, payload: bytes).

    Control frames may interleave fragments; their payload is returned alone.
    Text/binary frames are reassembled from continuation frames. Raises
    WebSocketError on protocol violations, ConnectionError on abrupt close.
    """
    opcode, message = None, b""
    while True:
        head = rfile.read(2)
        if len(head) != 2:
            raise ConnectionError("socket closed mid-frame")
        fin, opcode1, masked, length = _decode_head(head)
        if opcode is None:
            if opcode1 == OP_CONT:
                raise WebSocketError("continuation frame with no started message")
            opcode = opcode1
        elif opcode1 != OP_CONT:
            raise WebSocketError("new data frame inside a fragmented message")

        if length == 126:
            ext = rfile.read(2)
            if len(ext) != 2:
                raise ConnectionError("socket closed mid-frame")
            (length,) = struct.unpack("!H", ext)
            if length < 126:
                raise WebSocketError("non-minimal 16-bit length")
        elif length == 127:
            ext = rfile.read(8)
            if len(ext) != 8:
                raise ConnectionError("socket closed mid-frame")
            (length,) = struct.unpack("!Q", ext)
            if length < 1 << 16:
                raise WebSocketError("non-minimal 64-bit length")
        if length > MAX_MESSAGE:
            raise WebSocketError("frame too large")

        mask = rfile.read(4) if masked else b""
        if masked and len(mask) != 4:
            raise ConnectionError("socket closed mid-frame")
        payload = bytearray(rfile.read(length)) if length else bytearray()
        if len(payload) != length:
            raise ConnectionError("socket closed mid-frame")
        if masked:
            for i, byte in enumerate(payload):
                payload[i] ^= mask[i & 3]
        payload = bytes(payload)

        if opcode in (OP_PING, OP_PONG, OP_CLOSE):
            if not fin or length > 125:
                raise WebSocketError("bad control frame")
            return opcode, payload
        message += payload
        if fin:
            return opcode, message


def _decode_head(head):
    two = struct.unpack("!B", head[:1])[0]
    fin, opcode = bool(two & 0x80), two & 0x0F
    if two & 0x70:
        raise WebSocketError("reserved bits set")
    second = head[1]
    masked, length = bool(second & 0x80), second & 0x7F
    return fin, opcode, masked, length


def _frame(opcode, payload, fin=True):
    """Encode one unmasked server-to-client frame."""
    head = bytearray([opcode | (0x80 if fin else 0)])
    length = len(payload)
    if length < 126:
        head.append(length)
    elif length < 1 << 16:
        head += b"\x7e" + struct.pack("!H", length)
    else:
        head += b"\x7f" + struct.pack("!Q", length)
    return bytes(head) + payload


def send_text(wfile, text):
    wfile.write(_frame(OP_TEXT, text.encode()))
    wfile.flush()


def send_json(wfile, message):
    send_text(wfile, json.dumps(message, separators=(",", ":")))


def send_close(wfile, code=1000, reason=b""):
    wfile.write(_frame(OP_CLOSE, struct.pack("!H", code) + reason))
    wfile.flush()


def send_pong(wfile, payload=b""):
    wfile.write(_frame(OP_PONG, payload))
    wfile.flush()
