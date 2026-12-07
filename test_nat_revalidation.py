"""A public radio can recover from a stale NAT mapping through a new route lookup."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from terminal.edge import PRESENCE
from terminal.radio import DV_PORT_IDLE_SECONDS, REVALIDATION_SECONDS, Radio, header


class NatRevalidationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.old = ("208.67.222.222", 43401)
        self.new = ("208.67.222.222", 50001)
        self.edge = SimpleNamespace(advertise="198.51.100.10", sockets={"route": Mock()})
        gateway = SimpleNamespace(
            settings={"startup": "", "tx_limit": 60, "stream_gap": 1},
            event=Mock(),
            record=Mock(),
            allowed_my=lambda radio, call: call == radio.owner,
        )
        registration = PRESENCE + b"N0TEST BN0TEST  N0TEST T"
        self.radio = Radio(gateway, self.old[0], registration, edge=self.edge, public_session=True)
        self.radio.notifier.cancel()

    async def asyncTearDown(self):
        self.radio.leave()

    def lookup(self):
        self.radio.receive("route", PRESENCE + b"       E", (self.old[0], 40001))
        packet = self.edge.sockets["route"].sendto.call_args.args[0]
        return packet[24:32]

    def key(self, route, peer, stream=1, owner=b"N0TEST  ", corrupt=False):
        fields = bytes(3) + route + route[:7] + b"G" + b"       E" + owner + b"TEST"
        packet = header(stream.to_bytes(2, "big"), fields)
        if corrupt:
            packet = packet[:-1] + bytes([packet[-1] ^ 1])
        self.radio.receive("dv", packet, peer)
        return packet

    def finish(self, packet, peer):
        end = packet[:4] + b"\x20" + packet[5:14] + b"\x40" + bytes(12)
        self.radio.receive("dv", end, peer)

    async def test_same_port_cache_and_stale_port_recovery(self):
        original = self.lookup()
        self.finish(self.key(original, self.old), self.old)
        self.radio.last_dv -= DV_PORT_IDLE_SECONDS + 1
        self.key(original, self.new, 2)
        self.assertIsNone(self.radio.header)
        fresh = self.lookup()
        self.assertNotEqual(original, fresh)
        self.key(fresh, self.new, 3, owner=b"W1OTHER ")
        self.key(fresh, self.new, 3, corrupt=True)
        self.assertEqual(self.radio.radio, self.old)
        valid = self.key(fresh, self.new, 3)
        self.assertEqual(self.radio.radio, self.new)
        self.assertEqual(self.radio.action[0], "echo")
        self.finish(valid, self.old)
        self.assertIsNotNone(self.radio.header)
        self.finish(valid, self.new)
        self.radio.last_dv -= DV_PORT_IDLE_SECONDS + 1
        self.key(fresh, self.old, 4)
        self.assertIsNone(self.radio.header)
        self.key(original, self.new, 5)
        self.assertEqual(self.radio.action[0], "echo")

    async def test_recent_activity_and_expired_or_superseded_proofs(self):
        original = self.lookup()
        self.finish(self.key(original, self.old), self.old)
        self.key(self.lookup(), self.new, 2)
        self.assertEqual(self.radio.radio, self.old)
        self.radio.last_dv -= DV_PORT_IDLE_SECONDS + 1
        first, second = self.lookup(), self.lookup()
        self.key(first, self.new, 3)
        self.assertIsNone(self.radio.header)
        route, expires = self.radio.rebind_challenge
        self.radio.rebind_challenge = route, expires - REVALIDATION_SECONDS
        self.key(second, self.new, 4)
        self.assertEqual(self.radio.radio, self.old)
