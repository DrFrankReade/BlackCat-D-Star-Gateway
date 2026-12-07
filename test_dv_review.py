"""Radio and reflector ingress checks against constructed D-STAR datagrams."""

import asyncio
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from terminal import protocols as p
from terminal.g3 import END
from terminal.radio import Radio, destination_action, header
from terminal.room import Room


class DestinationTests(unittest.TestCase):
    def test_slash_compact_and_repeater_input_select_the_same_module(self):
        for host in ("REF030", "XRF001", "DCS021", "XLXPRV"):
            for module in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                target = host + " " + module
                compact = host + module
                for field, rpt in (("/" + compact, False), (compact + " ", False),
                                   (target, True), (compact + "A", True), (compact + "B", True)):
                    with self.subTest(field=field, rpt=rpt):
                        self.assertEqual(destination_action(field, rpt), ("select", target))
                for rpt in (True, False):
                    self.assertEqual(destination_action(compact + "L", rpt), ("link", target))
                self.assertEqual(destination_action(compact + "A", False)[0], "direct")

    def test_eight_character_destinations(self):
        cases = [
            ("/XLXPRVA", True, "select", "XLXPRV A"),
            ("REF012 A", True, "select", "REF012 A"),
            ("REF012A ", False, "select", "REF012 A"),
            ("REF012L ", False, "select", "REF012 L"),
            ("REF012LL", False, "link", "REF012 L"),
            ("TALK    ", False, "talk", ""),
            ("TALK    ", True, "talk", ""),
            ("REF012AL", False, "link", "REF012 A"),
            ("NICE J B", True, "gateway_cq", ""),
            ("NICE J B", False, "direct", ""),
            ("       E", False, "echo", ""),
            ("       I", False, "info", ""),
            ("       L", False, "shortcut", ""),
            ("       U", False, "unlink", ""),
            ("CQCQCQ  ", False, "talk", ""),
            ("/UNKNOWN", True, "unknown", ""),
        ]
        for field, repeater, action, room in cases:
            with self.subTest(field=field, repeater=repeater):
                self.assertEqual(destination_action(field, repeater), (action, room))


class RadioIngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = Mock(advertise="127.0.0.1", settings={"stream_gap": 1, "tx_limit": 60})
        self.gateway.allowed_my.return_value = True
        self.radio = Radio(self.gateway, "127.0.0.2", bytes(8) + b"N0CALL  N0CALL  N0CALL T")
        self.radio.notifier.cancel()
        self.peer = self.radio.radio
        self.radio.seen = 0
        ur = b"CQCQCQ  "
        route = self.radio.route(ur, False)
        self.fields = bytes(3) + route + route[:7] + b"G" + ur + b"N0CALL  TEST"

    async def asyncTearDown(self):
        self.radio.leave()

    async def test_automatic_reply_cannot_transmit_or_retune_to_a_cached_destination(self):
        for ur in (b"TALK    ", b"REF012A "):
            route = self.radio.route(ur, False)
            fields = b"\x06\0\0" + route + route[:7] + b"G" + ur + b"N0CALL  9700"
            self.radio.receive_header(header(b"\0\x01", fields), self.peer)
            self.assertIsNone(self.radio.header)
        self.gateway.link.assert_not_called()

    async def test_welcome_and_session_start_greeting_only_reach_this_radio(self):
        self.gateway.speech.settings = {"turnaround_ms": 0}
        self.gateway.speech.sender = b"N0CALL  "
        self.gateway.render_notice = AsyncMock(return_value=([(0, bytes(12))], "Voice", "TEXT", ""))
        self.gateway.sockets = self.radio.sockets = {"dv": Mock()}
        self.radio.notify("welcome")
        await self.radio.announce(*self.radio.signals.get_nowait())
        self.radio.notify("connected")
        self.radio.room = SimpleNamespace(state="linking")
        try:
            await self.radio.announce(*self.radio.signals.get_nowait())
        finally:
            self.radio.room = None
        datagrams = self.radio.sockets["dv"].sendto.call_args_list
        self.assertEqual(len(datagrams), 14)
        self.assertTrue(all(call.args[1] == self.peer for call in datagrams))
        self.assertEqual(
            [call.args[0] for call in self.gateway.render_notice.await_args_list],
            ["welcome", "connected"],
        )

    async def test_stale_announcements_are_discarded_before_and_after_rendering(self):
        self.gateway.speech.settings = {"turnaround_ms": 0}
        current = SimpleNamespace(state="linked")
        previous = SimpleNamespace(state="linked")
        self.radio.room = current
        self.radio.play = AsyncMock()
        try:
            now = time.monotonic()
            for event, subscription, queued in (
                ("linked", previous, now),
                ("linking", current, now),
                ("linked", current, now - 31),
            ):
                await self.radio.announce(event, "XLXPRV A", subscription, queued)
            self.gateway.render_notice.assert_not_called()

            async def render(*args):
                self.radio.room = previous
                return [], "Linked", "LINKED", ""

            self.gateway.render_notice = render
            await self.radio.announce("linked", "XLXPRV A", current, now)
            self.radio.play.assert_not_awaited()
        finally:
            self.radio.room = None

    async def test_notifier_survives_render_failure_and_preempted_playback(self):
        self.gateway.speech.settings = {"turnaround_ms": 0}
        self.gateway.render_notice = AsyncMock(
            side_effect=[
                ValueError("bad notice"),
                ([(0, bytes(12))], "Voice", "TEXT", ""),
                ([(0, bytes(12))], "Voice", "TEXT", ""),
            ]
        )
        started = asyncio.Event()
        resumed = asyncio.Event()

        async def play(*args):
            if started.is_set():
                resumed.set()
            started.set()
            await asyncio.Future()

        self.radio.play = play
        self.radio.notifier = asyncio.create_task(self.radio.notices())
        self.radio.notify("welcome")
        self.radio.notify("info_idle")
        await asyncio.wait_for(started.wait(), 1)
        self.gateway.event.assert_any_call(
            "announcement_error", radio=self.peer[0], error="bad notice"
        )
        self.radio.playback.cancel()
        self.radio.notify("info_idle")
        await asyncio.wait_for(resumed.wait(), 1)
        self.radio.notifier.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.radio.notifier

    async def test_rejected_headers_do_not_claim_stream_or_refresh_lease(self):
        valid = header(b"\x12\x34", self.fields)
        for invalid in (
            b"",
            bytes(27),
            valid[:-1],
            header(bytes(2), self.fields),
            valid[:14] + b"\0" + valid[15:],
            valid[:-2] + bytes(2),
            header(b"\x12\x34", self.fields[:-1] + b"\xff"),
        ):
            with self.subTest(invalid=invalid):
                self.radio.receive("dv", invalid, self.peer)
                self.assertIsNone(self.radio.header)
                self.assertEqual(self.radio.seen, 0)
        self.radio.receive("dv", valid, self.peer)
        self.assertEqual(self.radio.header, valid)
        self.assertGreater(self.radio.seen, 0)

    async def test_only_valid_frames_from_active_stream_can_end_ptt(self):
        valid = header(b"\x12\x34", self.fields)
        self.radio.receive("dv", valid, self.peer)
        # Guard against accepting mismatched stream IDs or reserved sequence bits.
        prefix = valid[:4] + b"\x20" + valid[5:12]
        seen = self.radio.seen
        for suffix in (b"\x34\x12\x40", b"\x12\x34\xd0", b"\x12\x34\x55"):
            self.radio.receive("dv", prefix + suffix + END, self.peer)
            self.assertEqual(self.radio.header, valid)
            self.assertEqual(self.radio.seen, seen)
        self.radio.receive("dv", prefix + b"\x12\x34\x40" + END, self.peer)
        self.assertIsNone(self.radio.header)
        self.radio.receive("dv", valid, self.peer)
        self.assertIsNone(self.radio.header)


class ReflectorPacketTests(unittest.TestCase):
    def test_dplus_login_and_connection_replies(self):
        login = p.build_login_packet("N0TEST")
        packet = p.parse_control_packet(login, p.Protocol.DPLUS)
        self.assertEqual((packet.kind, packet.local_callsign), (p.ControlKind.LOGIN, "N0TEST"))
        for suffix, kind in ((b"OKRW", p.ControlKind.ACK), (b"BUSY", p.ControlKind.NAK)):
            packet = p.parse_control_packet(b"\x08\xc0\x04\x00" + suffix, p.Protocol.DPLUS)
            self.assertEqual((packet.kind, packet.reply), (kind, suffix.decode()))
        self.assertIsNone(p.parse_control_packet(login[:-1] + b"X", p.Protocol.DPLUS))

    def test_dextra_link_unlink_and_dongle_poll(self):
        link = p.build_link_packet("XRF012 A", "N0TEST", local_module="C")
        unlink = p.build_unlink_packet("XRF012 A", "N0TEST", local_module="C")
        for wire, kind, module in ((link, p.ControlKind.LINK, "A"), (unlink, p.ControlKind.UNLINK, None)):
            packet = p.parse_control_packet(wire, p.Protocol.DEXTRA)
            self.assertEqual((packet.kind, packet.local_callsign, packet.local_module), (kind, "N0TEST", "C"))
            self.assertEqual(packet.reflector_module, module)
        poll = p.parse_control_packet(b"N0TEST  \x01", p.Protocol.DEXTRA)
        self.assertEqual((poll.kind, poll.local_callsign, poll.dongle), (p.ControlKind.POLL, "N0TEST", True))
        self.assertIsNone(p.parse_control_packet(link[:-1] + b"X", p.Protocol.DEXTRA))

    def test_dsvt_media_keeps_the_original_transport_and_end_markers(self):
        payload = bytes(range(12))
        body = b"DSVT" + bytes.fromhex("20 00 00 00 20 00 02 01 34 12 14") + payload
        for prefix, trailer, protocol, end in (
            (b"", b"", p.Protocol.DEXTRA, False),
            (b"\x1d\x80", b"", p.Protocol.DPLUS, False),
            (b"\x20\x80", b"", p.Protocol.DPLUS, True),
            (b"\x1d\x80", bytes(3), p.Protocol.DPLUS, False),
            (b"\x20\x80", bytes(3), p.Protocol.DPLUS, True),
        ):
            with self.subTest(prefix=prefix, trailer=trailer):
                wire = prefix + body + trailer
                packet = p.parse_media_packet(wire)
                self.assertEqual((packet.protocol, packet.stream_id, packet.sequence), (protocol, 0x1234, 20))
                self.assertEqual((packet.raw, packet.dv_payload, packet.end), (wire, payload, end))
                self.assertIsNone(p.parse_media_packet(prefix + body[:14] + b"\x15" + payload + trailer))
                self.assertIsNone(p.parse_media_packet(prefix + body[:12] + bytes(2) + body[14:] + trailer))

    def test_dcs_connection_identifies_xlx_and_preserves_its_remote_module(self):
        link = p.build_link_packet("XLX227 B", "N0TEST", local_module="C", client_description="terminal")
        unlink = p.build_unlink_packet("XLX227 B", "N0TEST", local_module="C")
        for wire, kind, module in ((link, p.ControlKind.LINK, "B"), (unlink, p.ControlKind.UNLINK, None)):
            packet = p.parse_control_packet(wire, p.Protocol.DCS)
            self.assertEqual((packet.kind, packet.local_callsign, packet.local_module), (kind, "N0TEST", "C"))
            self.assertEqual((packet.reflector, packet.reflector_module), ("DCS227", module))
        self.assertEqual(p.parse_control_packet(link, p.Protocol.DCS).client_description, "terminal")
        for wire in (link[:9] + b" " + link[10:], unlink[:9] + b"B" + unlink[10:],
                     link[:19] + b"\xff" + link[20:]):
            self.assertIsNone(p.parse_control_packet(wire, p.Protocol.DCS))


class TargetStreamFilterTests(unittest.TestCase):
    def test_header_selection_and_end_release_the_stream_id(self):
        target = p.parse_target("REF012 A")
        tracker = p.TargetStreamFilter(target)
        stream = 0x1234
        voice = p.MediaPacket(target.protocol, p.MediaKind.VOICE, stream, b"")
        end = replace(voice, kind=p.MediaKind.END)
        matched = p.parse_rf_header(p.build_rf_header(target, "N0CALL"))
        other = p.parse_rf_header(p.build_rf_header("REF012 B", "N0CALL"))
        self.assertFalse(tracker.accept(voice))
        self.assertTrue(tracker.admit_stream(stream))
        self.assertTrue(tracker.accept(voice))
        self.assertFalse(tracker.accept(replace(end, protocol=p.Protocol.DCS)))
        self.assertEqual(tracker.accepted_streams, {stream})
        self.assertFalse(tracker.accept(replace(voice, header=other)))
        self.assertFalse(tracker.admit_stream(stream))
        self.assertFalse(tracker.accept(end))
        self.assertTrue(tracker.admit_stream(stream))
        self.assertTrue(tracker.accept(replace(voice, header=matched)))
        self.assertTrue(tracker.accept(end))
        self.assertEqual(tracker.accepted_streams, set())
        self.assertFalse(tracker.accept(voice))
        self.assertFalse(tracker.accept(replace(end, header=other)))
        self.assertTrue(tracker.admit_stream(stream))
        self.assertFalse(tracker.accept(replace(voice, header=other, stream_id=stream + 1)))
        tracker.reset()
        self.assertFalse(tracker.accept(voice))
        self.assertTrue(tracker.admit_stream(stream + 1))

    def test_station_routed_headers_follow_transport_conventions(self):
        for name, allowed in (("REF012 A", True), ("XRF012 A", True), ("XLX012 A", False)):
            with self.subTest(target=name):
                target = p.parse_target(name)
                tracker = p.TargetStreamFilter(target)
                # Some DPlus and DExtra peers put a station identity in RPT2.
                raw = bytearray(p.build_rf_header(target, "N0CALL"))
                raw[3:19] = b"W1TEST CN0CALL B"
                raw[39:] = p.dstar_crc(raw[:39]).to_bytes(2, "little")
                packet = p.MediaPacket(
                    target.protocol, p.MediaKind.HEADER, 10, b"", header=p.parse_rf_header(raw)
                )
                self.assertEqual(tracker.accept(packet), allowed)
                self.assertEqual(tracker.admit_stream(10), allowed)


class ReflectorIngressTests(unittest.IsolatedAsyncioTestCase):
    async def test_dcs_repeated_header_must_keep_on_air_identity(self):
        g = SimpleNamespace(settings={"callsign": "N0CALL", "module": "B"})
        target = p.parse_target("XLXPRV A")
        room = Room(g, target, ("127.0.0.1", 30051))
        room.state = "linked"

        async def finish():
            room.finish()

        self.addAsyncCleanup(finish)

        def frame(callsign, sequence, end=False):
            return p.build_voice_packet(
                target, p.build_rf_header(target, callsign), bytes(9), sequence, 123, end=end
            )

        room.receive(frame("N0CALL", 0, end=True))
        damaged = bytearray(frame("N0CALL", 0))
        damaged[31] = 0
        room.receive(bytes(damaged))
        self.assertIsNone(room.floor)
        room.receive(frame("N0CALL", 0))
        room.receive(frame("W1TEST", 1))
        self.assertEqual(list(room.floor["queue"]), [0])
        room.receive(frame("N0CALL", 1))
        self.assertEqual(list(room.floor["queue"]), [0, 1])
