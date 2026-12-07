"""Radio-bound headers carry station and repeater callsigns on the G3 wire."""

import unittest
from unittest.mock import AsyncMock, Mock

from terminal import protocols as p
from terminal.g3 import END, pfcs
from terminal.radio import Radio, header
from terminal.room import Room


class ReceiveHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dv = Mock()
        self.gateway = Mock(
            advertise="127.0.0.1",
            sockets={"dv": self.dv},
            settings={"callsign": "N0CALL", "module": "B", "tx_limit": 60},
        )

    async def asyncSetUp(self):
        self.radio = Radio(self.gateway, "127.0.0.2", bytes(8) + b"K1TEST BK1TEST  K1TEST T")
        self.radio.notifier.cancel()
        self.addCleanup(self.radio.leave)
        self.alias = b"Q3C4RUCB"
        self.fields = bytes(3) + self.alias + self.alias[:7] + b"G" + b"CQCQCQ  K1TEST  TEST"
        self.radio.last_header = header(b"\x12\x34", self.fields)
        self.target = p.parse_target("REF030 C")
        self.room = Room(self.gateway, self.target, ("127.0.0.1", self.target.port))
        self.room.state = "linked"

    async def asyncTearDown(self):
        self.room.finish()

    def emitted_fields(self):
        pkt, peer = self.dv.sendto.call_args.args
        self.assertEqual(peer, self.radio.radio)
        self.assertEqual(pfcs(pkt[15:54]), pkt[54:])
        self.assertNotIn(self.alias, pkt)
        return pkt[15:54]

    async def test_reflector_downlink_preserves_both_on_air_repeaters(self):
        routes = b"REF030 CW6TEST B"
        fields = bytes(3) + routes + b"CQCQCQ  W1TEST  DV  "
        packet = p.build_header_packet(self.target, fields + pfcs(fields), 123)
        self.room.receive(packet)
        self.assertTrue(self.radio.down_start(self.room.floor))
        self.assertEqual(self.emitted_fields(), fields)

    async def test_local_fanout_uses_room_and_gateway(self):
        self.room.begin(Mock(), 123, self.fields + pfcs(self.fields))
        self.assertTrue(self.radio.down_start(self.room.floor))
        self.assertEqual(self.emitted_fields()[3:19], b"REF030 CN0CALL B")

    async def test_echo_and_status_use_gateway_repeater_even_after_token_lookup(self):
        private = self.radio.private_header()
        self.assertEqual(private[18:34], b"N0CALL BN0CALL G")
        self.radio.header = self.radio.last_header
        self.radio.action = ("echo", "")
        self.radio.stream_start = self.radio.seen
        self.radio.frames = [(0, bytes(12))]
        self.radio.echo = AsyncMock()
        end = self.radio.header[:4] + b"\x20" + self.radio.header[5:14] + b"\x41" + END
        self.radio.receive_frame(end)
        await self.radio.playback
        echo_header = self.radio.echo.await_args.args[0]
        self.assertEqual(echo_header[18:34], private[18:34])
        self.assertEqual(echo_header[42:54], b"K1TEST  TEST")
