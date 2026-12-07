"""Verify public greetings on the first confirmed DV exchange."""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, Mock

from terminal.g3 import END
from terminal.radio import Radio, header


class PublicWelcomeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.gateway = Mock(settings={"startup": "", "stream_gap": 1, "tx_limit": 60})
        self.gateway.allowed_my.return_value = True
        self.gateway.speech.settings = {"turnaround_ms": 0}
        self.gateway.render_notice = AsyncMock(return_value=([(0, bytes(12))], "Voice", "TEXT", ""))
        edge = Mock(advertise="198.51.100.10")
        identity = bytes(8) + b"N0TEST BN0TEST  N0TEST T"
        self.radio = Radio(self.gateway, "208.67.222.222", identity, edge=edge, public_session=True)
        self.radio.notifier.cancel()
        self.peer = ("208.67.222.222", 43001)
        self.stream = 0

    async def asyncTearDown(self):
        self.radio.leave()

    def key_up(self, ur):
        self.stream += 1
        route = self.radio.route(ur, False)
        fields = bytes(3) + route + route[:7] + b"G" + ur + b"N0TEST  TEST"
        packet = header(self.stream.to_bytes(2, "big"), fields)
        self.radio.receive("dv", packet, self.peer)
        return packet[:4] + b"\x20" + packet[5:14]

    def unkey(self, prefix):
        self.radio.receive("dv", prefix + b"\x40" + END, self.peer)

    def queued(self):
        return [self.radio.signals.get_nowait()[0] for _ in range(self.radio.signals.qsize())]

    async def test_first_cq_queues_full_welcome_once_on_unkey(self):
        prefix = self.key_up(b"CQCQCQ  ")
        self.assertEqual(self.radio.radio, self.peer)
        self.assertEqual(self.queued(), [])
        self.unkey(prefix)
        self.assertEqual(self.queued(), ["welcome"])
        self.unkey(self.key_up(b"CQCQCQ  "))
        self.assertEqual(self.queued(), ["idle"])

    async def test_first_info_precedes_full_greeting(self):
        self.unkey(self.key_up(b"       I"))
        self.assertEqual(self.queued(), ["info_idle", "welcome"])

    async def test_first_link_uses_short_greeting(self):
        self.gateway.settings["cowboy_linking"] = True
        self.unkey(self.key_up(b"/REF030C"))
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertEqual(self.queued(), ["connected"])

    async def test_first_addressed_ptt_with_cowboy_linking_off_only_greets(self):
        self.unkey(self.key_up(b"/REF030C"))
        self.gateway.link.assert_not_called()
        self.assertEqual(self.queued(), ["welcome"])

    async def test_first_echo_finishes_before_greeting(self):
        order = []

        async def echo(*args):
            order.append("echo")

        async def play(*args):
            order.append("greeting")

        self.radio.echo = echo
        self.radio.play = play
        prefix = self.key_up(b"       E")
        self.radio.receive("dv", prefix + bytes(13), self.peer)
        self.unkey(prefix)
        await self.radio.announce(*self.radio.signals.get_nowait())
        self.assertEqual(order, ["echo", "greeting"])

    async def test_preempted_greeting_can_retry_once_with_original_deadline(self):
        self.unkey(self.key_up(b"CQCQCQ  "))
        notice = self.radio.signals.get_nowait()
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.Future()

        self.radio.play = hold
        for attempt in range(2):
            started.clear()
            announcement = asyncio.create_task(self.radio.announce(*notice))
            await asyncio.wait_for(started.wait(), 1)
            self.radio.playback.cancel()
            await announcement
            if attempt == 0:
                self.assertEqual(self.radio.signals.get_nowait(), notice)
        self.assertTrue(self.radio.signals.empty())
        self.assertLessEqual(notice[3], time.monotonic())
