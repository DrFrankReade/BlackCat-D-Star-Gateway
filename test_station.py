"""Isolated multi-radio and reflector acceptance checks. No LAN traffic."""

import asyncio
import json
import os
import signal
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import encode_basic_auth
from aiohttp.test_utils import TestClient, TestServer
import tomlkit
from PIL import Image

from harness import END
from station import Gateway, serve
from terminal import protocols as p
from terminal.notices import render, EVENTS
from terminal.admin import application
from terminal.control import AdminState, control, disconnect_reflector
from terminal.moderation import update_rule
from terminal.radio import header
from terminal.room import Room
from terminal.history import classify
from terminal.rsms1 import FAST_SYNC_DV_PAYLOAD, iter_fast_data_frames, prepare_picture


class Socket:
    def __init__(self):
        self.packets = []

    def sendto(self, data, peer):
        self.packets.append((bytes(data), peer))


class Peer(asyncio.DatagramProtocol):
    def __init__(self):
        self.packets = []

    def connection_made(self, transport):
        self.transport = transport

    async def wait_for_end(self):
        async with asyncio.timeout(2):
            while not any(
                (media := p.parse_media_packet(packet, p.Protocol.DPLUS)) and media.kind == p.MediaKind.END
                for packet in self.packets
            ):
                await asyncio.sleep(0.01)

    def datagram_received(self, data, addr):
        self.packets.append(data)
        if data == bytes.fromhex("0500180001"):
            self.transport.sendto(data, addr)
        if len(data) == 28:
            self.transport.sendto(bytes.fromhex("08c00400") + b"OKRW", addr)


class StationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        seed = root / "seed.json"
        seed.write_text(
            json.dumps(
                {"reflectors": [dict(name="REF012", reflector_type="REF", ipv4="127.0.0.1")]}
            )
        )
        self.g = Gateway(
            SimpleNamespace(
                state=root,
                advertise="127.0.0.1",
                hosts=seed,
                config="gateway.toml",
                callsign="N0CALL",
                radio="127.0.0.2",
                terminal="N0CALL T",
                operator="N0CALL",
                database="",
            )
        )
        self.g.sockets.update({k: Socket() for k in ("dv", "presence", "route")})
        self.g.settings["allow_tx"] = True
        self.peer = Peer()
        self.sock, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self.peer, local_addr=("127.0.0.1", 0)
        )
        self.addCleanup(self.sock.close)
        self.enterContext(patch("station.public", return_value=True))
        self.enterContext(
            patch.object(
                p.ReflectorTarget,
                "port",
                property(lambda _: self.sock.get_extra_info("sockname")[1]),
            )
        )
        self.ip = "127.0.0.2"
        self.reg = bytes(8) + b"N0CALL  N0CALL  N0CALL T"
        self.g.receive("presence", self.reg, (self.ip, 3210))
        self.radio = self.g.radios[self.ip]
        self.radio.notifier.cancel()
        self.n = 0

    async def asyncTearDown(self):
        for ip in list(self.g.radios):
            self.g.remove(ip)
        for room in list(self.g.rooms.values()):
            room.close()

    def key_down(self, ur, *, route=None, repeater=False):
        r = self.radio
        dest = route or r.route(ur, repeater)
        self.n += 1
        sid = self.n.to_bytes(2, "big")
        hdr = header(sid, bytes(3) + dest + dest[:7] + b"G" + ur + b"N0CALL  TEST")
        r.receive("dv", hdr, (self.ip, 40000))
        return hdr[:4] + b"\x20" + hdr[5:14]

    def key(self, ur, media=()):
        prefix = self.key_down(ur)
        for seq, data in enumerate(media):
            self.radio.receive_frame(prefix + bytes([seq]) + data)
        self.radio.receive_frame(prefix + bytes([len(media) | 64]) + END)

    async def link_to_test_reflector(self, media=()):
        self.key(b"REF012AL", media)
        room = self.radio.room
        self.assertIsNotNone(room)
        async with asyncio.timeout(3):
            while room.state != "linked":
                await asyncio.sleep(0.01)
        return room

    @unittest.skipUnless(os.name == "posix", "The station uses Unix sockets and signals")
    async def test_service_reports_udp_registration_and_closes_its_listeners(self):
        self.g.remove(self.ip)
        self.enterContext(patch("station.Gateway", return_value=self.g))
        self.enterContext(patch.object(self.g.history, "start"))
        self.enterContext(patch("station.supervise"))
        self.enterContext(patch.dict("station.PORTS", {"dv": 0, "route": 0, "presence": 0}))
        self.enterContext(patch.dict(os.environ, {"GATEWAY_EDGE_SOCKET": "", "GATEWAY_EDGE_ADVERTISE": ""}))
        loop = asyncio.get_running_loop()
        shutdown = loop.create_future()

        def install_signal(sig, callback):
            if sig == signal.SIGTERM:
                shutdown.set_result(callback)

        self.enterContext(patch.object(loop, "add_signal_handler", side_effect=install_signal))
        task = asyncio.create_task(serve(SimpleNamespace(bind="127.0.0.1", advertise="127.0.0.1")))
        stop = await asyncio.wait_for(shutdown, 3)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as radio:
                radio.bind((self.ip, 0))
                radio.setblocking(False)
                target = self.g.sockets["presence"].get_extra_info("sockname")
                await loop.sock_sendto(radio, self.reg, target)
                ack, sender = await asyncio.wait_for(loop.sock_recvfrom(radio, 64), 3)
                self.assertEqual(sender, target)
                self.assertEqual(ack, self.reg[:2] + b"\x80" + self.reg[3:] + socket.inet_aton("127.0.0.1"))

            reader, writer = await asyncio.open_unix_connection(self.g.state / "control.sock")
            try:
                writer.write(b'{"op":"snapshot"}\n')
                await writer.drain()
                snapshot = json.loads(await asyncio.wait_for(reader.readline(), 3))["result"]["status"]
            finally:
                writer.close()
                await writer.wait_closed()
            self.assertEqual([r["terminal"] for r in snapshot["sessions"]], ["N0CALL T"])
        finally:
            stop()
            await asyncio.wait_for(task, 3)
        self.assertFalse(self.g.radios)
        self.assertTrue(all(transport.is_closing() for transport in self.g.sockets.values()))

    async def test_welcome_and_unlinked(self):
        self.g.receive("presence", self.reg, (self.ip, 3123))
        self.assertEqual(self.radio.signals.qsize(), 1)
        self.assertEqual(self.radio.signals.get_nowait()[0], "welcome")
        self.key(b"CQCQCQ  ")
        self.assertEqual(self.radio.signals.get_nowait()[0], "idle")
        self.key(b"       I")
        self.assertEqual(self.radio.signals.get_nowait()[0], "info_idle")

    @unittest.skipUnless(os.name == "posix", "Station control uses a Unix socket")
    async def test_console_message_reaches_one_radio_as_synthesized_dv(self):
        if not self.g.speech.encoder:
            self.skipTest("D-STAR speech encoder unavailable")
        await self.link_to_test_reflector()
        state = self.g.state
        admin = AdminState(SimpleNamespace(state=state, database="", hosts=state / "seed.json"))
        # Only the audit database is external. HTTP, IPC, TTS and the DV encoder
        # all follow the same path as a message entered in the live console.
        self.enterContext(patch.object(admin.history, "audit"))
        server = await asyncio.start_unix_server(lambda r, w: control(self.g, r, w),
                                                 path=state / "control.sock")
        async with server, TestClient(TestServer(application(admin))) as client:
            token = (state / "operator.token").read_text()
            headers = {"Authorization": encode_basic_auth("operator", token),
                       "Origin": str(client.make_url("/").origin())}
            response = await client.post("/action/announce", headers=headers, allow_redirects=False,
                                         data=dict(revision=self.g.revision, radio_ip=self.ip,
                                                   session_id=self.radio.session_id, message="Identify."))
            self.assertEqual(response.status, 303, await response.text())
            packets = self.g.sockets["dv"].packets
            async with asyncio.timeout(10):
                while not any(len(pkt) == 27 and pkt[14] & 64 for pkt, _ in packets):
                    await asyncio.sleep(0.02)
        self.assertTrue(all(peer == self.radio.radio for _, peer in packets))
        slots = [pkt[15:24] for pkt, _ in packets if len(pkt) == 27 and not pkt[14] & 64]
        self.assertGreater(len(set(slots)), 4, "Voice slots should contain encoded speech")
        self.assertFalse(any(p.parse_media_packet(pkt, p.Protocol.DPLUS) for pkt in self.peer.packets))

    async def test_dplus_link_media_shadow_and_unlink(self):
        room = await self.link_to_test_reflector([b"x" * 12])
        self.assertFalse(any(len(k) > 28 for k in self.peer.packets))
        self.g.enrollment["127.0.0.3"] = dict(terminal="N0CALL U", operator="N0CALL")
        self.g.receive("presence", self.reg[:-1] + b"U", ("127.0.0.3", 4444))
        other = self.g.radios["127.0.0.3"]
        other.notifier.cancel()
        self.g.link(other, "REF012 A")
        samples = [bytes(range(i, i + 12)) for i in range(3)]
        self.key(b"/REF012A", samples)
        await self.peer.wait_for_end()
        uplink = [
            p.parse_media_packet(k, p.Protocol.DPLUS) for k in self.peer.packets if len(k) > 28
        ]
        self.assertEqual([v.dv_payload for v in uplink if v.kind == p.MediaKind.VOICE], samples)
        self.assertEqual(uplink[0].header.my_call, "N0CALL")
        self.assertEqual(uplink[0].header.your_call, "CQCQCQ")
        heard = [
            d[15:]
            for d, a in self.g.sockets["dv"].packets
            if a[0] == "127.0.0.3" and len(d) == 27 and not d[14] & 64
        ]
        self.assertEqual(heard, samples)
        self.g.rules = [("N0CALL", None, "mute", 0)]
        baseline = len(uplink)
        self.key(b"HOTSPOT ", samples)
        await asyncio.sleep(0.1)
        self.assertEqual(len([k for k in self.peer.packets if len(k) > 28]), baseline)
        self.key(b"       U")
        self.assertIsNone(self.radio.room)
        self.assertIs(other.room, room)

    async def test_cowboy_switch_waits_for_release_then_repeat_reaches_only_new_module(self):
        self.g.settings["cowboy_linking"] = True
        old = await self.link_to_test_reflector()
        self.g.enrollment["127.0.0.3"] = dict(terminal="N0CALL U", operator="N0CALL")
        self.g.receive("presence", self.reg[:-1] + b"U", ("127.0.0.3", 4444))
        listener = self.g.radios["127.0.0.3"]
        self.g.link(listener, old.name)
        new_peer = Peer()
        sock, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: new_peer, local_addr=("127.0.0.1", 0)
        )
        self.addCleanup(sock.close)
        self.g.doc["private_hosts"]["REF030"] = "127.0.0.1"
        self.enterContext(patch.object(p.ReflectorTarget, "port", property(
            lambda t: (sock if t.name == "REF030" else self.sock).get_extra_info("sockname")[1]
        )))
        route = self.radio.route(b"REF030C ", True)
        self.assertIs(self.radio.room, old)
        # On the radio the repeater lookup can produce CQ in the voice header.
        prefix = self.key_down(b"CQCQCQ  ", route=route)
        payloads = [bytes([i]) * 12 for i in (1, 2, 3)]
        for seq, payload in enumerate(payloads[:2]):
            self.radio.receive_frame(prefix + bytes([seq]) + payload)
        async with asyncio.timeout(2):
            while self.radio.room.state != "linked":
                await asyncio.sleep(0.001)
        self.assertIsNone(self.radio.room.floor)
        self.assertNotIn("cowboy_link", [n[0] for n in self.radio.signals._queue])
        self.radio.receive_frame(prefix + b"\x02" + payloads[2])
        self.radio.receive_frame(prefix + b"\x43" + END)
        self.assertEqual(self.radio.signals._queue[-1][:2], ("cowboy_link", "REF030 C"))
        self.assertFalse(any(p.parse_media_packet(pkt, p.Protocol.DPLUS) for pkt in new_peer.packets))
        self.assertNotIn("cowboy_link", [n[0] for n in listener.signals._queue])
        self.key(b"/REF030C", payloads)
        await new_peer.wait_for_end()
        media = [m for pkt in new_peer.packets if (m := p.parse_media_packet(pkt, p.Protocol.DPLUS))]
        self.assertEqual([m.dv_payload for m in media if m.kind == p.MediaKind.VOICE], payloads)
        self.assertEqual(media[0].header.your_call, "CQCQCQ")
        self.assertEqual(media[0].header.my_call, "N0CALL")
        self.assertTrue(p.header_targets_target(media[0].header, self.radio.room.target))
        self.assertFalse(any(p.parse_media_packet(pkt, p.Protocol.DPLUS) for pkt in self.peer.packets))
        self.assertIs(listener.room, old)
        self.assertNotIn(self.radio, old.members)

    async def test_cowboy_release_before_confirmation_waits_for_success(self):
        self.g.settings["cowboy_linking"] = True
        prefix = self.key_down(b"REF012A ")
        self.radio.receive_frame(prefix + b"\x00" + b"x" * 12)
        self.radio.receive_frame(prefix + b"\x41" + END)
        self.assertNotIn("cowboy_link", [n[0] for n in self.radio.signals._queue])
        async with asyncio.timeout(2):
            while self.radio.room.state != "linked":
                await asyncio.sleep(0.001)
        events = [n[0] for n in self.radio.signals._queue]
        self.assertEqual(events.count("cowboy_link"), 1)
        self.assertNotIn("linked", events)
        self.assertNotIn("explicit_linked", events)
        self.assertIsNone(self.radio.room.floor)
        self.key(b"TALK    ", [b"z" * 12])
        await self.peer.wait_for_end()
        voice = [m.dv_payload for pkt in self.peer.packets
                 if (m := p.parse_media_packet(pkt, p.Protocol.DPLUS)) and m.kind == p.MediaKind.VOICE]
        self.assertEqual(voice, [b"z" * 12])

    async def test_joining_an_already_linked_room_consumes_the_first_ptt(self):
        self.g.settings["cowboy_linking"] = True
        room = await self.link_to_test_reflector()
        self.key(b"       U")
        prefix = self.key_down(b"REF012 A")
        self.assertIs(self.radio.room, room)
        self.assertIsNone(room.floor)
        self.assertNotIn("cowboy_link", [n[0] for n in self.radio.signals._queue])
        self.radio.receive_frame(prefix + b"\x00" + b"x" * 12)
        self.radio.receive_frame(prefix + b"\x41" + END)
        event, target, subscription, queued = self.radio.signals._queue[-1]
        self.assertEqual((event, target), ("cowboy_link", room.name))
        self.assertTrue(self.radio.notice_current(event, subscription, queued))
        self.radio.admin_tune("unlink", "")
        self.assertFalse(self.radio.notice_current(event, subscription, queued))

    async def test_unsuccessful_cowboy_handshake_does_not_announce_success(self):
        self.g.settings["cowboy_linking"] = True
        prefix = self.key_down(b"/REF012A")
        self.radio.room.terminate("failed")
        self.radio.receive_frame(prefix + b"\x40" + END)
        events = [n[0] for n in self.radio.signals._queue]
        self.assertIn("failed", events)
        self.assertNotIn("cowboy_link", events)
        await self.link_to_test_reflector()
        self.assertEqual(self.radio.signals._queue[-1][0], "explicit_linked")

    async def test_disabled_cowboy_linking_requires_explicit_link_for_new_target(self):
        self.g.settings["cowboy_linking"] = False
        self.key(b"/REF012A", [b"x" * 12])
        self.assertIsNone(self.radio.room)
        old = await self.link_to_test_reflector()
        self.key(b"REF012 B", [b"y" * 12])
        self.assertIs(self.radio.room, old)
        self.assertIsNone(old.floor)
        self.assertNotIn("cowboy_link", [n[0] for n in self.radio.signals._queue])
        self.assertFalse(any(p.parse_media_packet(pkt, p.Protocol.DPLUS) for pkt in self.peer.packets))

    async def test_unknown_blocked_and_busy_destinations_preserve_current_room(self):
        self.g.settings["cowboy_linking"] = True
        old = await self.link_to_test_reflector()
        self.g.settings["max_rooms"] = 1
        self.g.enrollment["127.0.0.3"] = dict(terminal="N0CALL U", operator="N0CALL")
        self.g.receive("presence", self.reg[:-1] + b"U", ("127.0.0.3", 4444))
        self.g.link(self.g.radios["127.0.0.3"], old.name)
        self.g.rules = [("REFLECTOR:REF030", None, "block", 0)]
        for destination in (b"REF030C ", b"/REF998A", b"/REF012B"):
            self.key(destination, [b"x" * 12])
            self.assertIs(self.radio.room, old)
            self.assertIsNone(old.floor)
        self.assertTrue({"disabled", "unknown", "busy"} <= {n[0] for n in self.radio.signals._queue})
        self.assertNotIn("cowboy_link", [n[0] for n in self.radio.signals._queue])

    async def test_cached_alias_uses_current_settings_on_each_new_ptt(self):
        await self.link_to_test_reflector()
        rpttx = self.radio.route(b"RPTTX   ", True)
        another = self.radio.route(b"ROOMTX  ", False)
        prefix = self.key_down(b"CQCQCQ  ", route=rpttx)
        self.assertEqual(self.radio.action[0], "voice")
        doc = tomlkit.parse(tomlkit.dumps(self.g.doc))
        doc["station"].update(allow_tx=True, talk_aliases=["roomtx"])
        self.g.apply(tomlkit.dumps(doc), save=True)
        self.assertEqual(self.radio.action[0], "voice")
        self.radio.receive_frame(prefix + b"\x40" + END)
        await asyncio.sleep(0.1)
        for ur, route, action in ((b"RPTTX   ", rpttx, "gateway_cq"),
                                  (b"N0CALL  ", another, "direct"),
                                  (b"ROOMTX  ", another, "voice")):
            prefix = self.key_down(ur, route=route)
            self.assertEqual(self.radio.action[0], action)
            self.radio.receive_frame(prefix + b"\x40" + END)

    async def test_only_explicit_link_success_teaches_talk(self):
        self.key(b"REF012AL", [b"x" * 12])
        premature = self.key_down(b"TALK    ")
        self.radio.receive_frame(premature + b"\x00" + b"y" * 12)
        async with asyncio.timeout(2):
            while self.radio.room.state != "linked":
                await asyncio.sleep(0.001)
        self.radio.receive_frame(premature + b"\x41" + END)
        events = [n[0] for n in self.radio.signals._queue]
        self.assertIn("explicit_linked", events)
        self.assertNotIn("select", events)
        self.g.enrollment["127.0.0.3"] = dict(terminal="N0CALL U", operator="N0CALL")
        self.g.receive("presence", self.reg[:-1] + b"U", ("127.0.0.3", 4444))
        second = self.g.radios["127.0.0.3"]
        count = self.radio.signals.qsize()
        second.command("link", "REF012 A")
        self.assertIs(second.room, self.radio.room)
        self.assertEqual(second.signals._queue[-1][0], "explicit_linked")
        self.assertEqual(self.radio.signals.qsize(), count)
        self.g.settings["shortcut"] = "REF012 A"
        self.key(b"       L")
        event, _, subscription, queued = self.radio.signals._queue[-1]
        self.assertEqual(event, "explicit_linked")
        self.radio.admin_tune("link", "REF012 A")
        self.assertEqual(self.radio.signals._queue[-1][0], "linked")
        self.assertFalse(self.radio.notice_current(event, subscription, queued))
        self.radio.room.change("linked", "restored")
        self.assertEqual(self.radio.signals._queue[-1][0], "restored")
        self.assertIsNone(self.radio.room.floor)
        self.assertFalse(any(p.parse_media_packet(pkt, p.Protocol.DPLUS) for pkt in self.peer.packets))

    def test_explicit_link_display_without_speech_and_exact_spelling(self):
        s = SimpleNamespace(encoder=None, target_words=lambda room: [room])
        frames, text, display, error = render(s, "explicit_linked", "REF012 A", EVENTS)
        self.assertFalse(error)
        self.assertTrue(text.startswith("Linked to REF012 A."))
        self.assertIn("DIRECT INPUT [[ ˈɑːɹ ]] [[ pˈiː ]] [[ tˈiː ]] to TALK", text)
        self.assertIn("the letters [[ tˈiː ]] [[ ˈeɪ ]] [[ ˈɛl ]] [[ kˈeɪ ]]", text)
        self.assertTrue(text.endswith("for the outgoing call sign to transmit on the reflector."))
        raw = b"".join(bytes(x ^ y for x, y in zip(frame[9:], bytes.fromhex("704f93")))
                       for _, frame in frames[1:9])
        self.assertEqual(b"".join(raw[i + 1:i + 6] for i in range(0, 24, 6)), b"Set TO = TALK       ")
        self.assertEqual(display, "Set TO = TALK")

    def test_only_information_has_fifteen_second_limit(self):
        s = SimpleNamespace(
            encoder=True,
            target_words=lambda _: [],
            render=lambda text, target: b"x" * 9 * (900 if text != "Gateway linked." else 65),
        )
        self.assertEqual(len(render(s, "info_linked", "REF012 A", EVENTS)[0]), 65)
        self.assertEqual(len(render(s, "linked", "REF012 A", EVENTS)[0]), 900)
        frames = render(s, "linked", "REF012 A", EVENTS)[0]
        raw = b"".join(
            bytes(x ^ y for x, y in zip(frame[9:], bytes.fromhex("704f93")))
            for _, frame in frames[1:9]
        )
        self.assertEqual(
            b"".join(raw[n + 1 : n + 6] for n in (0, 6, 12, 18)).rstrip(), b"LINKED REF012 A"
        )

    def test_picture_and_text_accounting(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "radio.png"
            Image.new("RGB", (160, 120), "red").save(path)
            pic = prepare_picture(path, "N0CALL", "CQCQCQ", "160x120", 50, "Stretch", 1, "test")
        frames = []
        for payload in iter_fast_data_frames(pic.payload):
            if len(frames) % 21 == 0:
                frames.append((0, FAST_SYNC_DV_PAYLOAD))
            frames.append((len(frames) % 21, payload))
        counts = classify(frames)
        self.assertEqual((counts["pictures"], counts["texts"], counts["text_bytes"]), (1, 1, 4))
        self.assertGreater(counts["picture_bytes"], 0)

    async def test_disabled_tx_blocks_public_and_legacy_private_room(self):
        doc = tomlkit.parse(tomlkit.dumps(self.g.doc))
        private = "172.29.73.2"
        doc["private_tx"] = {"XLXPRV A": private}
        doc["station"]["allow_tx"] = False
        self.g.apply(tomlkit.dumps(doc))
        public_room = await self.link_to_test_reflector()
        self.key(b"CQCQCQ  ", [bytes(12)])
        await asyncio.sleep(0.15)
        self.assertFalse(any(len(k) > 28 for k in self.peer.packets))
        self.assertIs(self.radio.room, public_room)

        # Older settings can contain a private room grant. Exercise the exact
        # host and module that previously bypassed the global switch.
        public_room.detach(self.radio)
        target = p.parse_target("XLXPRV A")
        room = Room(self.g, target, (private, target.port))
        self.g.rooms[room.name] = room
        room.state = "linked"
        room.members.add(self.radio)
        self.radio.room = room
        rf = p.build_rf_header(target, "N0CALL")
        stream = header(b"\0\1", rf[:39])
        self.assertEqual(self.radio.start_talking("N0CALL", stream), "disabled")
        self.assertIsNone(room.floor)

        doc["station"]["allow_tx"] = True
        self.g.apply(tomlkit.dumps(doc))
        self.radio.last_header = stream
        self.assertEqual(self.radio.start_talking("N0CALL", stream), "voice")
        self.assertIs(room.floor["source"], self.radio)
        doc["station"]["allow_tx"] = False
        self.g.apply(tomlkit.dumps(doc))
        self.assertIsNone(room.floor)
        self.assertIs(self.radio.room, room)

    async def test_refresh_rejects_changed_identity_and_expiration_removes_radio(self):
        radio = self.radio
        radio.seen = 1.0
        invalid = self.reg[:16] + b"W1OTHER " + self.reg[24:]
        self.g.receive("presence", invalid, (self.ip, 3210))
        self.assertEqual(radio.seen, 1.0)
        with patch("station.time.monotonic", return_value=2.0):
            self.g.receive("presence", self.reg, (self.ip, 3210))
            self.assertEqual(radio.seen, 2.0)
        with patch("station.time.monotonic", return_value=2.0 + 86400):
            self.g.renew_leases()
        self.assertNotIn(self.ip, self.g.radios)

    async def test_private_endpoint_change_waits_for_existing_subscribers(self):
        name = "XLXPRV A"
        target = p.parse_target(name)
        room = Room(self.g, target, ("172.29.73.3", target.port))
        room.members.add(self.radio)
        self.g.rooms[name] = room
        self.assertEqual(self.g.attach_room(self.radio, target), "busy")
        room.members.clear()
        with patch.object(Room, "attach") as attach:
            self.assertIsNone(self.g.attach_room(self.radio, target))
            attach.assert_called_once_with(self.radio)
        self.assertEqual(self.g.rooms[name].endpoint, ("172.29.73.2", target.port))

    async def test_invalid_config_reload_keeps_working_settings(self):
        revision = self.g.revision
        self.g.config.write_text("[station")
        await self.g.maintenance_step(self.g.reload_config)
        self.assertEqual(self.g.revision, revision)
        self.assertEqual(self.g.last["maintenance_error"]["operation"], "reload_config")
        restored = self.g.last_good.read_text().replace(
            'callsign = "N0CALL"', 'callsign = "W1TEST"'
        )
        self.g.config.write_text(restored)
        await self.g.reload_config()
        self.assertEqual(self.g.settings["callsign"], "W1TEST")

    async def test_remote_media_each_protocol(self):
        for name in ("REF012 A", "XRF757 B", "DCS001 C", "XLX227 B"):
            target = p.parse_target(name)
            room = Room(self.g, target, ("127.0.0.1", 1))
            room.state = "linked"
            self.radio.room = room
            room.members.add(self.radio)
            self.g.sockets["dv"].packets.clear()
            rf = p.build_rf_header(target, "W1TEST", suffix="NET")
            remote_header = p.build_header_packet(target, rf, 5150)
            if remote_header:
                room.receive(remote_header)
            sample = bytes(range(9))
            room.receive(p.build_voice_packet(target, rf, sample, 0, 5150))
            room.receive(p.build_voice_packet(target, rf, None, 1, 5150, end=True))
            async with asyncio.timeout(2):
                while room.floor is not None:
                    await asyncio.sleep(0.01)
            packets = [d for d, addr in self.g.sockets["dv"].packets]
            self.assertEqual(packets[0][42:54], b"W1TEST  NET ", name)
            self.assertEqual(packets[-2][15:24], sample, name)
            self.assertEqual(packets[-1][14] & 64, 64, name)
            self.radio.room = None

    async def test_module_specific_acks(self):
        for name in ("XRF757 B", "DCS001 C", "XLX227 B"):
            target = p.parse_target(name)
            room = Room(self.g, target, ("127.0.0.1", 1))
            prefix = b"N0CALL  B"
            room.receive(prefix + b"ZACK\0")
            self.assertEqual(room.state, "linking")
            room.receive(prefix + target.module.encode() + b"ACK\0")
            self.assertEqual(room.state, "linked")

    async def test_failed_handshake_and_unsolicited_disconnect(self):
        room = await self.link_to_test_reflector()
        room.receive(p.build_unlink_packet(room.target, "N0CALL"))
        self.assertIsNone(self.radio.room)
        self.assertEqual(self.g.counts["dropped"], 1)
        self.assertEqual(self.g.rooms, {})

    async def test_disconnect_and_block_host_across_modules_until_expiry(self):
        await self.link_to_test_reflector()
        disconnect_reflector(self.g, "REF012 A")
        self.assertIsNone(self.radio.room)
        self.g.link(self.radio, "REF012 B")
        self.assertEqual(self.radio.room.name, "REF012 B")
        doc = tomlkit.parse(tomlkit.dumps(self.g.doc))
        update_rule(doc, "block-reflector", dict(host="REF012", hours=1))
        self.g.apply(tomlkit.dumps(doc))
        self.assertFalse(self.g.rooms)
        self.assertIsNone(self.radio.room)
        self.g.link(self.radio, "REF012 C")
        self.assertIsNone(self.radio.room)
        doc["rules"][0]["expires"] = 1
        self.g.apply(tomlkit.dumps(doc))
        self.g.link(self.radio, "REF012 C")
        self.assertEqual(self.radio.room.name, "REF012 C")

    async def test_admin_rule_stops_local_and_upstream_mid_call(self):
        room = await self.link_to_test_reflector()
        rf = p.build_rf_header(room.target, "N0CALL")
        self.assertTrue(room.begin(self.radio, 1, rf))
        self.radio.last_header = header(b"\0\1", rf[:39])
        self.radio.recording = []
        self.radio.voice_meta = ("N0CALL", room.name, 0)
        config = tomlkit.parse(tomlkit.dumps(self.g.doc))
        config["rules"] = [dict(match="127.0.0.2", action="mute", reason="test")]
        self.g.apply(tomlkit.dumps(config))
        self.assertIsNone(room.floor)
