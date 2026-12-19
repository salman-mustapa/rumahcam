#!/usr/bin/env python3
"""
RumahCam — Optional Host LAN UDP Camera Discovery Helper.
Broadcasts V380 NVDEVSEARCH^100 on UDP 10008/10009 to retrieve exact
IP, MAC address, and Device ID, saving results to ./config/discovered_udp.json.
"""

import json
import socket
import sys
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent / "config"


def discover_v380_udp(timeout_sec: float = 3.0) -> list[dict]:
    found: dict[str, dict] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", 10009))
    sock.settimeout(timeout_sec)
    try:
        sock.sendto(b"NVDEVSEARCH^100", ("255.255.255.255", 10008))
        while True:
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                break
            text = data.decode("utf-8", errors="replace").strip()
            if not text.startswith("NVDEVRESULT"):
                continue
            parts = text.split("^")
            # Format: NVDEVRESULT^200^MAC^IP^NETMASK^GW^...^PORT^...^DEVICE_ID^...
            mac = parts[2] if len(parts) > 2 else ""
            ip = parts[3] if len(parts) > 3 else addr[0]
            dev_id = parts[12] if len(parts) > 12 else ""
            found[ip] = {"ip": ip, "mac": mac, "device_id": dev_id, "type": "v380", "port": 8800}
    finally:
        sock.close()
    return list(found.values())


if __name__ == "__main__":
    cams = discover_v380_udp()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    out = CONFIG_DIR / "discovered_udp.json"
    out.write_text(json.dumps(cams, indent=2) + "\n", encoding="utf-8")
    print(f"Found {len(cams)} V380 camera(s) on LAN:")
    for c in cams:
        print(f"  - IP={c['ip']}  ID={c['device_id']}  MAC={c['mac']}")
    sys.exit(0)
