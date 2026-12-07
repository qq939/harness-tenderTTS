#!/usr/bin/env python3
"""Hand-written CASTV2 ``CastMessage`` protobuf codec plus TCP framing.

Wire schema (cast_channel.proto, protocol_version = CASTV2 = 0, but every real
sender sends 1 and receivers ignore the value):

    message CastMessage {
      required ProtocolVersion protocol_version = 1;  // enum, varint
      required string source_id = 2;
      required string destination_id = 3;
      required string namespace = 4;
      required PayloadType payload_type = 5;         // enum STRING=0, BINARY=1
      optional string payload_utf8 = 6;
      optional bytes payload_binary = 7;
    }

Framing on the 8009 TCP channel: 4-byte big-endian length, then the encoded
message. No protobuf compiler or runtime library is used.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from typing import Any, Optional

# Cast namespaces used by this prototype.
NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"

PROTOCOL_VERSION_CASTV2 = 0
MAX_FRAME_BYTES = 1 << 20  # 1 MiB is far above anything a real sender sends


class PayloadType:
    """Enum values of CastMessage.payload_type."""

    STRING = 0
    BINARY = 1


@dataclass
class CastMessage:
    """One CASTV2 message as carried inside a length-prefixed frame."""

    protocol_version: int = PROTOCOL_VERSION_CASTV2
    source_id: str = ""
    destination_id: str = ""
    namespace: str = ""
    payload_type: int = PayloadType.STRING
    payload_utf8: str = ""
    payload_binary: bytes = b""
    # Unknown fields kept for forward compatibility; never re-emitted by encode().
    _unknown: list = field(default_factory=list, repr=False, compare=False)

    def as_json(self) -> Optional[dict]:
        """Return payload_utf8 parsed as JSON, or None when it is not JSON."""
        if self.payload_type != PayloadType.STRING or not self.payload_utf8:
            return None
        try:
            value = json.loads(self.payload_utf8)
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def describe(self) -> str:
        """Short human-readable summary for logging."""
        if self.payload_type == PayloadType.BINARY:
            body = "<binary " + self.payload_binary[:48].hex() + ">"
        else:
            body = self.payload_utf8[:300]
        return (
            f"{self.source_id} -> {self.destination_id} "
            f"[{self.namespace}] {body}"
        )


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        chunk = value & 0x7F
        value >>= 7
        if value:
            out.append(chunk | 0x80)
        else:
            out.append(chunk)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _tag(field_number: int, wire_type: int) -> bytes:
    return _encode_varint((field_number << 3) | wire_type)


def encode_varint(value: int) -> bytes:
    """Public varint encoder for the hand-written sub-messages."""
    return _encode_varint(value)


def decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    """Public varint decoder returning (value, next_position)."""
    return _decode_varint(buf, pos)


def encode_bytes_field(field_number: int, data: bytes) -> bytes:
    """Encode a length-delimited (wire type 2) field."""
    return _tag(field_number, 2) + _encode_varint(len(data)) + data


def _encode_string(field_number: int, value: str) -> bytes:
    raw = value.encode("utf-8")
    return _tag(field_number, 2) + _encode_varint(len(raw)) + raw


def encode(msg: CastMessage) -> bytes:
    """Serialize a CastMessage to protobuf wire format (proto3 default elision)."""
    out = bytearray()
    if msg.protocol_version:
        out += _tag(1, 0) + _encode_varint(msg.protocol_version)
    if msg.source_id:
        out += _encode_string(2, msg.source_id)
    if msg.destination_id:
        out += _encode_string(3, msg.destination_id)
    if msg.namespace:
        out += _encode_string(4, msg.namespace)
    if msg.payload_type:
        out += _tag(5, 0) + _encode_varint(msg.payload_type)
    if msg.payload_type == PayloadType.STRING and msg.payload_utf8:
        out += _encode_string(6, msg.payload_utf8)
    if msg.payload_type == PayloadType.BINARY and msg.payload_binary:
        out += _tag(7, 2) + _encode_varint(len(msg.payload_binary)) + msg.payload_binary
    return bytes(out)


def _skip_field(buf: bytes, pos: int, wire_type: int) -> int:
    if wire_type == 0:
        return _decode_varint(buf, pos)[1]
    if wire_type == 1:
        return pos + 8
    if wire_type == 2:
        length, pos = _decode_varint(buf, pos)
        return pos + length
    if wire_type == 5:
        return pos + 4
    raise ValueError(f"unsupported wire type {wire_type}")


def decode(buf: bytes) -> CastMessage:
    """Parse protobuf wire bytes into a CastMessage, skipping unknown fields."""
    msg = CastMessage(protocol_version=0)
    pos = 0
    while pos < len(buf):
        key, pos = _decode_varint(buf, pos)
        field_number, wire_type = key >> 3, key & 0x7
        if field_number == 1 and wire_type == 0:
            msg.protocol_version, pos = _decode_varint(buf, pos)
        elif field_number in (2, 3, 4, 6) and wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            raw = buf[pos:pos + length]
            if len(raw) != length:
                raise ValueError("truncated string field")
            pos += length
            text = raw.decode("utf-8", "replace")
            if field_number == 2:
                msg.source_id = text
            elif field_number == 3:
                msg.destination_id = text
            elif field_number == 4:
                msg.namespace = text
            else:
                msg.payload_utf8 = text
        elif field_number == 5 and wire_type == 0:
            msg.payload_type, pos = _decode_varint(buf, pos)
        elif field_number == 7 and wire_type == 2:
            length, pos = _decode_varint(buf, pos)
            msg.payload_binary = buf[pos:pos + length]
            pos += length
        else:
            msg._unknown.append((field_number, wire_type))
            pos = _skip_field(buf, pos, wire_type)
    return msg


def frame(payload: bytes) -> bytes:
    """Prefix an encoded CastMessage with its 4-byte big-endian length."""
    return struct.pack(">I", len(payload)) + payload


def build(
    source_id: str,
    destination_id: str,
    namespace: str,
    payload: Any = None,
    payload_type: int = PayloadType.STRING,
) -> CastMessage:
    """Build a CastMessage, JSON-encoding a dict payload when given one."""
    if payload_type == PayloadType.BINARY:
        if payload is None:
            data = b""
        elif isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        else:
            raise TypeError(f"binary payload must be bytes, got {type(payload).__name__}")
        return CastMessage(
            protocol_version=1,
            source_id=source_id,
            destination_id=destination_id,
            namespace=namespace,
            payload_type=PayloadType.BINARY,
            payload_binary=data,
        )
    if payload is None:
        text = ""
    elif isinstance(payload, str):
        text = payload
    else:
        text = json.dumps(payload, separators=(",", ":"))
    return CastMessage(
        protocol_version=1,
        source_id=source_id,
        destination_id=destination_id,
        namespace=namespace,
        payload_type=PayloadType.STRING,
        payload_utf8=text,
    )


async def read_message(reader) -> Optional[CastMessage]:
    """Read one framed CastMessage; None on clean EOF."""
    header = await reader.readexactly(4)
    (length,) = struct.unpack(">I", header)
    if length == 0 or length > MAX_FRAME_BYTES:
        raise ValueError(f"bad frame length {length}")
    body = await reader.readexactly(length)
    return decode(body)


def write_message(writer, msg: CastMessage) -> None:
    """Write a framed CastMessage to an asyncio stream writer (no drain)."""
    writer.write(frame(encode(msg)))
