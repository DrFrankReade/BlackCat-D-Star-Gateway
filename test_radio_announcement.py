"""Private console speech on simultaneous terminal sessions and half-duplex PTT."""

import asyncio
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from station import Gateway
from terminal import protocols as p
from terminal.g3 import END
from terminal.radio import Radio, header
from terminal.room import Room
from test_station import Socket


class RadioAnnouncementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.socket = Socket()
        self.gateway = Mock(advertise="127.0.0.1", sockets={"dv": self.socket},
                            settings={"stream_gap": 1, "tx_limit": 180})
        self.gateway.speech = SimpleNamespace(encoder=True, sender=b"GATEWAY ",
                                             settings={"turnaround_ms": 0})
        self.frames = [(i, bytes([i + 1]) * 12) for i in range(5)]
        self.gateway.render_announcement = AsyncMock(return_value=self.frames)
        reg = bytes(8) + b"N0CALL  N0CALL  N0CALL A"
        self.radios = [Radio(self.gateway, "127.0.0.2", reg[:-1] + suffix) for suffix in (b"A", b"B")]
        self.radio, self.other = self.radios
        for port, radio in enumerate(self.radios, 50000):
            radio.notifier.cancel()
            radio.radio = ("127.0.0.2", port)
        self.room = Room(self.gateway, p.parse_target("REF030 C"), ("127.0.0.1", 20001))
        self.room.state = "linked"
        self.room.send = Mock()
        self.room.members.update(self.radios)
        for radio in self.radios:
            radio.room = self.room

    async def asyncTearDown(self):
        self.room.finish()
        self.room.members.clear()
        for radio in self.radios:
            radio.room = None
            radio.leave()

    async def wait_for(self, predicate):
        async with asyncio.timeout(2):
            while not predicate():
                await asyncio.sleep(0.005)

    def datagrams(self, peer):
        return [packet for packet, recipient in self.socket.packets if recipient == peer]

    def warning_headers(self):
        return [packet for packet in self.datagrams(self.radio.radio)
                if len(packet) == 56 and packet[50:54] == b"ADMN"]

    def begin_remote_call(self):
        wire = p.build_rf_header(self.room.target, "N0CALL", local_module="B")
        self.assertTrue(self.room.begin(None, 101, wire))
        self.room.clock.cancel()  # Advance the fixture one reflector slot at a time.
        floor = self.room.floor
        self.assertTrue(self.room.open_media(floor, b"x" * 12))
        self.room.forward(0, b"x" * 12, False)
        floor.update(slot=1, count=1)
        return floor

    def key_echo(self, stream):
        ur = b"       E"
        route = self.radio.route(ur, False)
        fields = bytes(3) + route + route[:7] + b"G" + ur + b"N0CALL  TEST"
        packet = header(stream.to_bytes(2, "big"), fields)
        self.radio.receive("dv", packet, self.radio.radio)
        self.assertEqual(self.radio.header, packet)
        prefix = packet[:4] + b"\x20" + packet[5:14]
        self.radio.receive("dv", prefix + b"\x00" + b"x" * 12, self.radio.radio)
        return prefix + b"\x41" + END

    async def test_preempts_only_selected_listener_and_keeps_both_linked(self):
        floor = self.begin_remote_call()
        self.radio.queue_announcement("Identify, please.")
        job = self.radio.announcement.task
        await self.wait_for(self.warning_headers)
        self.room.forward(1, b"y" * 12, False)
        await asyncio.wait_for(job, 2)
        self.room.forward(2, b"z" * 12, False)
        floor["slot"] = 3
        self.room.finish()
        first = self.datagrams(self.radio.radio)
        second = self.datagrams(self.other.radio)
        self.assertEqual(first[6][14:], b"\x41" + END)
        self.assertEqual(first[7][50:54], b"ADMN")
        self.assertEqual([d[15:] for d in first[12:-1]], [data for _, data in self.frames])
        self.assertEqual(first[-1][14:], b"\x45" + END)
        self.assertEqual([d[15:] for d in second[5:]], [b"x" * 12, b"y" * 12, b"z" * 12, END])
        self.assertEqual(self.room.members, set(self.radios))
        self.room.send.assert_not_called()
        self.assertEqual(self.begin_remote_call()["subscribers"], set(self.radios))

    async def test_keyed_radio_gets_whole_warning_after_release_and_rekey(self):
        release = self.key_echo(123)
        self.gateway.speech.settings["turnaround_ms"] = 30
        self.radio.queue_announcement("Test message")
        job = self.radio.announcement.task
        await self.wait_for(lambda: self.radio.announcement_ready)
        with self.assertRaisesRegex(ValueError, "pending"):
            self.radio.queue_announcement("Another message")
        self.assertFalse(self.socket.packets)
        self.radio.receive("dv", release, self.radio.radio)
        self.assertFalse(self.warning_headers())
        await self.wait_for(self.warning_headers)
        release = self.key_echo(124)
        first = self.datagrams(self.radio.radio)
        self.assertEqual(first[-1][12:14], first[0][12:14])
        self.assertTrue(first[-1][14] & 64)
        self.assertFalse(self.datagrams(self.other.radio))
        self.radio.receive("dv", release, self.radio.radio)
        await asyncio.wait_for(job, 2)
        second = self.datagrams(self.radio.radio)[len(first):]
        self.assertEqual(second[0][50:54], b"ADMN")
        self.assertEqual([p[15:] for p in second[5:-1]], [data for _, data in self.frames])
        self.assertEqual(second[-1][14:], b"\x45" + END)
        self.assertEqual(self.gateway.render_announcement.await_count, 1)

    async def test_private_playback_ends_before_warning_starts(self):
        self.radio.playback = asyncio.create_task(self.radio.play(
            self.radio.private_header(), self.frames, 5, b"GATEWAY ", b"INFO", "speech"))
        await self.wait_for(lambda: len(self.socket.packets) >= 6)
        self.radio.queue_announcement("Interrupt")
        await asyncio.wait_for(self.radio.announcement.task, 2)
        packets = self.datagrams(self.radio.radio)
        first_warning = next(i for i, d in enumerate(packets) if d[50:54] == b"ADMN")
        end = packets[first_warning - 1]
        self.assertEqual(end[12:14], packets[0][12:14])
        self.assertEqual(end[14:], bytes([64 + first_warning - 6]) + END)
        self.assertFalse(self.datagrams(self.other.radio))

    async def test_public_voice_path_must_be_verified_even_after_synthesis(self):
        radio = self.radio
        radio.public_session = True
        with self.assertRaisesRegex(ValueError, "verify"):
            radio.queue_announcement("On an unverified route")
        radio.public_confirmed = True
        candidate = ("127.0.0.3", 56789)
        proof = SimpleNamespace(peer=candidate, expires=time.monotonic() + 30)
        radio.proof = proof
        with self.assertRaisesRegex(ValueError, "verify"):
            radio.queue_announcement("On a changing route")
        radio.proof = None
        render = asyncio.Event()

        async def await_render(text):
            await render.wait()
            return self.frames

        self.gateway.render_announcement.side_effect = await_render
        radio.queue_announcement("On the verified route")
        job = radio.announcement.task
        original = radio.radio
        radio.proof = proof
        render.set()
        floor = self.begin_remote_call()
        await asyncio.sleep(0.075)
        self.assertIs(radio.down, floor)
        self.assertFalse(radio.announcement_ready)
        self.assertFalse(self.datagrams(candidate))
        self.room.finish()
        radio.proof = None
        radio.radio = candidate  # Session established its new verified port.
        radio.edge = Mock()
        await asyncio.wait_for(job, 2)
        self.assertTrue(self.warning_headers())
        self.assertFalse(any(d[50:54] == b"ADMN" for d in self.datagrams(original)))

    async def test_failure_expiry_and_disconnect_release_priority(self):
        self.gateway.speech.encoder = None
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.radio.queue_announcement("Hello")
        self.gateway.speech.encoder = True
        self.gateway.render_announcement.side_effect = ValueError("codec failed")
        floor = self.begin_remote_call()
        self.radio.queue_announcement("Warning")
        await self.radio.announcement.task
        self.assertIs(self.radio.down, floor)
        self.assertIsNone(self.radio.announcement)
        self.gateway.event.assert_any_call("admin_announcement_error", radio=self.radio.radio[0],
                                           terminal=self.radio.terminal, error="codec failed")
        self.gateway.render_announcement.side_effect = None
        self.key_echo(128)
        with patch("terminal.announcement.ANNOUNCEMENT_TIMEOUT", 0.03):
            self.radio.queue_announcement("Too late")
            await self.radio.announcement.task
        self.assertIsNone(self.radio.announcement)
        self.gateway.event.assert_any_call("admin_announcement_expired", radio=self.radio.radio[0],
                                           terminal=self.radio.terminal)
        self.radio.queue_announcement("At disconnect")
        job = self.radio.announcement.task
        await self.wait_for(lambda: self.radio.announcement_ready)
        self.radio.room = None
        self.radio.leave()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assertFalse(self.warning_headers())

    async def test_rendering_is_off_loop_and_literal(self):
        main_thread = threading.get_ident()
        text = "-x {target}."

        def synth(phrase, room):
            self.assertNotEqual(threading.get_ident(), main_thread)
            self.assertEqual((phrase, room), (text, ""))
            return b"a" * 9

        self.gateway.synthesis = asyncio.Semaphore(1)
        self.gateway.speech.render = synth
        frames = await Gateway.render_announcement(self.gateway, text)
        self.assertEqual(frames[0], (0, b"a" * 9 + p.SLOW_DATA_SYNC))
        self.assertEqual(len(frames), 42)

    async def test_timeout_and_disconnect_end_active_audio_on_its_original_port(self):
        self.gateway.render_announcement.return_value = [(i % 21, b"x" * 12) for i in range(50)]
        for reason in ("deadline", "disconnect"):
            with self.subTest(reason=reason):
                self.socket.packets.clear()
                original = self.radio.radio
                with patch("terminal.announcement.ANNOUNCEMENT_TIMEOUT", 0.15):
                    self.radio.queue_announcement("Long enough to interrupt")
                    job = self.radio.announcement.task
                    await self.wait_for(self.warning_headers)
                    # Even if the session now points elsewhere, terminate the
                    # stream on the same UDP port that received its header.
                    self.radio.radio = (original[0], original[1] + 10)
                    if reason == "disconnect":
                        self.radio.room = None
                        self.radio.leave()
                        with self.assertRaises(asyncio.CancelledError):
                            await job
                    else:
                        await asyncio.wait_for(job, 2)
                packets = self.datagrams(original)
                ends = [d for d in packets if len(d) == 27 and d[14] & 64]
                self.assertEqual(len(ends), 1)
                self.assertEqual(ends[0][12:14], packets[0][12:14])
                self.assertEqual(ends[0][15:], END)
                self.assertEqual(ends[0], packets[-1])
                self.assertFalse(self.datagrams(self.radio.radio))
