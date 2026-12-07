#!/usr/bin/env python3
"""Device-auth messages for `urn:x-cast:com.google.cast.tp.deviceauth`.

Real Cast senders authenticate the receiver right after the TLS handshake:

    message DeviceAuthMessage {
      optional AuthChallenge challenge = 1;   // empty message
      optional AuthResponse response = 2;
      optional AuthError error = 3;
    }
    message AuthResponse {
      required bytes signature = 1;    // RSA PKCS#1 v1.5 over the challenge
      required bytes certificate = 2;  // DER-encoded device certificate
    }

The challenge is normally empty, so the signature is over zero bytes. Encoded
by hand, same as CastMessage: no protobuf compiler.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from castmsg import decode_varint, encode_bytes_field, encode_varint

NS_DEVICEAUTH = "urn:x-cast:com.google.cast.tp.deviceauth"


@dataclass
class DeviceAuthMessage:
    """Decoded subset of DeviceAuthMessage that a receiver must react to."""

    has_challenge: bool = False
    challenge: bytes = b""
    has_response: bool = False
    has_error: bool = False


def parse(data: bytes) -> DeviceAuthMessage:
    """Parse the fields a receiver cares about, skipping anything unknown."""
    msg = DeviceAuthMessage()
    pos = 0
    while pos < len(data):
        key, pos = decode_varint(data, pos)
        field_number, wire_type = key >> 3, key & 0x7
        if wire_type != 2:
            if wire_type == 0:
                _, pos = decode_varint(data, pos)
            elif wire_type == 1:
                pos += 8
            elif wire_type == 5:
                pos += 4
            else:
                raise ValueError(f"unsupported wire type {wire_type} in DeviceAuthMessage")
            continue
        length, pos = decode_varint(data, pos)
        value = data[pos:pos + length]
        pos += length
        if field_number == 1:
            msg.has_challenge = True
            msg.challenge = value
        elif field_number == 2:
            msg.has_response = True
        elif field_number == 3:
            msg.has_error = True
    return msg


def build_response(signature: bytes, certificate_der: bytes) -> bytes:
    """Encode DeviceAuthMessage{response: AuthResponse{signature, certificate}}."""
    auth_response = encode_bytes_field(1, signature) + encode_bytes_field(2, certificate_der)
    return encode_bytes_field(2, auth_response)


def load_cert_and_key(cert_path: str | Path):
    """Load the self-signed cert (DER) and its private key from one PEM file."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    raw = Path(cert_path).read_bytes()
    cert = x509.load_pem_x509_certificate(raw)
    key = serialization.load_pem_private_key(raw, password=None)
    return cert, key


def sign_challenge(cert_path: str | Path, challenge: bytes, digest: str = "sha1") -> tuple[bytes, bytes]:
    """Sign the challenge with the device key; return (signature, cert DER).

    Cryptographic details follow the Cast sender expectation: RSA PKCS#1 v1.5
    over the challenge bytes; SHA-1 is what the reference receivers use.
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    cert, key = load_cert_and_key(cert_path)
    algorithm = hashes.SHA1() if digest.lower() == "sha1" else hashes.SHA256()
    signature = key.sign(challenge, padding.PKCS1v15(), algorithm)
    return signature, cert.public_bytes(serialization.Encoding.DER)


def build_error(code: int = 0) -> bytes:
    """Encode DeviceAuthMessage{error: AuthError{error_type=code}}."""
    return encode_bytes_field(3, encode_varint((1 << 3) | 0) + encode_varint(code))
