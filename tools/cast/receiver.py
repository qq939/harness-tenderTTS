#!/usr/bin/env python3
"""Minimal Google Cast (CASTV2) receiver prototype: TLS + TCP 8009.

Scope of this spike: the wire protocol and the four message flows a sender
needs before it will hand over media (CONNECT / heartbeat, LAUNCH, LOAD,
playback control). Still missing on purpose: mDNS advertisement, real device
identity, and a real media playback/rendering path.

Usage:
    python3 receiver.py [--port 8009] [--cert cert.pem]
    python3 receiver.py --make-cert cert.pem   # generate a self-signed pair
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import os
import signal
import ssl
import sys
import time
from pathlib import Path

from castmsg import (
    NS_CONNECTION,
    NS_HEARTBEAT,
    NS_MEDIA,
    NS_RECEIVER,
    CastMessage,
    PayloadType,
    build,
    read_message,
    write_message,
)
import deviceauth

DEFAULT_APP_ID = "CC1AD845"  # Default Media Receiver
DEFAULT_APP_NAME = "Default Media Receiver"
PLATFORM_ID = "receiver-0"

_log_path = None


def log(message: str) -> None:
    """Print a timestamped line and mirror it to --log-file when configured."""
    stamp = time.strftime("%H:%M:%S", time.localtime()) + f".{int(time.time() * 1000) % 1000:03d}"
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    if _log_path:
        try:
            with open(_log_path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:  # logging must never kill the receiver
            print(f"[warn] cannot append to {_log_path}: {exc}", file=sys.stderr)


def make_cert(path: Path) -> None:
    """Write a self-signed RSA cert and its key into one PEM file."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "Cast Spike Receiver"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "hermitclaw cast spike"),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("cast-spike.local"),
                    x509.IPAddress(__import__("ipaddress").ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    path.write_bytes(pem)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    log(f"generated self-signed cert: {path}")


class Receiver:
    """Single-session CASTV2 receiver state (one sender at a time)."""

    def __init__(self, cert_path: str = "", auth_digest: str = "sha1") -> None:
        self.cert_path = cert_path
        self.auth_digest = auth_digest
        self.volume = {"controlType": "attenuation", "level": 1.0, "muted": False, "stepInterval": 0.05}
        self.app_id = None
        self.app_name = None
        self.session_id = None
        self.transport_id = None
        self.launch_count = 0
        self.media_session_id = 0
        self.content_id = None
        self.content_type = None
        self.player_state = "IDLE"
        self.current_time = 0.0
        self.duration = 0.0
        self.connected_senders: set[str] = set()

    # ----- state views -------------------------------------------------
    def applications(self) -> list[dict]:
        if not self.app_id:
            return []
        return [
            {
                "appId": self.app_id,
                "appType": "WEB",
                "displayName": self.app_name,
                "iconUrl": "",
                "isIdleScreen": False,
                "launchedFromCloud": False,
                "namespaces": [{"name": NS_MEDIA}],
                "sessionId": self.session_id,
                "statusText": "Ready To Cast",
                "transportId": self.transport_id,
                "universalAppId": self.app_id,
            }
        ]

    def receiver_status(self, request_id) -> dict:
        return {
            "type": "RECEIVER_STATUS",
            "requestId": request_id,
            "status": {"applications": self.applications(), "volume": self.volume},
        }

    def media_status(self, request_id) -> dict:
        if not self.content_id:
            return {"type": "MEDIA_STATUS", "requestId": request_id, "status": []}
        return {
            "type": "MEDIA_STATUS",
            "requestId": request_id,
            "status": [
                {
                    "mediaSessionId": self.media_session_id,
                    "playbackRate": 1,
                    "playerState": self.player_state,
                    "currentTime": self.current_time,
                    "supportedMediaCommands": 15,
                    "media": {
                        "contentId": self.content_id,
                        "contentType": self.content_type,
                        "streamType": "BUFFERED",
                        "duration": self.duration,
                    },
                    "volume": {"level": self.volume["level"], "muted": self.volume["muted"]},
                }
            ],
        }

    def launch(self, app_id: str) -> None:
        self.launch_count += 1
        self.app_id = app_id or DEFAULT_APP_ID
        self.app_name = DEFAULT_APP_NAME if self.app_id == DEFAULT_APP_ID else self.app_id
        self.session_id = f"cast-spike-session-{self.launch_count}"
        self.transport_id = f"web-{self.launch_count}"
        self.content_id = None
        self.content_type = None
        self.player_state = "IDLE"
        self.current_time = 0.0
        self.duration = 0.0


class Session:
    """Handles one accepted TLS connection."""

    def __init__(self, receiver: Receiver, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, peer: str) -> None:
        self.receiver = receiver
        self.reader = reader
        self.writer = writer
        self.peer = peer

    def send(self, msg: CastMessage) -> None:
        write_message(self.writer, msg)
        log(f"TX {msg.describe()}")

    def reply(self, request: CastMessage, payload: dict) -> None:
        self.send(build(request.destination_id, request.source_id, request.namespace, payload))

    async def run(self) -> None:
        log(f"CONNECTED peer={self.peer}")
        try:
            while True:
                msg = await read_message(self.reader)
                if msg is None:
                    break
                log(f"RX {msg.describe()}")
                try:
                    self.dispatch(msg)
                except Exception as exc:  # a bad message must not kill the session
                    log(f"ERROR handling {msg.namespace}: {exc!r}")
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        except ssl.SSLError as exc:
            log(f"TLS error peer={self.peer}: {exc!r}")
        except Exception as exc:
            log(f"SESSION error peer={self.peer}: {exc!r}")
        finally:
            log(f"DISCONNECTED peer={self.peer}")
            try:
                self.writer.close()
            except Exception:  # already-closed transports are fine
                pass

    # ----- dispatch ----------------------------------------------------
    def dispatch(self, msg: CastMessage) -> None:
        payload = msg.as_json() or {}
        kind = payload.get("type", "")
        if msg.namespace == NS_CONNECTION:
            self.on_connection(msg, kind)
        elif msg.namespace == NS_HEARTBEAT:
            self.on_heartbeat(msg, kind)
        elif msg.namespace == NS_RECEIVER:
            self.on_receiver(msg, kind, payload)
        elif msg.namespace == NS_MEDIA:
            self.on_media(msg, kind, payload)
        elif msg.namespace == deviceauth.NS_DEVICEAUTH:
            self.on_deviceauth(msg)
        else:
            log(f"IGNORED unknown namespace {msg.namespace!r} ({kind or 'no type'})")

    def on_connection(self, msg: CastMessage, kind: str) -> None:
        if kind == "CONNECT":
            self.receiver.connected_senders.add(msg.source_id)
            log(f"APP_CONNECT sender={msg.source_id} -> {msg.destination_id}")
        elif kind == "CLOSE":
            self.receiver.connected_senders.discard(msg.source_id)
            log(f"APP_CLOSE sender={msg.source_id}")
        else:
            log(f"CONNECTION unhandled type={kind or 'none'}")

    def on_deviceauth(self, msg: CastMessage) -> None:
        """Answer the sender's device-auth challenge with a signed response."""
        if msg.payload_type != PayloadType.BINARY:
            log("DEVICEAUTH expected a binary payload")
            return
        try:
            auth = deviceauth.parse(msg.payload_binary)
        except ValueError as exc:
            log(f"DEVICEAUTH parse error: {exc!r}")
            return
        if not auth.has_challenge:
            log(f"DEVICEAUTH without challenge (has_error={auth.has_error})")
            return
        signature, cert_der = deviceauth.sign_challenge(
            self.receiver.cert_path, auth.challenge, self.receiver.auth_digest
        )
        self.send(
            build(
                msg.destination_id,
                msg.source_id,
                deviceauth.NS_DEVICEAUTH,
                deviceauth.build_response(signature, cert_der),
                payload_type=PayloadType.BINARY,
            )
        )
        log(
            f"DEVICEAUTH signed challenge ({len(auth.challenge)}B) "
            f"signature={len(signature)}B cert={len(cert_der)}B"
        )

    def on_heartbeat(self, msg: CastMessage, kind: str) -> None:
        if kind == "PING":
            self.reply(msg, {"type": "PONG"})
            log("HEARTBEAT PING -> PONG")
        else:
            log(f"HEARTBEAT type={kind or 'none'}")

    def on_receiver(self, msg: CastMessage, kind: str, payload: dict) -> None:
        request_id = payload.get("requestId")
        rcv = self.receiver
        if kind == "GET_STATUS":
            self.reply(msg, rcv.receiver_status(request_id))
        elif kind == "LAUNCH":
            app_id = payload.get("appId") or DEFAULT_APP_ID
            rcv.launch(app_id)
            log(f"LAUNCH appId={app_id} sessionId={rcv.session_id} transportId={rcv.transport_id}")
            self.reply(msg, rcv.receiver_status(request_id))
        elif kind == "STOP":
            session_id = payload.get("sessionId")
            log(f"RECEIVER STOP sessionId={session_id}")
            rcv.app_id = None
            rcv.transport_id = None
            rcv.session_id = None
            rcv.content_id = None
            rcv.player_state = "IDLE"
            self.reply(msg, rcv.receiver_status(request_id))
        elif kind == "SET_VOLUME":
            volume = payload.get("volume") or {}
            if "level" in volume:
                rcv.volume["level"] = float(volume["level"])
            if "muted" in volume:
                rcv.volume["muted"] = bool(volume["muted"])
            self.reply(msg, rcv.receiver_status(request_id))
        elif kind == "GET_APP_AVAILABILITY":
            app_ids = payload.get("appId") or []
            availability = {app: "APP_AVAILABLE" for app in app_ids}
            self.reply(msg, {"type": "GET_APP_AVAILABILITY", "requestId": request_id, "availability": availability})
        else:
            log(f"RECEIVER unhandled type={kind or 'none'}")

    def on_media(self, msg: CastMessage, kind: str, payload: dict) -> None:
        request_id = payload.get("requestId")
        rcv = self.receiver
        if kind == "LOAD":
            media = payload.get("media") or {}
            rcv.content_id = media.get("contentId")
            rcv.content_type = media.get("contentType")
            rcv.duration = float(media.get("duration") or 0.0)
            rcv.current_time = float(payload.get("currentTime") or 0.0)
            rcv.player_state = "PLAYING" if payload.get("autoplay", True) else "PAUSED"
            rcv.media_session_id += 1
            log(f"MEDIA LOAD contentId={rcv.content_id} contentType={rcv.content_type} "
                f"mediaSessionId={rcv.media_session_id} playerState={rcv.player_state}")
            self.reply(msg, rcv.media_status(request_id))
        elif kind == "PLAY":
            if rcv.content_id:
                rcv.player_state = "PLAYING"
            log(f"MEDIA PLAY state={rcv.player_state}")
            self.reply(msg, rcv.media_status(request_id))
        elif kind == "PAUSE":
            if rcv.content_id:
                rcv.player_state = "PAUSED"
            log(f"MEDIA PAUSE state={rcv.player_state}")
            self.reply(msg, rcv.media_status(request_id))
        elif kind == "STOP":
            log(f"MEDIA STOP contentId={rcv.content_id}")
            rcv.player_state = "IDLE"
            rcv.content_id = None
            self.reply(msg, {"type": "MEDIA_STATUS", "requestId": request_id, "status": []})
        elif kind == "GET_STATUS":
            self.reply(msg, rcv.media_status(request_id))
        elif kind == "SEEK":
            rcv.current_time = float(payload.get("currentTime") or rcv.current_time)
            self.reply(msg, rcv.media_status(request_id))
        else:
            log(f"MEDIA unhandled type={kind or 'none'}")
            self.reply(msg, rcv.media_status(request_id))


async def main_async(args: argparse.Namespace) -> int:
    global _log_path
    _log_path = args.log_file
    cert_path = Path(args.cert)
    if not cert_path.exists():
        try:
            make_cert(cert_path)
        except OSError as exc:
            if not args.cert_optional:
                raise
            fallback = Path("/tmp/cast-cert.pem")
            log(f"[warn] cannot write {cert_path} ({exc}); using {fallback}")
            cert_path = fallback
            if not cert_path.exists():
                make_cert(cert_path)

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile=str(cert_path))

    receiver = Receiver(cert_path=str(cert_path), auth_digest=args.auth_digest)
    server = await asyncio.start_server(
        lambda r, w: Session(receiver, r, w, f"{w.get_extra_info('peername')}").run(),
        args.host,
        args.port,
        ssl=context,
    )
    log(f"LISTENING on {args.host}:{args.port} (TLS, cert={cert_path})")

    zc = None
    if args.mdns:
        try:
            import mdns_advertise  # host-only dependency (zeroconf)
        except ImportError as exc:
            log(f"FATAL: --mdns needs the 'zeroconf' package ({exc})")
            return 2

        zc = await mdns_advertise.advertise_async(
            args.mdns_name, args.mdns_address, args.mdns_port,
            getattr(args, "device_id", None) or mdns_advertise.DEVICE_ID,
        )
        log(f"MDNS name={args.mdns_name} address={args.mdns_address}:{args.mdns_port}")

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass

    async with server:
        serve_task = asyncio.create_task(server.serve_forever())
        await stop.wait()
        log("SHUTTING DOWN")
        serve_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass
    if zc is not None:
        await zc.async_unregister_all_services()
        await zc.async_close()
        log("MDNS stopped")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Minimal Google Cast receiver spike")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8009)
    parser.add_argument("--cert", default=str(Path(__file__).with_name("cert.pem")))
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--make-cert", metavar="PATH", default=None)
    parser.add_argument("--mdns", action="store_true", help="advertise over mDNS (needs zeroconf, host only)")
    parser.add_argument("--mdns-name", default="OCS-TV")
    parser.add_argument("--mdns-address", default=None, help="LAN IPv4 to advertise")
    parser.add_argument("--mdns-port", type=int, default=8009, help="port the phone should connect to")
    parser.add_argument("--device-id", default=None, help="32-hex Cast device id (default: stable derived id)")
    parser.add_argument("--auth-digest", default="sha1", choices=["sha1", "sha256"],
                        help="digest for the device-auth signature")
    parser.add_argument(
        "--cert-optional",
        action="store_true",
        help="fall back to /tmp/cast-cert.pem when the cert path is read-only",
    )
    args = parser.parse_args(argv)
    if args.mdns and not args.mdns_address:
        parser.error("--mdns requires --mdns-address <LAN IPv4>")
    if args.make_cert:
        make_cert(Path(args.make_cert))
        return 0
    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
