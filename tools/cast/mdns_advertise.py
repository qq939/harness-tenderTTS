#!/usr/bin/env python3
"""Advertise this prototype as a Google Cast device via mDNS/DNS-SD.

The phone only lists devices it can discover on `_googlecast._tcp.local.`, so
this must run on the same L2 network as the phone (the Windows host, not a
Docker bridge).

    python python3 mdns_advertise.py --name OCS-TV --address 192.168.0.209 --port 8009

TXT keys follow a real Chromecast: id/cd (32 hex device id), md=Chromecast,
ve=05, ca=5, st=0, rs= (empty), fn=<friendly name>, ic=/setup/icon.png, rm=.
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
import uuid

from zeroconf import ServiceInfo, Zeroconf

SERVICE_TYPE = "_googlecast._tcp.local."
# Stable per-install id: 32 lowercase hex chars, as real Cast devices report.
DEVICE_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "hermitclaw.ocs.cast.spike").hex
MODEL_NAME = "Chromecast"


def build_service_info(name: str, address: str, port: int, device_id: str = DEVICE_ID) -> ServiceInfo:
    """Build the DNS-SD record set a Cast sender expects to see."""
    properties = {
        "id": device_id,
        "cd": device_id.upper(),
        "rm": "",
        "ve": "05",
        "md": MODEL_NAME,
        "ic": "/setup/icon.png",
        "fn": name,
        "ca": "5",
        "st": "0",
        "rs": "",
    }
    return ServiceInfo(
        SERVICE_TYPE,
        f"{name}.{device_id}.{SERVICE_TYPE}",
        addresses=[socket.inet_aton(address)],
        port=port,
        properties=properties,
        server=f"{device_id}.local.",
    )


async def advertise_async(name: str, address: str, port: int, device_id: str = DEVICE_ID) -> Zeroconf:
    """Register the service from inside a running asyncio loop (receiver.py)."""
    # Pin the sockets to the LAN interface: with a VPN/Tailscale adapter present
    # the default "all interfaces" choice can send multicast out the wrong one.
    zc = Zeroconf(interfaces=[address])
    info = build_service_info(name, address, port, device_id)
    await zc.async_register_service(info, allow_name_change=True)
    print(f"MDNS advertised '{name}' at {address}:{port} id={device_id}", flush=True)
    return zc


def advertise(name: str, address: str, port: int, device_id: str = DEVICE_ID) -> Zeroconf:
    """Register the service from a thread with no asyncio loop (standalone CLI)."""
    zc = Zeroconf(interfaces=[address])
    info = build_service_info(name, address, port, device_id)
    zc.register_service(info, allow_name_change=True)
    print(f"MDNS advertised '{name}' at {address}:{port} id={device_id}", flush=True)
    return zc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Advertise a fake Google Cast device")
    parser.add_argument("--name", default="OCS-TV")
    parser.add_argument("--address", required=True, help="LAN IPv4 of this host")
    parser.add_argument("--port", type=int, default=8009)
    parser.add_argument("--device-id", default=DEVICE_ID)
    args = parser.parse_args(argv)
    zc = advertise(args.name, args.address, args.port, args.device_id)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        zc.unregister_all_services()
        zc.close()
        print("MDNS stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
