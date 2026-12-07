"""Network-only multi-terminal D-STAR gateway."""

import argparse
import asyncio
from collections import Counter, deque
from datetime import datetime, timezone
import hashlib
import ipaddress
import os
from pathlib import Path
import signal
import time

import tomlkit

from terminal.g3 import G3Header, PORTS, Receiver, is_printable_field
from terminal.admission import PublicIngress, public_identity
from terminal.edge import RadioEdge
from terminal.config import atomic, Directory, load_config, public, DEFAULTS
from terminal.control import control, supervise
from terminal.history import History
from terminal.notices import SHORT, render, render_announcement
from terminal.protocols import parse_target
from terminal.radio import Radio
from terminal.room import Room


class Gateway:
    def __init__(self, args):
        self.advertise = args.advertise
        self.state = Path(args.state)
        self.state.mkdir(parents=True, exist_ok=True)
        self.config = self.state / "gateway.toml"
        if not self.config.exists():
            doc = tomlkit.parse(Path(args.config).read_text(encoding="utf-8"))
            doc["station"] = DEFAULTS | {"callsign": args.callsign}
            doc["radios"] = [dict(ip=args.radio, terminal=args.terminal, operator=args.operator)]
            atomic(self.config, tomlkit.dumps(doc).encode())
        self.sockets, self.radios, self.rooms = {}, {}, {}
        self.last, self.counts, self.events = {}, Counter(), deque(maxlen=256)
        self.sequence = 0
        self.timing = Counter()
        self.synthesis = asyncio.Semaphore(2)
        self.local_streams = set()
        self.rendering = {}
        self.control_rate = {}
        self.public_sessions = set()
        self.ingress = PublicIngress()
        self.public_admissions = (0, 0)
        self.last_good = self.state / "gateway.last-good.toml"
        try:
            self.apply(self.config.read_bytes().decode("utf-8"))
        except (ValueError, KeyError, TypeError) as exc:
            if not self.last_good.exists():
                raise
            self.apply(self.last_good.read_bytes().decode("utf-8"))
            self.event("config_rejected", error=str(exc))
        self.directory = Directory(self.state, args.hosts)
        self.history = History(args.database, self.state / "telemetry.sqlite")
        self.lock = asyncio.Lock()
        self.started = time.time()

    def save_config(self, raw):
        old = self.config.read_bytes()
        digest = hashlib.sha256(old).hexdigest()
        if digest != self.revision and old != self.last_good.read_bytes():
            raise ValueError(
                "The file has been edited externally; resolve the conflict before saving"
            )
        history = self.state / "config-history"
        history.mkdir(exist_ok=True)
        atomic(history / (digest + ".toml"), old)
        atomic(self.config, raw.encode())

    def apply(self, raw, save=False):
        doc, settings, enrollment, rules, templates, speech = load_config(raw)
        old_ping = getattr(self, "settings", {}).get("radio_ping_seconds")
        if self.rooms and any(settings[k] != self.settings[k] for k in ("callsign", "module")):
            raise ValueError("Drain reflector links before changing gateway identity")
        if save:
            self.save_config(raw)
        self.doc, self.settings, self.enrollment, self.rules, self.templates, self.speech = (
            doc,
            settings,
            enrollment,
            rules,
            templates,
            speech,
        )
        self.revision = hashlib.sha256(raw.encode()).hexdigest()
        atomic(self.last_good, raw.encode())
        self.reconcile_radios()
        for room in list(self.rooms.values()):
            if self.reflector_blocked(room.target.name):
                room.terminate("disabled")
        if old_ping != settings["radio_ping_seconds"]:
            for radio in self.radios.values():
                radio.schedule_ping(settings["radio_ping_seconds"])

    def reconcile_radios(self):
        for ip in self.control_rate.keys() - self.enrollment.keys() - self.ingress.groups.keys():
            self.control_rate.pop(ip)
        for ip, r in list(self.radios.items()):
            if not self.session_allowed(r.control_ip, r) or self.policy(r) == "ban":
                self.remove(ip)
            elif r.room and r.room.floor and r.room.floor["source"] is r:
                if self.policy(
                    r, r.last_header[42:50].decode().strip()
                ) != "allow" or not self.settings["allow_tx"]:
                    r.room.finish()
                    if r.header:
                        r.action = "muted", ""

    def session_allowed(self, ip, radio):
        entry = self.enrollment.get(ip)
        if radio.public_session:
            return (entry is None and self.settings["public_relay"]
                    and not (radio.public_confirmed and radio.radio[0] in self.enrollment))
        return (
            entry is not None
            and entry["terminal"] == radio.terminal
            and entry["operator"] == radio.owner
            and entry.get("ingress", "lan") == radio.ingress
        )

    def policy(self, r, my=""):
        result = self.identity_policy(r.control_ip, r.owner, r.terminal, my, edge=r.edge)
        if r.public_confirmed and r.radio[0] != r.control_ip:
            media = self.identity_policy(r.radio[0], r.owner, r.terminal, my, edge=r.edge)
            if media == "ban" or (media == "mute" and result == "allow"):
                return media
        return result

    def identity_policy(self, ip, owner, terminal, my="", *, edge=None):
        addr = ipaddress.IPv4Address(ip)
        identities = {terminal, owner, my}
        state = "allow"
        for key, network, action, expires in self.rules:
            if expires and time.time() >= expires:
                continue
            if network and addr in network:
                # A LAN source is a radio address. Only the relay supplies the
                # original internet UDP peer. Preserve existing local TX mutes.
                if action == "ban" and not (edge is not None and public(ip)):
                    continue
            elif key not in identities or action == "block":
                continue
            if action == "ban":
                return "ban"
            state = action
        return state

    def allowed_my(self, r, my):
        owner = r.owner
        if r.public_session:
            matches = my == owner or (
                len(my) == 8 and my[:7] == owner.ljust(7) and "A" <= my[7] <= "Z"
            )
            return matches and self.policy(r, my) != "ban"
        return (my == owner or my[:7].rstrip() == owner) and self.policy(r, my) != "ban"

    async def render_notice(self, event, room, *, compact=False):
        key = self.revision, event, room, compact
        task = self.rendering.get(key)
        if task is None:
            speech, templates = self.speech, self.templates
            if compact:
                templates = {event: (SHORT[event], templates[event][1])}

            async def make():
                async with self.synthesis:
                    return await asyncio.to_thread(render, speech, event, room, templates)

            task = asyncio.create_task(make())
            self.rendering[key] = task
            task.add_done_callback(lambda _: self.rendering.pop(key, None))
        return await asyncio.shield(task)

    async def render_announcement(self, text):
        async with self.synthesis:
            return await asyncio.to_thread(render_announcement, self.speech, text)

    def remove(self, ip):
        radio = self.radios.pop(ip)
        if radio.public_session:
            self.ingress.remove(radio)
        self.public_sessions.discard(ip)
        if radio.control_ip not in self.ingress.groups:
            self.control_rate.pop(radio.control_ip, None)
        radio.leave()

    def within_control_limit(self, ip):
        now = int(time.monotonic())
        window, count = self.control_rate.get(ip, (now, 0))
        count = count + 1 if window == now else 1
        self.control_rate[ip] = now, count
        return count <= 30

    def register(self, data, peer, entry, edge):
        if len(data) != 32 or data[2] & 0x80 or not is_printable_field(data[8:]):
            return
        if (
            data[24:].rstrip() != entry["terminal"].encode()
            or data[16:24].strip() != entry["operator"].encode()
        ):
            return
        ip = peer[0]
        if ip in self.radios:
            self.radios[ip].receive("presence", data, peer)
            return
        if self.identity_policy(ip, entry["operator"], entry["terminal"], edge=edge) == "ban":
            return
        radio = self.start_session(data, peer, edge, public_session=False)
        startup = entry.get("startup", self.settings["startup"])
        if startup:
            self.link(radio, startup, greeting=True)
        else:
            radio.notify("welcome")

    def start_session(self, data, peer, edge, *, public_session):
        ip = peer[0]
        radio = Radio(self, ip, data, edge=edge, public_session=public_session)
        key = ip if ip not in self.radios else radio.session_id
        self.radios[key] = radio
        radio.schedule_ping(self.settings["radio_ping_seconds"])
        if public_session:
            self.public_sessions.add(key)
            self.ingress.add(radio, peer)
        radio.receive("presence", data, peer)
        self.event(
            "registered",
            terminal=radio.terminal,
            callsign=radio.owner,
            radio=ip,
            ingress=radio.ingress,
            public_session=public_session,
        )
        return radio

    def register_public(self, data, peer, edge):
        if len(self.public_sessions) >= self.settings["max_public_sessions"]:
            return
        identity = public_identity(data)
        if identity is None or not public(peer[0]):
            return
        # Bound new allocations across all unauthenticated addresses. Existing
        # radios bypass this budget so a burst cannot disrupt their keepalives.
        now = int(time.monotonic())
        window, count = self.public_admissions
        count = count + 1 if window == now else 1
        self.public_admissions = now, count
        if count > 64 or self.identity_policy(peer[0], *identity, edge=edge) == "ban":
            return
        self.start_session(data, peer, edge, public_session=True)

    def receive_public(self, leg, data, peer, edge):
        ip = peer[0]
        if leg == "dv":
            self.public_dv(data, peer, edge)
            return
        group = self.ingress.groups.get(ip, {})
        if group and not self.within_control_limit(ip):
            return
        if leg == "presence":
            radio = group.get(public_identity(data))
            if radio is None:
                self.register_public(data, peer, edge)
            elif radio.edge is edge:
                radio.control_peer = peer
                radio.receive(leg, data, peer)
        elif leg == "route" and group and next(iter(group.values())).edge is edge:
            self.ingress.lookup(data, peer, group)

    def public_dv(self, data, peer, edge):
        if peer[1] < 1024 or data[:4] != b"DSVT":
            return
        if len(data) == 27:
            radio = self.ingress.media_owner(peer)
            if radio and radio.edge is edge:
                radio.receive("dv", data, peer)
            return
        header = G3Header.from_datagram(data)
        if header is None:
            return
        header = self.ingress.header_route(header, peer)
        my = header.callsign
        radio = self.ingress.resolve(header.route, peer, my, header.ur)
        if radio is None or radio.edge is not edge or not self.allowed_my(radio, my):
            return
        if not public(peer[0]) or not header.valid_rf():
            return
        if self.identity_policy(peer[0], radio.owner, radio.terminal, my, edge=edge) == "ban":
            return
        self.ingress.deliver_header(radio, header, peer)

    def receive(self, leg, data, peer, *, edge=None):
        ip = peer[0]
        entry = self.enrollment.get(ip)
        ingress = "relay" if edge is not None else "lan"
        if entry is None:
            if edge is not None and self.settings["public_relay"]:
                self.receive_public(leg, data, peer, edge)
            return
        if entry.get("ingress", "lan") != ingress:
            return
        if leg != "dv" and not self.within_control_limit(ip):
            return
        if leg == "presence":
            self.register(data, peer, entry, edge)
        elif ip in self.radios:
            self.radios[ip].receive(leg, data, peer)

    def reflector_blocked(self, name):
        key = "REFLECTOR:" + name
        return any(
            match == key and action == "block" and (not expires or expires > time.time())
            for match, _, action, expires in self.rules
        )

    def reflector_address(self, target):
        private = self.doc.get("private_hosts", {}).get(target.name)
        if private:
            return private
        entry = self.directory.hosts.find_exact(target)
        if entry and public(entry.ipv4):
            return entry.ipv4
        return None

    def attach_room(self, radio, target):
        name = str(target)
        if self.reflector_blocked(target.name):
            return "disabled"
        address = self.reflector_address(target)
        if not address:
            return "unknown"
        endpoint = (address, target.port)
        # One active login per upstream endpoint and one endpoint per room name.
        old = radio.room
        room = self.rooms.get(name)
        obsolete = [
            r for r in self.rooms.values()
            if (r.name == name or r.endpoint == endpoint) and (r.name, r.endpoint) != (name, endpoint)
        ]
        if any(r.members and not (r is old and r.members == {radio}) for r in obsolete):
            return "busy"
        if room is None or room in obsolete:
            remaining = len(self.rooms) - len(obsolete)
            if remaining >= self.settings["max_rooms"]:
                if (remaining > self.settings["max_rooms"] or old is None
                        or old in obsolete or old.members != {radio}):
                    return "busy"
                obsolete.append(old)
            room = None
        # Commit only after the new selection passes policy and capacity checks.
        if old and old is not room:
            old.detach(radio)
        for previous in obsolete:
            previous.close()
        if room is None:
            room = self.rooms[name] = Room(self, target, endpoint)
        room.attach(radio)
        return None

    def link(self, radio, name, greeting=False):
        if greeting:
            radio.notify("connected")
        target = parse_target(name) if name else None
        if radio.room and target and radio.room.name == str(target):
            radio.notify(radio.room.state, radio.room.name)
            return
        if target is None:
            radio.notify("select")
            return
        if not self.settings["callsign"]:
            radio.notify("disabled", str(target))
            return
        outcome = self.attach_room(radio, target)
        if outcome:
            radio.notify(outcome, str(target))
        elif radio.room.state != "linked":
            radio.notify("linking", str(target))

    def record(self, radio, kind, room, start, my=None):
        owner = radio.owner
        self.history.put(kind, radio.radio[0], owner, room, start)
        self.event(kind, radio=radio.radio[0], callsign=my or owner, target=room)

    def media_record(self, radio, frames, meta):
        my, room, start = meta
        self.history.put(
            "submitted",
            radio.radio[0],
            radio.owner,
            room,
            start,
            frames,
        )

    def event(self, kind, **fields):
        self.sequence += 1
        record = dict(
            id=self.sequence, time=datetime.now(timezone.utc).isoformat(), event=kind, **fields
        )
        self.counts[kind] += 1
        self.last[kind] = record
        self.events.append(record)

    def session_status(self, radio):
        control_ip = radio.control_ip
        media_ip, media_port = radio.radio if radio.public_confirmed else ("", None)
        return dict(
            ip=control_ip,
            radio_ip=control_ip if radio.edge is None else "",
            internet_ip=control_ip if radio.edge is not None and public(control_ip) else "",
            media_ip=media_ip,
            media_port=media_port,
            session_id=radio.session_id,
            muted=self.policy(radio) == "mute",
            terminal=radio.terminal,
            ingress=radio.ingress,
            callsign=radio.owner,
            public_session=radio.public_session,
            room=radio.room.name if radio.room else "",
            state=radio.room.state if radio.room else "idle",
            last_seen_seconds=round(time.monotonic() - radio.seen),
        )

    def status(self):
        slots = sum(self.timing.values())
        total = 0
        p99 = 0
        for ms, count in sorted(self.timing.items()):
            total += count
            if total >= 0.99 * slots:
                p99 = ms
                break
        return dict(
            mode="terminal gateway",
            pid=os.getpid(),
            started=self.started,
            counts=dict(self.counts),
            last=self.last,
            speech=bool(self.speech.encoder),
            allow_tx=self.settings["allow_tx"],
            sessions=[self.session_status(radio) for radio in self.radios.values()],
            rooms=[
                dict(target=r.name, state=r.state, listeners=len(r.members))
                for r in self.rooms.values()
            ],
            scheduler_slots=slots,
            scheduler_p99_late_ms=p99,
            telemetry_pending=self.history.queue.qsize(),
            telemetry_lost=self.history.lost,
            storage_error=self.history.error,
        )

    def session_lease_seconds(self, radio):
        full_lease = self.settings["lease_hours"] * 3600
        if not radio.public_session:
            return full_lease
        # Keep a verified cellular return path through an unlink/relink. A
        # same-IP public radio gets the full lease while attached to a room.
        if radio.public_confirmed and (radio.room or radio.radio[0] != radio.control_ip):
            return full_lease
        idle_lease = self.settings["public_idle_seconds"]
        local = radio.local_exchange
        if local and local.established:
            return max(idle_lease, local.expires - radio.seen)
        return idle_lease

    def renew_leases(self):
        now = time.monotonic()
        for session_key, radio in list(self.radios.items()):
            if (radio.public_session and radio.indexed_candidate is not None
                    and radio.candidate_peer != radio.indexed_candidate):
                self.ingress.retire_candidate(radio)
            # Downlink audio and gateway PINGs never renew the lease.
            lease = self.session_lease_seconds(radio)
            idle = now - radio.seen
            if idle > lease:
                self.event(
                    "session_expired", radio=radio.control_ip, terminal=radio.terminal, callsign=radio.owner,
                    target=radio.room.name if radio.room else "",
                    idle_seconds=int(idle), lease_seconds=lease,
                )
                self.remove(session_key)
            elif radio.active_since:
                radio.close_interval()
                radio.active_since = time.time()

    async def reload_config(self):
        # Use the same lock as admin writes, including the read of the current file.
        async with self.lock:
            raw = await asyncio.to_thread(self.config.read_bytes)
            if hashlib.sha256(raw).hexdigest() != self.revision:
                self.apply(raw.decode("utf-8"))

    async def expire_history(self):
        await self.history.archive(self.settings["detail_days"])
        await self.history.query(
            "DELETE FROM audit WHERE at < to_timestamp(%s)",
            (time.time() - self.settings["audit_days"] * 86400,),
        )

    async def maintenance_step(self, operation):
        try:
            await operation()
        except Exception as exc:
            self.event("maintenance_error", operation=operation.__name__, error=str(exc))

    async def maintain(self):
        while True:
            await asyncio.sleep(60)
            self.renew_leases()
            await self.maintenance_step(self.reload_config)
            await self.maintenance_step(self.expire_history)


async def serve(args):
    g = Gateway(args)
    await g.history.start()
    loop = asyncio.get_running_loop()
    for leg, port in PORTS.items():
        g.sockets[leg], _ = await loop.create_datagram_endpoint(
            lambda leg=leg: Receiver(g, leg), local_addr=(args.bind, port)
        )
    path = g.state / "control.sock"
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(
        lambda r, w: control(g, r, w), path=path, limit=1_000_000
    )
    path.chmod(0o600)
    edge = RadioEdge.from_env(g)
    admin = asyncio.create_task(supervise(g, args))
    g.event("ready", bind=args.bind, advertise=args.advertise, ports=PORTS)
    maintenance = asyncio.create_task(g.maintain())
    stopped = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    print("Terminal gateway ready.", flush=True)
    try:
        await stopped.wait()
    finally:
        maintenance.cancel()
        if edge:
            edge.close()
        for ip in list(g.radios):
            g.remove(ip)
        for room in list(g.rooms.values()):
            room.close()
        for transport in g.sockets.values():
            transport.close()
        admin.cancel()
        await asyncio.gather(admin, maintenance, return_exceptions=True)
        server.close()
        await server.wait_closed()
        await asyncio.wait_for(g.history.queue.join(), 5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key, default in dict(
        bind="192.0.2.10",
        advertise="192.0.2.10",
        radio="192.0.2.20",
        status_bind="127.0.0.1",
        config="/app/gateway.toml",
        hosts="/seed/DStar_Hosts.json",
        state="/state",
        callsign=os.environ.get("DSTAR_CALLSIGN", "N0CALL"),
        terminal=os.environ.get("DSTAR_TERMINAL", "N0CALL T"),
        operator=os.environ.get("DSTAR_OPERATOR", "N0CALL"),
        database="host=/run/postgresql dbname=gateway user=gateway",
    ).items():
        parser.add_argument("--" + key.replace("_", "-"), default=default)
    asyncio.run(serve(parser.parse_args()))
