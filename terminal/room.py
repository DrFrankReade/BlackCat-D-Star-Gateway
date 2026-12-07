"""One upstream UDP session and one paced, half-duplex floor per module."""

import asyncio
from collections import deque
import random
import secrets
import time

from . import protocols as p
from .g3 import END, is_printable_field, pfcs


class Room(asyncio.DatagramProtocol):
    def __init__(self, gateway, target, endpoint):
        self.gateway, self.target, self.endpoint = gateway, target, endpoint
        self.name, self.protocol = str(target), target.protocol
        self.members = set()
        self.state = "linking"
        self.transport = self.worker = self.clock = None
        self.last_peer = 0
        self.login_sent = False
        self.floor = None
        self.recent = deque(maxlen=240)
        self.empty_timer = None

    @property
    def cfg(self):
        return self.gateway.settings

    def attach(self, radio):
        if self.empty_timer:
            self.empty_timer.cancel()
            self.empty_timer = None
        self.members.add(radio)
        radio.room = self
        if self.worker is None:
            self.worker = asyncio.create_task(self.run())
        elif self.state == "linked":
            radio.on_state("linked", self.name)

    def detach(self, radio):
        if radio.down and radio.down is self.floor:
            radio.down_frame(self.floor, self.floor["slot"] or 0, END, True)
        if self.floor and self.floor["source"] is radio:
            self.finish()
        self.members.discard(radio)
        radio.room = None
        radio.close_interval()
        if not self.members and self.empty_timer is None:
            grace = self.cfg["empty_grace"] if self.state == "linked" else 0
            self.empty_timer = asyncio.get_running_loop().call_later(grace, self.close)

    def close(self):
        if self.gateway.rooms.get(self.name) is not self:
            return
        self.gateway.rooms.pop(self.name)
        if self.empty_timer:
            self.empty_timer.cancel()
        if self.worker:
            self.worker.cancel()
        self.finish()
        self.disconnect()

    def disconnect(self):
        if self.transport:
            self.transport.sendto(
                p.build_unlink_packet(
                    self.target, self.cfg["callsign"], local_module=self.cfg["module"]
                )
            )
            self.transport.close()
            self.transport = None

    def change(self, state, event):
        self.state = state
        for radio in list(self.members):
            radio.on_state(event, self.name)

    def terminate(self, event):
        self.finish()
        for radio in list(self.members):
            self.detach(radio)
            radio.on_state(event, self.name)
        self.close()

    async def run(self):
        started_retry = None
        delay = 2
        while True:
            try:
                await self.connect()
                started_retry, delay = None, 2
                await self.keepalive()
            except (OSError, TimeoutError):
                initial = self.state == "linking"
                self.finish()
                self.disconnect()
                if initial:
                    self.terminate("failed")
                    return
                if started_retry is None:
                    started_retry = time.monotonic()
                    self.change("retry", "retry")
                if time.monotonic() - started_retry >= self.cfg["retry_budget"]:
                    self.terminate("offline")
                    return
                await asyncio.sleep(delay * random.uniform(0.8, 1.2))
                delay = min(delay * 2, 60)

    async def connect(self):
        loop = asyncio.get_running_loop()
        # The wrapper ignores callbacks from the old socket after reconnecting.
        self.transport, _ = await loop.create_datagram_endpoint(
            lambda: Wire(self), remote_addr=self.endpoint
        )
        self.login_sent = False
        started = time.monotonic()
        next_send = started
        while self.state != "linked":
            now = time.monotonic()
            if now - started >= self.cfg["handshake"]:
                raise TimeoutError
            if now >= next_send:
                self.send(
                    p.build_link_packet(
                        self.target, self.cfg["callsign"], local_module=self.cfg["module"]
                    )
                )
                next_send = now + 2
            await asyncio.sleep(0.2)

    async def keepalive(self):
        dplus = self.protocol == p.Protocol.DPLUS
        while self.state == "linked":
            silence = self.cfg["dplus_silence" if dplus else "peer_silence"]
            if time.monotonic() - self.last_peer >= silence:
                raise TimeoutError
            if self.protocol != p.Protocol.DCS:
                self.poll()
            await asyncio.sleep(1 if dplus else 5)

    def poll(self):
        self.send(
            p.build_poll_packet(self.target, self.cfg["callsign"], local_module=self.cfg["module"])
        )

    def send(self, data):
        if self.transport and data is not None:
            self.transport.sendto(data)

    def receive(self, data):
        ctrl = p.parse_control_packet(data, self.protocol)
        if ctrl:
            self.receive_control(ctrl)
        elif self.state == "linked":
            self.receive_media(data)

    def receive_control(self, ctrl):
        if self.protocol != p.Protocol.DPLUS and not self.matches_control(ctrl):
            return
        if ctrl.kind == p.ControlKind.LINK and self.protocol == p.Protocol.DPLUS:
            self.send(p.build_login_packet(self.cfg["callsign"]))
            self.login_sent = True
        elif ctrl.kind == p.ControlKind.NAK:
            self.terminate("refused")
        elif ctrl.kind == p.ControlKind.UNLINK:
            self.terminate("dropped")
        elif ctrl.kind in (p.ControlKind.POLL, p.ControlKind.ACK):
            self.confirm_peer(ctrl)

    def matches_control(self, ctrl):
        return (
            ctrl.local_callsign in (self.cfg["callsign"], self.target.wire_name)
            and ctrl.local_module in (None, self.cfg["module"])
            and ctrl.reflector_module in (None, self.target.module)
            and ctrl.reflector in (None, self.target.wire_name)
        )

    def confirm_peer(self, ctrl):
        if self.protocol == p.Protocol.DCS and ctrl.kind == p.ControlKind.POLL:
            if len(ctrl.raw) != 22:
                return
            self.poll()
        self.last_peer = time.monotonic()
        if self.state == "linked":
            return
        if self.protocol == p.Protocol.DPLUS:
            if ctrl.kind != p.ControlKind.ACK or not self.login_sent:
                return
        self.change("linked", "restored" if self.state == "retry" else "linked")

    def receive_media(self, data):
        packet = p.parse_media_packet(data, self.protocol)
        if packet is None:
            return
        if packet.header:
            if packet.header.crc_valid is False:
                return
            if not p.header_targets_target(packet.header, self.target):
                return
            if not is_printable_field(packet.header.raw[3:39]):
                return
            if self.floor is None:
                if packet.end:
                    return
                self.begin(None, packet.stream_id, packet.header.raw)
            elif self.floor["wire"][27:39] != packet.header.raw[27:39]:
                # DCS repeats the RF header on each frame. Keep MYCALL bound to its stream.
                return
        floor = self.floor
        if not floor or floor["source"] is not None or floor["incoming"] != packet.stream_id:
            return
        self.last_peer = time.monotonic()
        if packet.kind != p.MediaKind.HEADER:
            self.enqueue(None, packet.sequence, packet.dv_payload or END, packet.end)

    def begin(self, radio, incoming, header):
        if self.floor or self.state != "linked":
            return False
        if radio is None:
            # Downlink: RX History uses the RPT callsigns supplied by the upstream.
            routes = header[3:19]
        else:
            # Uplink: replace the terminal's lookup alias with the reflector's RF route.
            wire = p.build_rf_header(self.target, self.cfg["callsign"], local_module=self.cfg["module"])
            routes = wire[3:19]
        fields = header[:3] + routes + b"CQCQCQ  " + header[27:39]
        rf = fields + pfcs(fields)
        self.floor = dict(
            source=radio,
            incoming=incoming,
            wire=rf,
            stream=secrets.randbelow(65535) + 1,
            queue={},
            slot=None,
            count=0,
            waits=0,
            last=time.monotonic(),
            subscribers=set(),
            started=time.monotonic(),
            at=time.time(),
            received=[],
        )
        self.clock = asyncio.create_task(self.drain())
        return True

    def enqueue(self, source, seq, payload, end=False):
        f = self.floor
        if not f or f["source"] is not source:
            return
        if seq is None or not 0 <= seq <= 20 or len(payload) != 12:
            return
        if f["slot"] is None:
            f["slot"] = seq
        delta = (seq - f["slot"]) % 21
        if delta <= 10 and seq not in f["queue"]:
            f["queue"][seq] = (payload, end)
            f["last"] = time.monotonic()

    async def drain(self):
        await asyncio.sleep(0.06)
        f = self.floor
        deadline = time.monotonic()
        while self.floor is f:
            sent_at = time.monotonic()
            late_ms = max(0, int((sent_at - deadline) * 1000))
            self.gateway.timing[min(late_ms, 1000)] += 1
            if time.monotonic() - f["started"] > self.cfg["tx_limit"] + 1:
                self.finish()
                return
            seq = f["slot"]
            entry = f["queue"].pop(seq, None)
            if entry:
                payload, end = entry
                if end:
                    self.finish()
                    return
                if not f["count"] and not self.open_media(f, payload):
                    self.finish()
                    return
                self.forward(seq, payload, False)
                f["count"] += 1
                f["waits"] = 0
            elif time.monotonic() - f["last"] > self.cfg["stream_gap"]:
                self.finish()
                return
            elif not f["queue"] or f["waits"] < 1:
                f["waits"] += 1
                await asyncio.sleep(0.02)
                deadline = time.monotonic()
                continue
            f["slot"] = (seq + 1) % 21
            deadline = max(deadline + 0.02, sent_at + 0.018)
            await asyncio.sleep(max(0, deadline - time.monotonic()))

    def open_media(self, floor, payload):
        source = floor["source"]
        if source is None:
            now = time.monotonic()
            if any(
                call == floor["wire"][27:39] and sample == payload and now - at < 3
                for at, call, sample in self.recent
            ):
                return False
        else:
            header = p.build_header_packet(self.target, floor["wire"], floor["stream"])
            if header is not None:
                for _ in range(5):
                    self.send(header)
        for radio in self.members - {source}:
            if radio.down_start(floor):
                floor["subscribers"].add(radio)
        return True

    def forward(self, seq, payload, end):
        f = self.floor
        source = f["source"]
        if source:
            pkt = p.build_voice_packet(
                self.target,
                f["wire"],
                payload[:9],
                seq,
                f["stream"],
                slow_data=payload[9:],
                end=end,
                packet_counter=f["count"],
            )
            if not end:
                offset = {p.Protocol.DPLUS: 17, p.Protocol.DEXTRA: 15, p.Protocol.DCS: 46}[
                    self.protocol
                ]
                pkt = pkt[:offset] + payload + pkt[offset + 12 :]
                self.recent.append((time.monotonic(), f["wire"][27:39], payload))
                source.submitted(payload, seq)
            self.send(pkt)
        if source is None and not end:
            f["received"].append((seq, payload))
        for r in f["subscribers"].copy():
            if r.room is self and r.down is f:
                r.down_frame(f, seq, payload, end)
            else:
                f["subscribers"].discard(r)

    def finish(self):
        f = self.floor
        if f:
            if f["count"]:
                self.forward(f["slot"], END, True)
            if f["source"]:
                f["source"].floor_ended()
            elif f["received"]:
                self.gateway.history.put(
                    "upstream_rx",
                    "",
                    f["wire"][27:35].decode("ascii", "replace").strip(),
                    self.name,
                    f["at"],
                    f["received"],
                )
            self.floor = None
        if self.clock and self.clock is not asyncio.current_task():
            self.clock.cancel()
        self.clock = None


class Wire(asyncio.DatagramProtocol):
    def __init__(self, room):
        self.room = room

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.room.transport is self.transport:
            self.room.receive(data)
