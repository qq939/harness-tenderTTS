#!/usr/bin/env python3
"""Fake Cast sender: exercises CONNECT -> LAUNCH -> LOAD against receiver.py.

Runs the same CASTV2/TLS conversation a phone's Cast SDK performs for a
Default Media Receiver session, then asserts a MEDIA_STATUS carrying the
requested contentId.

    python3 fake_sender.py [--host 127.0.0.1] [--port 8009]

Exit code 0 means the receiver answered every step correctly.
"""

from __future__ import annotations

import argparse
import asyncio
import ssl
import sys
from typing import Callable, Optional

from castmsg import (
    NS_CONNECTION,
    NS_HEARTBEAT,
    NS_MEDIA,
    NS_RECEIVER,
    CastMessage,
    build,
    read_message,
    write_message,
)

CONTENT_ID = "http://example.com/a.mp4"
APP_ID = "CC1AD845"  # Default Media Receiver
PLATFORM_ID = "receiver-0"
SENDER_ID = "sender-0"


class Sender:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer

    def send(self, destination: str, namespace: str, payload: dict) -> None:
        msg = build(SENDER_ID, destination, namespace, payload)
        write_message(self.writer, msg)
        self.writer.write(b"")  # no-op; drain happens in flush()
        print(f"[sender] -> {destination} {namespace.rsplit('.', 1)[-1]} {payload.get('type')}", flush=True)

    async def flush(self) -> None:
        await self.writer.drain()

    async def expect(self, predicate: Callable[[CastMessage], bool], what: str, timeout: float = 10.0) -> CastMessage:
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for {what}")
            msg = await asyncio.wait_for(read_message(self.reader), remaining)
            if msg is None:
                raise ConnectionError(f"receiver closed the connection while waiting for {what}")
            print(f"[sender] <- {msg.source_id} [{msg.namespace.rsplit('.', 1)[-1]}] {msg.payload_utf8[:200]}", flush=True)
            if predicate(msg):
                return msg


async def run(host: str, port: int) -> int:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # self-signed prototype cert, like a real sender
    context.minimum_version = ssl.TLSVersion.TLSv1_2

    reader = writer = None
    for attempt in range(40):
        try:
            reader, writer = await asyncio.open_connection(host, port, ssl=context)
            break
        except (ConnectionRefusedError, OSError) as exc:
            if attempt == 39:
                raise
            await asyncio.sleep(0.25)
    print(f"[sender] TLS connected to {host}:{port}", flush=True)

    sender = Sender(reader, writer)
    try:
        # 1. Platform connection + heartbeat (a real sender pings every 5s).
        sender.send(PLATFORM_ID, NS_CONNECTION, {"type": "CONNECT"})
        sender.send(PLATFORM_ID, NS_HEARTBEAT, {"type": "PING"})
        await sender.flush()
        pong = await sender.expect(
            lambda m: m.namespace == NS_HEARTBEAT and (m.as_json() or {}).get("type") == "PONG",
            "PONG",
        )
        assert pong.as_json()["type"] == "PONG"

        # 2. GET_STATUS before LAUNCH, exactly what the Cast SDK does on connect.
        sender.send(PLATFORM_ID, NS_RECEIVER, {"type": "GET_STATUS", "requestId": 0})
        await sender.flush()
        initial = await sender.expect(
            lambda m: m.namespace == NS_RECEIVER
            and (m.as_json() or {}).get("type") == "RECEIVER_STATUS"
            and (m.as_json() or {}).get("requestId") == 0,
            "initial RECEIVER_STATUS",
        )
        if initial.as_json()["status"].get("applications"):
            raise AssertionError(f"fresh receiver already reports an app: {initial.as_json()['status']}")

        # 3. LAUNCH the Default Media Receiver; learn its transportId.
        sender.send(PLATFORM_ID, NS_RECEIVER, {"type": "LAUNCH", "requestId": 1, "appId": APP_ID})
        await sender.flush()
        status_msg = await sender.expect(
            lambda m: m.namespace == NS_RECEIVER and (m.as_json() or {}).get("type") == "RECEIVER_STATUS",
            "RECEIVER_STATUS",
        )
        status = status_msg.as_json()["status"]
        apps = status.get("applications") or []
        if not apps:
            raise AssertionError(f"no application launched: {status}")
        transport_id = apps[0]["transportId"]
        print(f"[sender] launched appId={apps[0]['appId']} sessionId={apps[0]['sessionId']} transportId={transport_id}", flush=True)

        # 4. Virtual connection to the launched app, then LOAD media.
        sender.send(transport_id, NS_CONNECTION, {"type": "CONNECT"})
        sender.send(
            transport_id,
            NS_MEDIA,
            {
                "type": "LOAD",
                "requestId": 2,
                "media": {"contentId": CONTENT_ID, "contentType": "video/mp4", "streamType": "BUFFERED"},
                "autoplay": True,
                "currentTime": 0,
            },
        )
        await sender.flush()
        media_msg = await sender.expect(
            lambda m: m.namespace == NS_MEDIA
            and (m.as_json() or {}).get("type") == "MEDIA_STATUS"
            and (m.as_json() or {}).get("requestId") == 2,
            "MEDIA_STATUS for LOAD",
        )
        media_status = media_msg.as_json()["status"]
        if not media_status:
            raise AssertionError("MEDIA_STATUS.status was empty")
        entry = media_status[0]
        got_id = entry.get("media", {}).get("contentId")
        print(f"[sender] MEDIA_STATUS playerState={entry.get('playerState')} "
              f"mediaSessionId={entry.get('mediaSessionId')} contentId={got_id}", flush=True)
        assert got_id == CONTENT_ID, f"contentId mismatch: {got_id!r} != {CONTENT_ID!r}"

        # 5. Playback control: every media request must answer with MEDIA_STATUS.
        for request_id, kind, expect_state in (
            (3, "PAUSE", "PAUSED"),
            (4, "PLAY", "PLAYING"),
            (5, "GET_STATUS", None),
            (6, "STOP", None),
        ):
            sender.send(
                transport_id,
                NS_MEDIA,
                {"type": kind, "requestId": request_id, "mediaSessionId": entry.get("mediaSessionId")},
            )
            await sender.flush()
            reply = await sender.expect(
                lambda m, rid=request_id: m.namespace == NS_MEDIA
                and (m.as_json() or {}).get("type") == "MEDIA_STATUS"
                and (m.as_json() or {}).get("requestId") == rid,
                f"MEDIA_STATUS for {kind}",
            )
            statuses = reply.as_json()["status"]
            if expect_state is not None:
                assert statuses and statuses[0]["playerState"] == expect_state, (kind, statuses)
        print("[sender] PAUSE/PLAY/GET_STATUS/STOP round-trip OK", flush=True)

        print(f"PASS: MEDIA_STATUS received, contentId={got_id}", flush=True)
        return 0
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:  # teardown races are not the test outcome
            pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fake Google Cast sender")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8009)
    args = parser.parse_args(argv)
    try:
        return asyncio.run(run(args.host, args.port))
    except (AssertionError, TimeoutError, ConnectionError, OSError) as exc:
        print(f"FAIL: {exc!r}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
