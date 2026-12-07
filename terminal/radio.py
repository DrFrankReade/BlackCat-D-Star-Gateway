"""G3 registration, route selection and media for one terminal session."""

import asyncio
import base64
from collections import OrderedDict
import hashlib
import os
import secrets
import time

from speech import TARGET
from .announcement import RadioAnnouncement
from .g3 import END, G3Endpoint, G3Header, MAX_FRAMES, frame_sequence, is_printable_field, pfcs
from .moderation import announcement_text
from .notices import display_cycle
from .protocols import NULL_AMBE_FRAME, SLOW_DATA_IDLE, SLOW_DATA_SYNC, format_station_callsign
from .split_media import AUTO_REPLY_FLAGS, LocalExchange, MediaProof


DV_PORT_IDLE_SECONDS = 30
REVALIDATION_SECONDS = 10
PAIR_SECONDS = 120
LOCAL_IDLE_SECONDS = 600
LOCAL_COMMANDS = {b"       E": "echo", b"       I": "info"}
LINK_CONFIRMATIONS = {
    "link": "explicit_linked",
    "shortcut": "explicit_linked",
    "paired_select": "cowboy_link",
    "tune": None,
}
PAIR_DISPLAY = display_cycle("RX>CS + PTT TO PAIR")
DIRECTED_SLOTS = (SLOW_DATA_SYNC,) + (SLOW_DATA_IDLE,) * 5
DIRECTED_RETRY_SECONDS = 5.5
MAX_LOCAL_STREAMS = 64


def header(stream, fields):
    return b"DSVT" + bytes.fromhex("1000000020000102") + stream + b"\x80" + fields + pfcs(fields)


def destination_action(value: str, repeater: bool) -> tuple[str, str]:
    """Interpret one validated eight-character G3 destination."""
    if value.startswith("/"):
        target = value[1:7] + " " + value[7]
        return ("select", target) if TARGET.fullmatch(target) else ("unknown", "")
    if TARGET.fullmatch(value):
        return "select", value
    target = value[:6] + " " + value[6]
    if value.endswith("L") and TARGET.fullmatch(target):
        return "link", target
    # Direct Input (RPT) has seven name columns plus a separate node. When
    # the name is already REF030C, a node of A yields REF030CA on the wire.
    rpt_node = repeater and "A" <= value[7] <= "Z"
    if (value.endswith(" ") or rpt_node) and TARGET.fullmatch(target):
        return "select", target
    if value[:7] == "       " and value[7] in "LUIE":
        return {"L": "shortcut", "U": "unlink", "I": "info", "E": "echo"}[value[7]], ""
    # Direct Input (RPT) puts the repeater node in column eight, e.g. TALK   A.
    base = value[:7].rstrip()
    if repeater and "A" <= value[7] <= "Z" and base.isalpha():
        return "rpt_name", base
    word = value.strip()
    if word in ("CQCQCQ", "HOTSPOT", "TALK"):
        return "talk", ""
    # Preserve a potential mnemonic in the cached route. Settings can change
    # between lookup and PTT, and the radio may send CQ in the voice header.
    return ("gateway_cq" if repeater else "direct"), word if word.isalpha() else ""


class Radio(G3Endpoint):
    def __init__(self, gateway, peer, presence, *, edge=None, public_session=False):
        transport = edge if edge is not None else gateway
        super().__init__(peer, transport.advertise)
        self.gateway = gateway
        self.session_id = secrets.token_hex(12)
        self.edge = edge
        self.ingress = "relay" if edge is not None else "lan"
        self.public_session = public_session
        self.control_ip = peer
        self.proof = None
        self.proof_task = None
        self.local_exchange = None
        self.local_task = None
        self.next_local = 0.0
        self.next_proof = 0.0
        self.public_confirmed = False
        self.first_public_ptt = False
        self.greeting_retried = False
        self.last_dv = 0.0
        self.rebind_challenge = None
        self.sockets = transport.sockets
        self.terminal = presence[24:32].decode("ascii").strip()
        directed_terminal = os.environ.get("DSTAR_AUTO_RECEIPT_TERMINAL")
        self.directed_link = bool(public_session and directed_terminal and self.terminal == directed_terminal)
        self.owner = presence[16:24].decode("ascii").strip()
        self.station = presence[8:16]
        self.room = self.down = None
        self.routes = OrderedDict()
        self.seen = time.monotonic()
        self.signals = asyncio.Queue(8)
        self.last_notice = OrderedDict()
        self.announcement = None
        self.last_release = 0.0
        self.pending_tune = None
        self.link_confirmation = None
        self.selection_id = 0
        self.notifier = asyncio.create_task(self.notices())
        self.active_since = None
        self.started = 0
        self.last_header = None
        self.summary = None
        self.recording = None
        self.recent_end = None
        self.ping_timer = None

    def schedule_ping(self, seconds):
        if self.ping_timer is not None:
            self.ping_timer.cancel()
        self.ping_timer = (
            asyncio.get_running_loop().call_later(seconds, self.ping, seconds) if seconds else None
        )

    def ping(self, seconds):
        self.ping_timer = asyncio.get_running_loop().call_later(seconds, self.ping, seconds)
        if not self.public_session or self.public_confirmed:
            self.send("dv", b"PING", self.radio)

    def event(self, kind, **fields):
        self.gateway.event(kind, radio=self.radio[0], **fields)

    def private_header(self):
        settings = self.gateway.settings
        station = self.station
        if settings.get("callsign"):
            station = format_station_callsign(settings["callsign"], settings["module"])
        stream = self.last_header[12:14] if self.last_header else b"\0\1"
        sender = self.last_header[42:54] if self.last_header else station + b"    "
        fields = bytes(3) + station + station[:7] + b"G" + b"CQCQCQ  " + sender
        return header(stream, fields)

    def notify(self, event, room=""):
        if self.public_session and not self.public_confirmed:
            return
        now = time.monotonic()
        if self.link_confirmation and room == self.link_confirmation[0]:
            if event in ("linked", "restored"):
                if self.action == ("select", room):
                    # A held Cowboy Linking PTT can outlast the notice queue's expiry.
                    # Complete the confirmation at release with a fresh timestamp.
                    return
                event = self.link_confirmation[1]
                self.link_confirmation = None
            elif self.room is None or self.room.name != room:
                self.link_confirmation = None
        if event in ("idle", "busy", "retry"):
            key = event, room
            if now - self.last_notice.get(key, -1000) < 3:
                return
            self.last_notice[key] = now
            self.last_notice.move_to_end(key)
            if len(self.last_notice) > 64:
                self.last_notice.popitem(last=False)
        if self.signals.full():
            self.signals.get_nowait()
        subscription = self.room
        if event in ("explicit_linked", "cowboy_link"):
            subscription = self.room, self.selection_id
        self.signals.put_nowait((event, room, subscription, now))

    def queue_announcement(self, text):
        text = announcement_text(text)
        if self.public_session and (not self.public_confirmed or self.candidate_peer not in (None, self.radio)):
            raise ValueError("Wait for the radio to verify its voice connection.")
        if not self.gateway.speech.encoder:
            raise ValueError("Station speech synthesis is unavailable.")
        if self.announcement:
            raise ValueError("This radio already has an announcement pending.")
        self.announcement = RadioAnnouncement(self, text)

    @property
    def announcement_ready(self):
        return self.announcement is not None and self.announcement.ready

    def notice_current(self, event, subscription, queued):
        if time.monotonic() - queued > 30:
            return False
        if event in ("explicit_linked", "cowboy_link"):
            subscription, selection_id = subscription
            if self.selection_id != selection_id:
                return False
        if self.room is not subscription and event != "connected":
            return False
        if event in ("linked", "explicit_linked", "cowboy_link", "restored"):
            return self.room is not None and self.room.state == "linked"
        if event in ("linking", "retry") and self.room:
            return self.room.state == event
        return True

    async def notices(self):
        while True:
            notice = await self.signals.get()
            try:
                await self.announce(*notice)
            except Exception as exc:
                self.event("announcement_error", error=str(exc))

    async def announce(self, event, room, subscription, queued):
        await asyncio.sleep(self.gateway.speech.settings["turnaround_ms"] / 1000)
        if not self.notice_current(event, subscription, queued):
            return
        frames, text, display, error = await self.gateway.render_notice(event, room)
        while self.header or self.down or self.announcement_ready or (self.playback and not self.playback.done()):
            if not self.notice_current(event, subscription, queued):
                return
            await asyncio.sleep(0.05)
        if not self.notice_current(event, subscription, queued):
            return
        self.event(
            "announcement", outcome=event, target=room, text=text, display=display, error=error
        )
        self.playback = asyncio.create_task(
            self.play(
                self.private_header(),
                frames,
                len(frames) % 21,
                self.gateway.speech.sender,
                b"INFO",
                "speech",
            )
        )
        try:
            await self.playback
        except asyncio.CancelledError:
            # Local PTT preempts private playback. A cancelled session must still exit.
            if asyncio.current_task().cancelling():
                raise
            if (
                self.public_session
                and event in ("welcome", "connected")
                and not self.greeting_retried
                and not self.signals.full()
                and self.notice_current(event, subscription, queued)
            ):
                # Keep one retry, with the original expiry. Radio traffic keeps priority.
                self.greeting_retried = True
                self.signals.put_nowait((event, room, subscription, queued))

    def close_interval(self):
        if self.active_since is not None:
            self.gateway.record(self, "membership", self.interval_room, self.active_since)
            self.active_since = None

    def on_state(self, event, room):
        self.close_interval()
        if event in ("linked", "restored"):
            self.active_since = time.time()
            self.interval_room = room
        self.event(event, target=room)
        self.notify(event, room)

    def route(self, field, repeater):
        if len(field) != 8 or not is_printable_field(field) or not field.strip():
            return None
        action = destination_action(field.decode("ascii"), repeater)
        if self.public_session:
            # Each lookup gets a fresh return-path challenge, including repeated
            # lookups of the same destination. Cached routes still work on the bound port.
            dest = base64.b32encode(secrets.token_bytes(5))[:7] + b"B"
            if dest in self.routes:
                return None
            return self.remember_public_route(dest, field, repeater, time.monotonic(), from_control=True)
        elif repeater and action[0] == "rpt_name" and self.talk_name(action[1]):
            return self.cache_route(field, ("named_talk", action[1]))
        elif action[0] == "select":
            dest = field if repeater and not field.startswith(b"/") else action[1].encode("ascii")
        else:
            digest = hashlib.sha256(bytes([repeater]) + field).hexdigest()
            dest = ("T" + digest[:6].upper() + "B").encode("ascii")
        return self.cache_route(dest, action)

    def remember_public_route(self, dest, field, repeater, issued_at, *, from_control=False):
        action = destination_action(field.decode("ascii"), repeater)
        proof = self.proof
        if proof and proof.matches_lookup(field, repeater, issued_at):
            if proof.directed and not from_control:
                # The public ingress can defer choosing a radio for an
                # anonymous route. A returned receipt needs a positive
                # attribution on the control side as well as the media side.
                lookup = self.gateway.ingress.lookups.get(dest)
                if lookup is None or lookup.identity != (self.owner, self.terminal):
                    return None
            action = ("pair_reply", "")
        if self.cache_route(dest, action) is None:
            return None
        expires = issued_at + REVALIDATION_SECONDS
        eligible = not self.public_confirmed or issued_at - self.last_dv >= DV_PORT_IDLE_SECONDS
        if eligible and (not self.rebind_challenge or expires >= self.rebind_challenge[1]):
            self.rebind_challenge = dest, expires
        return dest

    def cache_route(self, dest, action):
        if dest in self.routes and self.routes[dest] != action:
            return None
        self.routes[dest] = action
        self.routes.move_to_end(dest)
        cache_limit = 8 if self.public_session and not self.public_confirmed else 512
        if len(self.routes) > cache_limit:
            self.routes.popitem(last=False)
        return dest

    def receive(self, leg, data, peer):
        if leg in ("presence", "route"):
            self.reply_to_control(leg, data, peer)
            return
        if leg != "dv" or (self.public_session and peer[1] < 1024):
            return
        if len(data) == 56:
            self.receive_header(data, peer)
        elif len(data) == 27 and data[:5] == b"DSVT\x20" and data[8] == 0x20:
            self.route_frame(data, peer)

    def route_frame(self, data, peer):
        if self.candidate_peer == peer:
            local = self.local_exchange
            if local and local.active and data[12:14] == local.header.stream:
                self.local_frame(local, data)
            elif self.proof:
                self.proof_frame(data)
            return
        if not self.public_session or peer == self.radio:
            self.receive_frame(data)

    def reply_to_control(self, leg, data, peer):
        size = 32 if leg == "presence" else 16
        if len(data) != size or data[2] & 0x80:
            return
        reply = bytearray(data)
        reply[2] |= 0x80
        reply[3] = 0
        if leg == "presence":
            self.seen = time.monotonic()
            self.send(leg, reply + self.advertised, peer)
            return
        dest = self.route(data[8:], bool(data[2] & 0x10))
        if dest:
            self.seen = time.monotonic()
        reply[3] = int(dest is None)
        padded = dest or bytes(8)
        address = self.advertised if dest else bytes(4)
        self.send(leg, reply + padded[:7] + b"G" + padded + address, peer)

    def cached_local_command(self, peer, my, ur):
        # RS-MS3A retains destination routes across sessions and network changes.
        command = LOCAL_COMMANDS.get(ur)
        if not command or not self.public_session:
            return None
        if self.public_confirmed and peer == self.radio:
            if self.last_header and my == self.last_header[42:50].decode("ascii").strip():
                return command
            return None
        if self.candidate_peer != peer:
            return None
        local = self.local_exchange
        if local and local.established and time.monotonic() < local.expires:
            if my == local.header.callsign:
                return command
        proof = self.proof
        if proof and proof.code and my == proof.my.decode("ascii").strip():
            return command
        return None

    def receive_header(self, data, peer, *, receipt_released=False):
        now = time.monotonic()
        call = G3Header.from_datagram(data)
        if call is None or not self.can_start_uplink(call, now):
            return
        if call.valid_rf() and self.gateway.allowed_my(self, call.callsign):
            self.admit_uplink(call, peer, now, receipt_released=receipt_released)

    def receive_validated_header(self, call, peer):
        """Public ingress has already validated the RF fields and MY callsign."""
        now = time.monotonic()
        if self.can_start_uplink(call, now):
            self.admit_uplink(call, peer, now)

    def can_start_uplink(self, call, now):
        if self.header or call.stream == bytes(2):
            return False
        return not (self.recent_end and self.recent_end[0] == call.packet and now < self.recent_end[1])

    def admit_uplink(self, call, peer, now, *, receipt_released=False):
        rebinding = self.public_confirmed and peer != self.radio
        needs_proof = self.public_session and peer[0] != self.control_ip and (
            not self.public_confirmed or rebinding
        )
        if self.directed_link and call.flags[0] & 7 == 6:
            if (call.flags != AUTO_REPLY_FLAGS or not self.proof or not self.proof.directed
                    or self.candidate_peer != peer):
                return
        action = self.header_action(call, peer, verify_selection=self.directed_link and needs_proof)
        if action is None:
            return
        action = self.admit_media(call, peer, now, action, rebinding, needs_proof, receipt_released)
        if action is None:
            return
        if self.public_session:
            action = self.confirm_endpoint(peer, now, action, rebinding)
        self.begin_uplink(call, now, action)

    def talk_name(self, name):
        return name in ("TALK", "HOTSPOT") or name in self.gateway.settings.get("talk_aliases", ())

    def bound_control_peer(self, peer):
        return self.public_confirmed and peer == self.radio and peer[0] == self.control_ip

    def linked_to(self, target):
        return self.room is not None and self.room.name == target and self.room.state == "linked"

    def bound_repeater_route(self, field):
        if not self.bound_control_peer(self.radio):
            return None
        kind, name = destination_action(field.decode("ascii"), True)
        if kind == "select" and (self.linked_to(name) or self.gateway.settings.get("cowboy_linking", False)):
            return self.cache_route(field, ("room_cq", name))
        if kind == "rpt_name" and self.talk_name(name):
            return self.cache_route(field, ("named_talk", name))
        return None

    def header_action(self, call, peer, *, verify_selection):
        cached = self.routes.get(call.route)
        if cached and cached[0] == "named_talk" and self.public_session and not self.bound_control_peer(peer):
            return None
        if cached and cached[0] == "room_cq":
            if not self.bound_control_peer(peer):
                return None
            target = cached[1]
            cq = call.ur == b"CQCQCQ  "
            if not cq and destination_action(call.ur.decode(), True) != ("select", target):
                return None
            if self.linked_to(target):
                return "talk", "" if cq else target
            if self.gateway.settings.get("cowboy_linking", False):
                return "select", target
            return None
        command = self.cached_local_command(peer, call.callsign, call.ur)
        if command:
            if call.route in self.routes and self.routes[call.route][0] != command:
                return None
            return command, ""
        if self.public_session and call.route not in self.routes:
            return None
        return self.resolve_action(call.route, call.ur, verify_selection=verify_selection)

    def admit_media(self, call, peer, now, action, rebinding, needs_proof, receipt_released):
        name, _ = action
        if not self.directed_link and call.flags[0] & 7 == 6 and name in ("talk", "select", "link", "shortcut"):
            # A handset receipt carrying a cached operator destination is not a PTT.
            return None
        if self.directed_link and call.flags == AUTO_REPLY_FLAGS and name != "pair_reply":
            # RS-MS3A may still be using the previous destination. Count the
            # guess, but never route voice or position data from its auto reply.
            self.prove_media(call, peer, now, ("unmatched_receipt", ""))
            return None
        if needs_proof and (call.ur in LOCAL_COMMANDS or name in ("info", "echo")):
            if name == LOCAL_COMMANDS.get(call.ur):
                self.start_local(call, peer, name, now)
            return None
        if rebinding and not self.can_rebind(call.route, now):
            return None
        if needs_proof:
            return self.prove_media(call, peer, now, action, receipt_released=receipt_released)
        return None if name == "pair_reply" else action

    def confirm_endpoint(self, peer, now, action, rebinding):
        self.clear_proof()
        self.clear_local()
        self.last_dv = now
        self.rebind_challenge = None
        if rebinding:
            if self.radio[0] != self.control_ip:
                self.edge.unbind_media(self.radio)
            self.radio = peer
            self.event("radio_port_revalidated")
        elif not self.public_confirmed:
            # Pin the observed NAT port only after a verified PTT. An explicit
            # first command takes precedence over the configured startup room.
            self.radio = peer
            self.public_confirmed = True
            self.first_public_ptt = True
            startup = self.gateway.settings["startup"]
            if action[0] == "talk" and startup and not self.pending_tune:
                return "tune", startup
        return action

    def begin_uplink(self, call, now, action):
        name, target = action
        if name == "paired_select" and self.linked_to(target):
            # Revalidating a moved endpoint for its existing room only confirms membership.
            name = "tune"
        elif name in ("select", "paired_select") and not self.gateway.settings.get("cowboy_linking", False):
            name = "needs_link"
        if name == "talk" and self.room and self.room.state == "linked":
            if target:
                # The operator is already talking with this reflector in TO.
                self.pending_tune = None
                self.selection_id += 1
                self.link_confirmation = None
            name = self.start_talking(call.callsign, call.packet)
        if self.announcement_ready:
            self.announcement.interrupt_for_ptt()
        elif self.playback and not self.playback.done():
            self.playback.cancel()
        self.last_header = self.header = call.packet
        self.action = name, target
        self.started = time.time()
        self.seen = self.stream_start = now
        if name == "select":
            self.request_link(target, confirmation="cowboy_link")
        room_name = self.room.name if self.room else ""
        self.summary = (call.callsign, target if name in ("select", "paired_select", "needs_link") else room_name)
        self.arm_timeout()

    @property
    def candidate_peer(self):
        now = time.monotonic()
        if self.proof and now >= self.proof.expires:
            self.clear_proof()
        local = self.local_exchange
        if local and now >= local.expires and not local.active:
            self.clear_local()
        if self.proof:
            return self.proof.peer
        return self.local_exchange.peer if self.local_exchange else None

    def stop_local_stream(self):
        if self.local_task:
            self.local_task.cancel()
            self.local_task = None
        if self.local_exchange:
            self.discard_local_input(self.local_exchange)

    def clear_local(self):
        self.stop_local_stream()
        self.local_exchange = None

    def candidate_available(self, call, peer, now, fresh):
        candidate = self.candidate_peer
        if candidate in (None, peer):
            return True
        # A longer local-only lease must not trap a roaming phone on its old port.
        local = self.local_exchange
        if (not fresh or not local or not local.established or self.proof
                or call.my != local.header.my or local.active
                or now - local.last_frame < DV_PORT_IDLE_SECONDS
                or (self.local_task and not self.local_task.done())):
            return False
        self.clear_local()
        return True

    def local_lease_expiry(self, call, now, *, fresh):
        """Select the lease under which this same caller may request one reply."""
        previous = self.local_exchange
        proof = self.proof
        if previous and call.my != previous.header.my:
            return None
        if proof and call.my != proof.my:
            return None
        if not (fresh or (previous and now < previous.expires) or (proof and proof.code)):
            return None
        if previous:
            return previous.expires
        return now + PAIR_SECONDS if fresh else proof.expires

    def start_local(self, call, peer, command, now):
        fresh = self.fresh_route_expiry(call.route, now) is not None
        if not self.candidate_available(call, peer, now, fresh):
            return
        expires = self.local_lease_expiry(call, now, fresh=fresh)
        if expires is None:
            return
        if self.public_confirmed and now - self.last_dv < DV_PORT_IDLE_SECONDS:
            return
        previous = self.local_exchange
        if previous and previous.busy_or_duplicate(call, now, self.gateway.settings["stream_gap"]):
            return
        slots = self.gateway.local_streams
        if self not in slots and len(slots) >= MAX_LOCAL_STREAMS:
            return
        proof = self.proof
        if proof and (not proof.code or proof.directed):
            # Explicit local commands take precedence over an automatic link.
            self.clear_proof()
            if not proof.sent:
                self.next_proof = 0
        established = bool(previous and previous.established and now < previous.expires)
        self.clear_local()
        slots.add(self)
        self.local_exchange = LocalExchange(peer, expires, call, command, now, now, established)
        if self.announcement_ready:
            self.announcement.changing_endpoint()
        self.check_local_input(self.local_exchange)
        self.seen = now

    def discard_local_input(self, local):
        local.finish_input()
        local.voice.clear()
        self.gateway.local_streams.discard(self)

    def check_local_input(self, local):
        if self.local_exchange is not local or not local.active:
            return
        deadline = local.deadline(self.gateway.settings)
        if time.monotonic() >= deadline:
            self.discard_local_input(local)
        else:
            local.timer = asyncio.get_running_loop().call_later(
                deadline - time.monotonic(), self.check_local_input, local)

    def local_frame(self, local, data):
        seq = frame_sequence(data[14])
        if seq is None:
            return
        now = time.monotonic()
        if (now - local.last_frame >= self.gateway.settings["stream_gap"] or
                now - local.started >= self.gateway.settings["tx_limit"]):
            self.check_local_input(local)
            return
        local.last_frame = self.seen = now
        if not data[14] & 64:
            if local.frames >= MAX_FRAMES:
                self.discard_local_input(local)
                return
            local.frames += 1
            if local.command == "echo":
                local.voice.append((seq, data[15:]))
            return
        local.finish_input()
        self.last_release = now
        if now >= self.next_local and local.has_reply_budget():
            local.established = True
            local.expires = now + LOCAL_IDLE_SECONDS
            self.edge.renew_local(local.peer)
            self.next_local = now + 1
            self.local_task = asyncio.create_task(self.local_reply(local, seq))
        else:
            local.voice.clear()
            self.gateway.local_streams.discard(self)

    async def local_reply(self, local, end_seq):
        # This PTT funds one header, at most one frame per input frame, and one EOT.
        # No byte credit carries into the next stream or allows unsolicited traffic.
        try:
            await asyncio.sleep(0.45)
            if self.proof_task and not self.proof_task.done():
                await asyncio.wait({self.proof_task})
            reply_format = "echo"
            display = ""
            if local.command == "echo":
                frames = local.voice
                sender, suffix = local.header.my, b"ECHO"
            else:
                frames, display, reply_format = await local.render_info(self.gateway.render_notice, self.room)
                sender, suffix = self.gateway.speech.sender, b"INFO"
                end_seq = len(frames) % 21
            if self.local_exchange is not local or self.candidate_peer != local.peer:
                return
            self.event("local_reply", command=local.command, media_ip=local.peer[0],
                       media_port=local.peer[1], terminal=self.terminal, input_frames=local.frames,
                       frames=len(frames), reply_format=reply_format, display=display)
            original = local.header.packet[:15] + self.private_header()[15:]
            await self.play(original, frames, end_seq, sender, suffix,
                            local.command, peer=local.peer, header_repeats=1)
        except Exception as exc:
            self.event("local_reply_error", command=local.command, error=str(exc))
        finally:
            local.voice.clear()
            if self.local_exchange is local:
                self.gateway.local_streams.discard(self)

    def clear_proof(self):
        if self.proof_task:
            self.proof_task.cancel()
            self.proof_task = None
        self.proof = None

    def fresh_route_expiry(self, route, now):
        if self.rebind_challenge is not None:
            expected, expires = self.rebind_challenge
            if route == expected and now < expires:
                return expires
        return None

    def prove_media(self, call, peer, now, request, *, receipt_released=False):
        # The route token comes back from the control address. When DV uses a
        # different address, the handset must receive a challenge there too.
        expires = self.fresh_route_expiry(call.route, now)
        if expires is None or not self.candidate_available(call, peer, now, fresh=True):
            return None

        proof = self.proof
        if proof and proof.superseded_by(call, peer, request):
            if not proof.sent:
                self.next_proof = 0
            self.clear_proof()

        if self.proof is None:
            self.start_proof(call, peer, now, request)
            return None
        proof = self.proof
        if not proof.sent or not proof.matches_sender(call, peer):
            return None
        if request[0] != "pair_reply" or not secrets.compare_digest(call.ur, proof.code):
            proof.guesses.add(call.route)
            if len(proof.guesses) >= 3:
                self.clear_proof()
            return None
        if proof.directed and not proof.accept_directed_receipt(
            call, now, expires, self.gateway.settings, receipt_released
        ):
            return None
        if not self.edge.bind_media(peer):
            return None
        if proof.directed:
            self.next_proof = 0.0
        self.event("media_address_verified", media_ip=peer[0])
        return proof.command_on_release()

    def start_proof(self, call, peer, now, request):
        if self.directed_link and (request[0] not in ("select", "link") or call.flags != bytes(3)
                                   or call.my.decode("ascii").rstrip() != self.terminal):
            return
        if now < self.next_proof or request[0] == "pair_reply":
            return
        local = self.local_exchange
        if local and call.my != local.header.my:
            return
        self.stop_local_stream()
        self.next_proof = now + PAIR_SECONDS
        self.proof = MediaProof(peer, call.stream, call.my, request, self.next_proof,
                                directed=self.directed_link)
        if self.announcement_ready:
            self.announcement.changing_endpoint()

    def advance_receipt(self, proof, packet):
        now = time.monotonic()
        if now >= proof.receipt_deadline:
            return
        if not packet[14] & 64:
            proof.extend_receipt(now, self.gateway.settings["stream_gap"])
            return
        # Recheck the route, caller and endpoint at release. Only then does
        # the pending operator command enter the normal end-of-stream path.
        old_peer = self.radio
        original = proof.receipt.packet
        self.receive_header(original, proof.peer, receipt_released=True)
        if self.header == original:
            self.gateway.ingress.sync_media(self, old_peer)
            self.receive_frame(packet)

    def proof_frame(self, packet):
        proof = self.proof
        flags = packet[14]
        if frame_sequence(flags) is None:
            return
        stream = packet[12:14]
        if proof.receipt and stream == proof.receipt.stream:
            self.advance_receipt(proof, packet)
            return
        if stream != proof.stream or proof.code:
            return
        if not flags & 64:
            proof.frames = min(len(PAIR_DISPLAY), proof.frames + 1)
            return
        if proof.frames < len(PAIR_DISPLAY):
            # A short press earns no downlink. The next lookup may try again.
            self.next_proof = 0
            self.clear_proof()
            return
        proof.issue_code()
        self.proof_task = asyncio.create_task(self.send_pairing_prompt(proof))

    async def send_pairing_prompt(self, proof):
        # Only a complete qualifying request pays for these replies.
        await asyncio.sleep(0.45)
        if self.candidate_peer != proof.peer or self.proof is not proof:
            return
        fields = self.private_header()[15:42] + proof.code + b"PAIR"
        if proof.directed:
            # Two headers, twelve ordinary frames, and two EOTs fit inside
            # one admitted 21-frame request, both in bytes and datagrams.
            fields = fields[:19] + proof.my + proof.code + b"    "
            last_stream = await self.send_proof_stream(proof, fields, DIRECTED_SLOTS, {proof.stream})
            await asyncio.sleep(DIRECTED_RETRY_SECONDS)
            while proof.receipt and time.monotonic() < proof.receipt_deadline:
                await asyncio.sleep(max(0, proof.receipt_deadline - time.monotonic()))
            if self.candidate_peer == proof.peer and self.proof is proof:
                await self.send_proof_stream(proof, fields, DIRECTED_SLOTS, {proof.stream, last_stream})
            return
        await self.send_proof_stream(proof, fields, PAIR_DISPLAY, {proof.stream})

    async def send_proof_stream(self, proof, fields, slots, used_streams):
        stream = (1 + secrets.randbelow(65535)).to_bytes(2, "big")
        while stream in used_streams:
            stream = (int.from_bytes(stream, "big") % 65535 + 1).to_bytes(2, "big")
        packet = header(stream, fields)
        self.send("dv", packet, proof.peer)
        if not proof.sent:
            proof.first_sent_at = time.monotonic()
        proof.sent = True
        prefix = packet[:4] + b"\x20" + packet[5:14]
        for seq, slow in enumerate(slots):
            self.send("dv", prefix + bytes([seq]) + NULL_AMBE_FRAME + slow, proof.peer)
            await asyncio.sleep(0.02)
        self.send("dv", prefix + bytes([0x40 | (len(slots) % 21)]) + END, proof.peer)
        event = "directed_receipt_sent" if proof.directed else "media_verification_sent"
        self.event(event, media_ip=proof.peer[0])
        return stream

    def can_rebind(self, route, now):
        return self.fresh_route_expiry(route, now) is not None and now - self.last_dv >= DV_PORT_IDLE_SECONDS

    def resolve_action(self, destination, your_call, *, verify_selection=False):
        action = self.routes.get(destination)
        if action is None:
            target = destination.decode("ascii")
            if TARGET.fullmatch(target):
                action = ("select", target)
            elif self.route(your_call, False) == destination:
                action = self.routes[destination]
            else:
                return "unmapped", ""
        name, target = action
        if name in ("rpt_name", "named_talk"):
            if self.talk_name(target):
                ur = your_call.decode("ascii")
                # Some terminals keep the slash-prefixed destination in UR instead of CQ.
                if ur.startswith("/"):
                    ur = ur[1:7] + " " + ur[7]
                if (your_call == b"CQCQCQ  " or ur.rstrip() == target
                        or destination_action(ur, True) == ("rpt_name", target)):
                    return "talk", ""
            return "gateway_cq", ""
        if name in ("gateway_cq", "direct"):
            if target and target in self.gateway.settings.get("talk_aliases", ()):
                if your_call == b"CQCQCQ  " or your_call.decode().strip() == target:
                    return "talk", ""
            return name, ""
        if name == "talk" and destination_action(your_call.decode(), False)[0] != "talk":
            return "unmapped", ""
        if name in ("select", "link"):
            linked_here = self.linked_to(target)
            # A retained route must agree with a named destination. A normalized
            # CQ header can use the lookup except when proving a directed rebind.
            if your_call != b"CQCQCQ  " or (linked_here and verify_selection):
                echoed_repeater = name == "select" and your_call == destination[:8]
                selected = destination_action(your_call.decode(), echoed_repeater)
                if selected != action:
                    return "unmapped", ""
            if linked_here and name == "select" and not verify_selection:
                name = "talk"
        return name, target

    def start_talking(self, my, data):
        if self.gateway.policy(self, my) != "allow":
            return "muted"
        history_age = time.monotonic() - self.gateway.history.db_seen
        if not self.gateway.settings["allow_tx"] or history_age > 60:
            return "disabled"
        if not self.room.begin(self, int.from_bytes(data[12:14], "big"), data[15:]):
            return "busy"
        self.recording = []
        self.voice_meta = (my, self.room.name, time.time())
        return "voice"

    def receive_frame(self, data):
        if not self.header or data[12:14] != self.header[12:14]:
            return
        seq = frame_sequence(data[14])
        if seq is None:
            return
        self.seen = time.monotonic()
        self.last_dv = self.seen
        if self.seen - self.stream_start >= self.gateway.settings["tx_limit"]:
            self.expire()
            self.notify("limit")
            return
        name, target = self.action
        end = bool(data[14] & 0x40)
        if name == "voice" and self.room:
            self.room.enqueue(self, seq, data[15:], end)
        if end:
            if name == "echo" and self.frames and not self.announcement_ready:
                self.playback = asyncio.create_task(self.echo(self.private_header(), self.frames, seq))
            elif name not in ("voice", "muted", "echo", "select"):
                self.command(name, target)
            self.complete(name)
            return
        if name == "echo":
            if len(self.frames) >= MAX_FRAMES:
                self.expire()
                return
            self.frames.append((seq, data[15:]))
        self.arm_timeout()

    def request_link(self, target, *, confirmation=None):
        self.pending_tune = None
        self.selection_id += 1
        self.link_confirmation = (target, confirmation) if confirmation else None
        self.gateway.link(self, target)
        if self.room is None or self.room.name != target:
            self.link_confirmation = None

    def command(self, name, target):
        if name in LINK_CONFIRMATIONS:
            target = self.gateway.settings["shortcut"] if name == "shortcut" else target
            self.request_link(target, confirmation=LINK_CONFIRMATIONS[name])
        elif name == "unlink":
            self.pending_tune = None
            self.selection_id += 1
            self.link_confirmation = None
            if self.room:
                self.room.detach(self)
            self.notify("unlinked")
        elif name == "info":
            state = self.room.state if self.room else "idle"
            self.notify("info_" + state, self.room.name if self.room else "")
        elif name in ("unknown", "busy", "disabled"):
            self.notify(name)
        elif self.room is None:
            if not (self.first_public_ptt and name in ("talk", "needs_link") and not self.pending_tune):
                self.notify("idle")
        elif name in ("direct", "gateway_cq"):
            self.notify(name)
        elif self.room.state in ("linking", "retry"):
            self.notify(self.room.state, self.room.name)
        elif name != "talk":
            # A TALK PTT begun during the handshake already has its link result queued.
            self.notify("select")

    def arm_timeout(self):
        if self.timeout:
            self.timeout.cancel()
        self.timeout = asyncio.get_running_loop().call_later(
            self.gateway.settings["stream_gap"], self.expire
        )

    def submitted(self, payload, seq):
        if self.recording is not None:
            self.recording.append((seq, payload))

    def floor_ended(self):
        if self.recording is not None:
            self.gateway.media_record(self, self.recording, self.voice_meta)
            self.recording = None
        asyncio.get_running_loop().call_soon(self.apply_pending)

    def admin_tune(self, name, target):
        self.pending_tune = name, target
        self.apply_pending()

    def apply_pending(self):
        if self.public_session and not self.public_confirmed:
            return
        if not self.pending_tune or self.header or self.down:
            return
        if self.room and self.room.floor and self.room.floor["source"] is self:
            return
        name, target = self.pending_tune
        self.pending_tune = None
        self.command("tune" if name == "link" else name, target)

    def complete(self, name):
        if self.summary:
            my, room = self.summary
            outcome = "link" if name in ("select", "paired_select", "tune") else name
            self.gateway.record(self, outcome, room, self.started, my)
        self.last_release = time.monotonic()
        self.recent_end = self.header, self.last_release + 0.5
        self.reset_stream()
        self.summary = None
        if (name == "select" and self.room and self.room.state == "linked"
                and self.link_confirmation == (self.room.name, "cowboy_link")):
            self.notify("linked", self.room.name)
        if self.first_public_ptt:
            self.first_public_ptt = False
            # Queue after the command reply, and only after learning the DV endpoint.
            linking = name == "select" or name in LINK_CONFIRMATIONS or self.room or self.pending_tune
            self.notify("connected" if linking else "welcome")
        asyncio.get_running_loop().call_soon(self.apply_pending)

    def expire(self):
        if self.header:
            if self.room and self.room.floor and self.room.floor["source"] is self:
                self.room.finish()
            self.complete(self.action[0])

    def down_start(self, floor):
        if self.down or self.header or self.announcement_ready:
            return False
        if self.playback and not self.playback.done():
            self.playback.cancel()
        self.down = floor
        self.rx_slots = 0
        stream = floor["stream"].to_bytes(2, "big")
        pkt = header(stream, floor["wire"][:39])
        for _ in range(5):
            self.send("dv", pkt, self.radio)
        return True

    def down_frame(self, floor, seq, payload, end):
        stream = floor["stream"].to_bytes(2, "big")
        self.send(
            "dv",
            b"DSVT"
            + bytes.fromhex("2000000020000102")
            + stream
            + bytes([seq | (64 if end else 0)])
            + (END if end else payload),
            self.radio,
        )
        if end:
            self.gateway.history.put(
                "radio_rx",
                self.radio[0],
                self.owner,
                self.room.name,
                floor["at"],
                slot_count=self.rx_slots,
            )
            self.down = None
            asyncio.get_running_loop().call_soon(self.apply_pending)
        else:
            self.rx_slots += 1

    def leave(self):
        if self.announcement:
            self.announcement.interrupt_for_ptt()
            self.announcement.task.cancel()
        self.clear_proof()
        self.clear_local()
        if self.public_confirmed and self.radio[0] != self.control_ip:
            self.edge.unbind_media(self.radio)
        self.schedule_ping(0)
        self.pending_tune = None
        self.expire()
        if self.room:
            self.room.detach(self)
        self.notifier.cancel()
        if self.playback:
            self.playback.cancel()
