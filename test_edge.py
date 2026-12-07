"""Tunnel peer isolation and reply routing, using Unix sockets only."""

import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from station import Gateway
from terminal.edge import HEADER, PRESENCE, RadioEdge, decode
from terminal.config import radio_enrollments


class Capture:
    def __init__(self):
        self.sent = []

    def sendto(self, data, peer):
        self.sent.append((data, peer))


def record(leg, ip, port, data):
    return HEADER.pack(leg, socket.inet_aton(ip), port) + data


class EdgeFormatTests(unittest.TestCase):
    def test_malformed_records_are_silent(self):
        good = PRESENCE + b"W1TEST  W1TEST  W1TEST T"
        for pkt in (
            b"",
            record(0, "0.0.0.0", 1, good),
            record(1, "1.1.1.1", 0, good),
            record(1, "1.1.1.1", 1024, bytes(8) + good[8:]),
            record(2, "1.1.1.1", 1024, PRESENCE + bytes(8)),
            record(3, "1.1.1.1", 1024, bytes(56)),
            record(3, "1.1.1.1", 1024, b"DSVT\x20" + bytes(60)),
            record(4, "9.9.9.9", 55000, b"BIND"),
            record(4, "9.9.9.9", 55000, b"LOCAL"),
            record(4, "9.9.9.9", 55000, b"RETIRE" + socket.inet_aton("149.112.112.112")),
        ):
            with self.subTest(pkt=pkt):
                self.assertIsNone(decode(pkt))

    def test_unknown_ingress_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "ingress"):
            radio_enrollments({"radios": [dict(ingress="either")]})


@unittest.skipUnless(hasattr(socket, "SO_PEERCRED"), "Linux Unix credentials required")
class EdgeSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        seed = root / "seed.json"
        seed.write_text(
            json.dumps(
                {"reflectors": [dict(name="REF012", reflector_type="REF", ipv4="127.0.0.1")]}
            )
        )
        self.g = Gateway(
            SimpleNamespace(
                state=root,
                advertise="10.0.0.1",
                hosts=seed,
                config="gateway.toml",
                callsign="W1TEST",
                radio="10.0.0.2",
                terminal="W1TEST T",
                operator="W1TEST",
                database="",
            )
        )
        self.lan = "10.0.0.2"
        self.remote = "9.9.9.9"
        self.g.enrollment[self.remote] = dict(
            ingress="relay", terminal="W1TEST T", operator="W1TEST"
        )
        self.g.sockets.update({leg: Capture() for leg in ("presence", "route", "dv")})
        self.edge = RadioEdge(self.g, root / "edge", "198.51.100.10")
        self.edge.start()
        self.addCleanup(self.edge.close)
        self.reg = PRESENCE + b"W1TEST  W1TEST  W1TEST T"
        self.client = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self.client.setblocking(False)
        self.addCleanup(self.client.close)

    async def test_wrong_local_user_is_refused(self):
        with patch("terminal.edge.EDGE_UID", os.getuid() + 1):
            await self.loop.sock_connect(self.client, str(self.edge.path))
            self.assertEqual(await asyncio.wait_for(self.loop.sock_recv(self.client, 100), 1), b"")
        self.assertIsNone(self.edge.channel)

    async def test_media_binding_is_an_outbound_ipc_record(self):
        peer = ("149.112.112.112", 55348)
        self.assertFalse(self.edge.bind_media(peer))
        with patch("terminal.edge.EDGE_UID", os.getuid()):
            await self.loop.sock_connect(self.client, str(self.edge.path))
            async with asyncio.timeout(1):
                while self.edge.channel is None:
                    await asyncio.sleep(0.01)
        self.assertTrue(self.edge.bind_media(peer))
        self.assertTrue(self.edge.renew_local(peer))
        self.assertTrue(self.edge.retire_candidate(peer, "9.9.9.9"))
        self.edge.unbind_media(peer)
        for action in (b"BIND", b"LOCAL", b"RETIRE" + socket.inet_aton("9.9.9.9"), b"UNBIND"):
            packet = await asyncio.wait_for(self.loop.sock_recv(self.client, 100), 1)
            self.assertEqual(packet, record(4, *peer, action))

    async def test_tunnel_is_bound_to_enrollment_and_return_path(self):
        self.assertEqual(self.edge.path.stat().st_mode & 0o777, 0o600)
        with patch("terminal.edge.EDGE_UID", os.getuid()):
            await self.loop.sock_connect(self.client, str(self.edge.path))
            # Sending a valid LAN identity over the tunnel must not elicit any reply.
            await self.loop.sock_sendall(self.client, record(1, self.lan, 45000, self.reg))
            await self.loop.sock_sendall(self.client, record(1, self.remote, 45000, self.reg))
            reply = await asyncio.wait_for(self.loop.sock_recv(self.client, 100), 1)
        self.assertEqual(reply[:7], HEADER.pack(1, socket.inet_aton(self.remote), 45000))
        self.assertEqual(reply[-4:], socket.inet_aton("198.51.100.10"))
        self.assertNotIn(self.lan, self.g.radios)
        radio = self.g.radios[self.remote]
        radio.notifier.cancel()
        self.g.receive("route", PRESENCE + b"CQCQCQ  ", (self.remote, 45001))
        await self.loop.sock_sendall(
            self.client, record(2, self.remote, 45002, PRESENCE + b"CQCQCQ  ")
        )
        reply = await asyncio.wait_for(self.loop.sock_recv(self.client, 100), 1)
        self.assertEqual(reply[:7], HEADER.pack(2, socket.inet_aton(self.remote), 45002))
        self.assertFalse(self.g.sockets["route"].sent)
        self.g.receive("presence", self.reg, (self.lan, 45000))
        self.assertEqual(self.g.sockets["presence"].sent[0][0][-4:], socket.inet_aton("10.0.0.1"))
        self.addCleanup(self.g.remove, self.lan)
        self.client.close()
        async with asyncio.timeout(1):
            while self.remote in self.g.radios:
                await asyncio.sleep(0.01)
        self.assertIn(self.lan, self.g.radios)
