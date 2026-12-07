"""Private Unix-socket control API and separate loopback administration process."""

import argparse
import asyncio
import ipaddress
import json
import sys
from pathlib import Path

import tomlkit

from .config import Directory, load_config, public
from .history import History
from .moderation import set_rule
from .notices import render
from .protocols import parse_target


def find_session(g, ip, session_id=None):
    ip = str(ipaddress.IPv4Address(ip))
    matches = [(key, r) for key, r in g.radios.items() if r.control_ip == ip]
    if session_id is not None:
        for key, radio in matches:
            if radio.session_id == session_id:
                return key, radio
        raise ValueError("This radio session has ended. Reload the page.")
    if not matches:
        raise ValueError("Radio is offline")
    if len(matches) > 1:
        raise ValueError("Multiple radio sessions share this address. Specify a session ID.")
    return matches[0]


def tune_radio(g, operation, value):
    if not isinstance(value, list) or len(value) not in (2, 3):
        raise ValueError("Expected a radio address and room")
    if not all(isinstance(field, str) for field in value):
        raise ValueError("Radio control fields must be text")
    ip, room = value[:2]
    _, radio = find_session(g, ip, value[2] if len(value) == 3 else None)
    # Validate before queuing a tune. Busy radios apply it after the request returns.
    target = str(parse_target(room)) if operation == "link" else ""
    radio.admin_tune(operation, target)


def moderate_session(g, op, data):
    ip = str(ipaddress.IPv4Address(data["radio_ip"]))
    if not data["session_id"]:
        raise ValueError("This radio session has ended. Reload the page.")
    key, radio = find_session(g, ip, data["session_id"])
    if op == "announce":
        radio.queue_announcement(data["message"])
        return
    if op == "kick":
        g.remove(key)
        g.event("radio_kicked", radio=ip, callsign=radio.owner, terminal=radio.terminal)
        return
    # Resolve the observed peer again under the gateway's lock. A stale row
    # must never apply a ban to a replacement session at the same address.
    if radio.edge is None or not public(ip):
        raise ValueError("No internet peer address was observed for this radio")
    doc = tomlkit.parse(tomlkit.dumps(g.doc))
    set_rule(doc, ip, "ban", data["hours"], "Admin internet peer ban")
    g.apply(tomlkit.dumps(doc), save=True)


def disconnect_reflector(g, value):
    target = parse_target(value)
    entire_host = value.strip().upper() == target.name
    rooms = [
        room for room in g.rooms.values()
        if room.target.name == target.name and (entire_host or room.name == str(target))
    ]
    if not rooms:
        raise ValueError("Reflector is already disconnected")
    for room in rooms:
        room.terminate("unlinked")


async def handle_request(g, request):
    op = request["op"]
    if op == "snapshot":
        return dict(
            status=g.status(),
            events=list(g.events),
            sequence=g.sequence,
            revision=g.revision,
            directory=g.directory.version,
        )

    # A form's revision must still match when its edit actually gets the lock.
    async with g.lock:
        if request["revision"] != g.revision:
            raise ValueError("Settings changed. Reload to continue.")
        if op == "settings":
            g.apply(request["value"], save=True)
        elif op == "activate":
            active, candidate = request["value"]
            if g.directory.version != active:
                raise ValueError("The active host file changed. Review the changes again.")
            g.directory.activate(candidate)
        elif op in ("link", "unlink"):
            tune_radio(g, op, request["value"])
        elif op in ("kick", "ban-ip", "announce"):
            moderate_session(g, op, request["value"])
        elif op == "disconnect-reflector":
            disconnect_reflector(g, request["value"])
        else:
            raise ValueError("Unknown control operation")
        return g.revision


async def control(g, reader, writer):
    try:
        request = json.loads(await asyncio.wait_for(reader.readline(), 4))
        reply = {"result": await handle_request(g, request)}
    except Exception as exc:
        reply = {"error": str(exc)}
    try:
        writer.write(json.dumps(reply).encode() + b"\n")
        await asyncio.wait_for(writer.drain(), 3)
    finally:
        writer.close()


async def supervise(g, args):
    while True:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "terminal.control",
            "--state",
            str(g.state),
            "--bind",
            args.status_bind,
            "--hosts",
            args.hosts,
            "--database",
            args.database,
        )
        try:
            code = await proc.wait()
            g.event("admin_exit", code=code)
        finally:
            if proc.returncode is None:
                proc.terminate()
                await proc.wait()
        await asyncio.sleep(2)


class AdminState:
    def __init__(self, args):
        self.state = Path(args.state)
        self.history = History(args.database, audit_path=self.state / "admin-audit.jsonl")
        self.directory = Directory(self.state, args.hosts, reader=True)
        self.lock = asyncio.Lock()
        self.revision = ""

    async def rpc(self, op, value=None, *, revision=None):
        reader, writer = await asyncio.open_unix_connection(
            str(self.state / "control.sock"), limit=4_000_000
        )
        try:
            payload = dict(
                op=op, revision=self.revision if revision is None else revision, value=value
            )
            async with asyncio.timeout(10):
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                data = json.loads(await reader.readline())
            if "error" in data:
                raise ValueError(data["error"])
            return data["result"]
        finally:
            writer.close()

    async def refresh(self):
        snapshot = await self.rpc("snapshot")
        self.current = snapshot["status"]
        self.started = self.current["started"]
        self.events = snapshot["events"]
        self.sequence = snapshot["sequence"]
        self.last = self.current["last"]
        self.rooms = self.current["rooms"]
        self.radios = self.current["sessions"]
        self.history.lost = self.current["telemetry_lost"]
        self.history.error = self.current["storage_error"]
        if snapshot["revision"] != self.revision:
            raw = (self.state / "gateway.last-good.toml").read_text(encoding="utf-8")
            self.doc, self.settings, self.enrollment, _, self.templates, self.speech = load_config(
                raw
            )
            self.revision = snapshot["revision"]
        if snapshot["directory"] != self.directory.version:
            self.directory.hosts = self.directory.candidate(snapshot["directory"])
            self.directory.version = snapshot["directory"]

    def status(self):
        return dict(self.current)

    async def render_notice(self, event, room):
        return await asyncio.to_thread(render, self.speech, event, room, self.templates)


async def serve(args):
    from aiohttp import web
    from .admin import application

    state = AdminState(args)
    await state.refresh()
    runner = web.AppRunner(application(state), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, args.bind, 8073).start()
    await asyncio.Event().wait()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for arg in ("state", "database", "bind", "hosts"):
        p.add_argument("--" + arg, required=True)
    asyncio.run(serve(p.parse_args()))
