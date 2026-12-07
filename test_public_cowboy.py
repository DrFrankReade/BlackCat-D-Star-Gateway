"""Drive a first IC-9700 repeater lookup and PTT through the public station."""

import unittest
from unittest.mock import patch

from terminal.edge import REPEATER_QUERY
from terminal.g3 import END
from terminal.radio import header
from terminal.room import Room
from test_public_access import PUBLIC_IP, PublicAccessFixture


class PublicCowboyTests(PublicAccessFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.g.settings.update(cowboy_linking=True, allow_tx=True)
        self.g.doc["private_hosts"]["REF012"] = "10.1.1.10"
        # Drive the upstream handshake directly, without a network connection.
        self.enterContext(patch.object(Room, "run"))
        self.reg()
        self.radio = self.g.radios[PUBLIC_IP]
        self.radio.notifier.cancel()

    def repeater_lookup(self, field):
        self.g.receive("route", REPEATER_QUERY + field, (PUBLIC_IP, 34567), edge=self.edge)
        response, _ = self.edge.sockets["route"].sent[-1]
        self.assertEqual(response[3], 0)
        self.assertEqual(response[24:32], field)
        gateway = response[16:24]
        self.assertRegex(gateway, rb"^[A-Z2-7]{7}G$")
        return gateway

    def key_repeater(self, stream, target, gateway, ur=b"CQCQCQ  "):
        fields = bytes(3) + target + gateway + ur + b"N0TEST  9700"
        self.g.receive("dv", header(stream, fields), (PUBLIC_IP, 40000), edge=self.edge)

    def frame(self, stream, sequence, payload):
        packet = bytes.fromhex("445356542000000020000102") + stream + bytes([sequence]) + payload
        self.g.receive("dv", packet, (PUBLIC_IP, 40000), edge=self.edge)

    async def test_first_named_ptt_links_once_and_cached_repeat_carries_voice(self):
        target = b"REF012 A"
        gateway = self.repeater_lookup(target)
        self.assertIsNone(self.radio.room)
        self.assertFalse(self.radio.public_confirmed)
        first, repeat = b"\x01\x01", b"\x01\x02"
        self.key_repeater(first, target, gateway)
        self.assertTrue(self.radio.public_confirmed)
        room = self.radio.room
        self.assertEqual((room.name, room.state), ("REF012 A", "linking"))
        self.frame(first, 0, b"a" * 12)
        room.change("linked", "linked")
        self.frame(first, 1, b"b" * 12)
        self.assertIsNone(room.floor)
        self.assertNotIn("cowboy_link", [e[0] for e in self.radio.signals._queue])
        self.frame(first, 0x42, END)
        self.assertEqual([e[0] for e in self.radio.signals._queue].count("cowboy_link"), 1)

        # The radio retains its RPT answer across PTTs, even if the station's
        # global lookup cache has already evicted this particular reply.
        self.g.ingress.lookups.clear()
        self.key_repeater(repeat, target, gateway, b"/REF012A")
        self.assertIs(room.floor["source"], self.radio)
        self.frame(repeat, 0, b"r" * 12)
        self.assertEqual(room.floor["queue"][0], (b"r" * 12, False))
        self.frame(repeat, 0x41, END)

    async def test_repeater_lookup_pairs_the_named_module_with_its_gateway(self):
        first, second = b"REF012 A", b"REF012 B"
        first_gateway = self.repeater_lookup(first)
        second_gateway = self.repeater_lookup(second)
        self.assertNotEqual(first_gateway, second_gateway)
        self.key_repeater(b"\x02\x01", first, second_gateway)
        self.assertFalse(self.radio.public_confirmed)
        self.assertIsNone(self.radio.room)
        self.key_repeater(b"\x02\x02", second, second_gateway, ur=second)
        self.assertTrue(self.radio.public_confirmed)
        self.assertEqual(self.radio.room.name, "REF012 B")

    async def test_compact_name_with_default_node_links_inline_module_and_repeats_with_slash(self):
        field = b"REF012CA"
        gateway = self.repeater_lookup(field)
        self.key_repeater(b"\x04\x01", field, gateway, field)
        room = self.radio.room
        self.assertEqual(room.name, "REF012 C")
        room.change("linked", "linked")
        self.frame(b"\x04\x01", 0x40, END)
        self.assertIn(("cowboy_link", "REF012 C"), [notice[:2] for notice in self.radio.signals._queue])
        self.key_repeater(b"\x04\x02", field, gateway, b"/REF012C")
        self.assertIs(room.floor["source"], self.radio)
        self.frame(b"\x04\x02", 0x40, END)

    async def test_replaced_session_needs_its_own_repeater_lookup(self):
        target = b"REF012 A"
        previous = self.repeater_lookup(target)
        self.g.remove(PUBLIC_IP)
        self.reg()
        replacement = self.g.radios[PUBLIC_IP]
        replacement.notifier.cancel()
        self.key_repeater(b"\x03\x01", target, previous)
        self.assertFalse(replacement.public_confirmed)
        self.assertIsNone(replacement.room)
        self.key_repeater(b"\x03\x02", target, self.repeater_lookup(target))
        self.assertTrue(replacement.public_confirmed)
        self.assertEqual(replacement.room.name, "REF012 A")
