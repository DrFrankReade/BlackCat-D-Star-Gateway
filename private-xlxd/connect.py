"""Run inside the gateway container to verify and install the private endpoint."""

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import tomlkit
from terminal.config import load_config
from terminal.protocols import parse_target
from terminal.room import Room


async def main():
    if "--enable-tx" in sys.argv[1:]:
        sys.exit("Manage client transmission for all reflectors in gateway Settings.")
    state = Path("/state")
    raw = (state / "gateway.toml").read_text()
    doc, settings, *_ = load_config(raw)
    target = parse_target("XLXPRV A")
    address = "172.29.73.2"
    hosts = doc.setdefault("private_hosts", {})
    if hosts.get(target.name, address) != address:
        raise ValueError("Resolve the conflicting XLXPRV address in Settings first")
    with urlopen("http://127.0.0.1:8073/status", timeout=3) as status:
        if "XLXPRV" in json.dumps(json.load(status)["rooms"]):
            sys.exit("Private room already in use. Run the probe when it is idle.")
    gateway = SimpleNamespace(settings=settings, rooms={})
    room = Room(gateway, target, (address, target.port))
    gateway.rooms[room.name] = room
    room.worker = asyncio.create_task(room.run())
    try:
        async with asyncio.timeout(settings["handshake"]):
            while room.state != "linked":
                await asyncio.sleep(0.1)
        print("Gateway received the XLXPRV A link acknowledgement.", flush=True)
    finally:
        room.close()
    hosts[target.name] = address
    doc["private_hosts"] = hosts
    value = tomlkit.dumps(doc)
    if value != raw:
        reader, writer = await asyncio.open_unix_connection(state / "control.sock")
        request = dict(op="settings", revision=hashlib.sha256(raw.encode()).hexdigest(), value=value)
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 5))
        writer.close()
        await writer.wait_closed()
        if "error" in reply:
            sys.exit(reply["error"])
    print("Private host configured.")


asyncio.run(main())
