"""Loopback radio simulator. No reflector or live bench sockets are used."""

import asyncio
import logging
import re
import socket
import time
import tomllib
import tempfile
from pathlib import Path
import unittest

from harness import Bench, ECHO, END, PORTS, pfcs
from speech import ROOT, Speech


class SimulatedRadio(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.addCleanup(self.sock.close)
        self.bench = Bench("127.0.0.1", "192.0.2.1", logging.getLogger("test"),
                           self.sock.getsockname()[1])
        self.addCleanup(self.bench.close)
        await self.bench.bind("127.0.0.1", dict.fromkeys(PORTS, 0))

    async def send(self, leg, packet):
        peer = self.bench.sockets[leg].get_extra_info("sockname")
        await self.loop.sock_sendto(self.sock, packet, peer)

    async def recv(self):
        return await asyncio.wait_for(self.loop.sock_recv(self.sock, 1024), 2)

    async def command_route(self, field, repeater=False):
        await self.send("route", bytes([0, 4, 16 if repeater else 0]) + bytes(5) + field)
        reply = await self.recv()
        self.assertEqual(reply[3], 0)
        return reply[24:32]

    def test_live_text_edits(self):
        source = re.sub(r"(?m)^enabled\s*=.*$", "enabled = true", (ROOT / "gateway.toml").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            path = self.bench.config_path = Path(tmp) / "gateway.toml"
            path.write_text(source)
            self.bench.refresh_config()
            previous = self.bench.speech
            self.assertIsNotNone(previous)
            path.write_text("[messages")
            self.bench.config_stamp = None
            self.bench.refresh_config()
            self.assertIs(self.bench.speech, previous)
            path.write_text(re.sub(r"(?m)^not_linked\s*=.*$", 'not_linked = "Gateway idle."', source))
            self.bench.config_stamp = None
            self.bench.refresh_config()
            self.assertEqual(self.bench.speech.message("not_linked"), "Gateway idle.")

    async def key_command(self, dest):
        prefix = b"DSVT" + bytes.fromhex("10 00 00 00 20 00 01 02 12 34")
        fields = bytes(3) + dest + dest[:7] + b"G" + b"CQCQCQ  N0CALL  TEST"
        header = prefix + b"\x80" + fields + pfcs(fields)
        await self.send("dv", header)
        await self.send("dv", header)
        await self.send("dv", prefix[:4] + b"\x20" + prefix[5:] + b"\x40" + END)

    async def test_spoken_commands(self):
        with (ROOT / "gateway.toml").open("rb") as src:
            config = tomllib.load(src)
        config["speech"].update(enabled=True, sender="TEST", turnaround_ms=0)
        config["messages"]["linked"] = "Test link {target}."
        config["messages"]["bench_suffix"] = "Local test."
        speech = self.bench.speech = Speech(config)
        # Use two real encoded frames per message for the command/state matrix.
        encoded = await asyncio.to_thread(speech.render, "Not linked.")
        self.assertEqual(len(encoded) % 9, 0)
        self.assertGreater(len(set(encoded[i:i+9] for i in range(0, len(encoded), 9))), 12)
        groups = speech.phrasing(speech.message("linked", "REF030 C"), "REF030 C")
        self.assertEqual([phrase for _, phrase in groups[1:]],
                         ["[[ ˈɑːɹ ]] [[ ˈiː ]] [[ ˈɛf ]]", "zero three zero", "Charlie"])
        speech.settings["character_gap_ms"] = 130
        self.assertEqual([gap for gap, word in speech.phrasing(speech.message("linked", "REF012 A"), "REF012 A")],
                         [0, *[speech.settings["group_gap_ms"] if i in (0, 3, 6)
                               else speech.settings["character_gap_ms"] for i in range(7)]])
        speech.render = lambda text, target: encoded[:18]
        cases = [
            (b"HOTSPOT ", False, "not_linked"),
            (b"REF012AL", False, "linked"),
            (b"       I", False, "linked"),
            (b"XLX227BL", False, "link_failed"),
            (b"REF037 C", True, "link_failed"),
            (b"       U", False, "unlinked"),
            (b"       I", False, "not_linked"),
            (b"N0TEST  ", False, "direct"),
            (b"N0TEST B", True, "gateway_cq"),
        ]
        routes = [await self.command_route(field, rpt) for field, rpt, _ in cases]
        for route, (field, repeater, _) in zip(routes, cases):
            if repeater:
                self.assertEqual(route, field)
        self.assertEqual(self.bench.counts["announcement"], 0)
        for route, (_, _, expected) in zip(routes, cases):
            await self.key_command(route)
            header = await self.recv()
            self.assertEqual(header[42:54], b"TEST    INFO")
            for _ in range(4):
                self.assertEqual(await self.recv(), header)
            self.assertEqual((await self.recv())[15:], encoded[:9] + bytes.fromhex("552d16"))
            self.assertEqual((await self.recv())[15:], encoded[9:18] + bytes.fromhex("1629f5"))
            self.assertEqual((await self.recv())[14:], b"\x42" + END)
            self.assertEqual(self.bench.last["announcement"]["outcome"], expected)
            if expected == "linked":
                self.assertEqual(self.bench.last["announcement"]["text"],
                                 speech.message("linked", "REF012 A") + " Local test.")
        self.assertEqual(self.bench.counts["speech_end"], len(cases))

    async def test_registration_and_route(self):
        presence = bytes(8) + b"N0CALL  " * 2 + b"N0CALL T"
        await self.send("presence", presence)
        expected = bytearray(presence)
        expected[2] = 0x80
        self.assertEqual(await self.recv(), expected + socket.inet_aton("192.0.2.1"))
        for target in (b"REF012 A", b"/REF012A", b"UNKNOWN "):
            await self.send("route", bytes.fromhex("00 00 10 00 00 00 00 00") + target)
            reply = await self.recv()
            self.assertEqual(len(reply), 36)
            self.assertEqual(reply[2], 0x90)
            if target == b"UNKNOWN ":
                self.assertEqual(reply[3], 1)
                self.assertEqual(reply[-4:], bytes(4))
            else:
                self.assertEqual(reply[3:], bytes(5) + ECHO + b"REF012 G" + ECHO +
                                 socket.inet_aton("192.0.2.1"))

    async def test_bench_logs_bad_crc_and_only_retains_frames_from_the_selected_stream(self):
        prefix = b"DSVT" + bytes.fromhex("10 00 00 00 20 00 01 02 12 34")
        fields = bytes(3) + ECHO + b"REF012 G" + b"CQCQCQ  N0CALL  TEST"
        checksum = bytes(byte ^ 0xff for byte in pfcs(fields))
        self.bench.media(prefix + b"\x80" + fields + checksum)
        self.assertFalse(self.bench.last["header"]["crc_ok"])
        self.assertEqual(self.bench.action, ("echo", ""))

        voice = prefix[:4] + b"\x20" + prefix[5:]
        payload = bytes(range(12))
        self.bench.media(voice[:12] + b"\x43\x21\x00" + payload)
        self.bench.media(voice + b"\x15" + payload)
        self.assertEqual(self.bench.frames, [])
        self.bench.media(voice + b"\x14" + payload)
        self.assertEqual(self.bench.frames, [(20, payload)])

    async def test_ptt_echo(self):
        self.assertEqual(pfcs(b"123456789"), bytes.fromhex("6e90"))
        prefix = b"DSVT" + bytes.fromhex("10 00 00 00 20 00 01 02 12 34")
        fields = bytes(3) + ECHO + b"REF012 G" + b"CQCQCQ  N0CALL  TEST"
        header = prefix + b"\x80" + fields + pfcs(fields)
        for _ in range(2):
            await self.send("dv", header)
        prefix = prefix[:4] + b"\x20" + prefix[5:]
        samples = [bytes([i]) * 12 for i in range(23)]
        for i, payload in enumerate(samples):
            await self.send("dv", prefix + bytes([i % 21]) + payload)
        await self.send("dv", prefix + b"\x42" + END)
        response = await self.recv()
        self.assertEqual(len(response), 56)
        self.assertNotEqual(response[12:14], header[12:14])
        self.assertEqual(response[42:54], b"N0CALL  ECHO")
        self.assertEqual(pfcs(response[15:54]), response[54:])
        for _ in range(4):
            self.assertEqual(await self.recv(), response)
        arrivals = []
        for i, sample in enumerate(samples):
            frame = await self.recv()
            arrivals.append(time.perf_counter())
            self.assertEqual(frame[12:], response[12:14] + bytes([i % 21]) + sample)
        self.assertEqual((await self.recv())[14:], b"\x42" + END)
        # Detect sustained underfeeding (the Windows event-loop timer gave ~32 ms).
        mean_spacing = (arrivals[-1] - arrivals[0]) / (len(arrivals) - 1)
        self.assertGreater(mean_spacing, 0.016)
        self.assertLess(mean_spacing, 0.025)


if __name__ == "__main__":
    unittest.main()
