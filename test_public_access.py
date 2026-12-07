"""Public relay sessions exercised through the same ingress as the live station."""

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tomlkit

from station import Gateway
from terminal.control import moderate_session
from terminal.edge import PRESENCE, REPEATER_QUERY
from terminal.moderation import update_rule
from terminal.radio import header
from test_edge import Capture


PUBLIC_IP = "208.67.222.222"
LAN_IP = "10.1.1.2"


def presence(call="N0TEST"):
    return PRESENCE + f"{call:<7}B{call:<8}{call:<7}T".encode("ascii")


class PublicAccessFixture:
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = Path(directory.name)
        hosts = state / "hosts.json"
        hosts.write_text(
            json.dumps(
                {"reflectors": [{"name": "REF012", "reflector_type": "REF", "ipv4": "192.0.2.1"}]}
            )
        )
        self.g = Gateway(
            SimpleNamespace(
                state=state,
                advertise="10.1.1.1",
                hosts=hosts,
                config="gateway.toml",
                callsign="K1GATE",
                radio=LAN_IP,
                terminal="N0TEST T",
                operator="N0TEST",
                database="",
            )
        )
        self.g.sockets.update({name: Capture() for name in ("presence", "dv", "route")})
        self.edge = SimpleNamespace(
            advertise="198.51.100.10", sockets={name: Capture() for name in self.g.sockets},
            retire_candidate=Mock(),
        )
        self.doc = tomlkit.parse(self.g.config.read_text())
        self.doc["station"]["public_relay"] = True
        self.apply()

    async def asyncTearDown(self):
        for ip in list(self.g.radios):
            self.g.remove(ip)

    def apply(self):
        self.g.apply(tomlkit.dumps(self.doc))

    def reg(self, ip=PUBLIC_IP, call="N0TEST"):
        self.g.receive("presence", presence(call), (ip, 33445), edge=self.edge)

    def route(self, ip, ur):
        self.g.receive("route", PRESENCE + ur, (ip, 34567), edge=self.edge)
        packet, peer = self.edge.sockets["route"].sent[-1]
        self.assertEqual(peer, (ip, 34567))
        self.assertEqual(packet[3], 0)
        return packet[24:32]

    def key(self, ip, token, ur, call=b"N0TEST  "):
        fields = bytes(3) + token + token[:7] + b"G" + ur + call + b"TEST"
        self.g.receive("dv", header(b"\x12\x34", fields), (ip, 40000), edge=self.edge)


class PublicAccessTests(PublicAccessFixture, unittest.IsolatedAsyncioTestCase):
    async def test_ic9700_named_repeater_route_only_talks_on_its_bound_room_and_socket(self):
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        radio.notifier.cancel()
        room = Mock(name="reflector", state="linked", floor=None)
        room.name = "REF012 A"
        target = room.name.encode("ascii")
        radio.room = room
        self.g.settings["allow_tx"] = True

        def lookup(port=34567):
            self.g.receive("route", REPEATER_QUERY + target, (PUBLIC_IP, port), edge=self.edge)
            return self.edge.sockets["route"].sent[-1][0]

        # A repeater name alone cannot establish a session. Start with the
        # same issued Echo route and end-of-transmission the real radio sent.
        self.assertNotEqual(lookup()[24:32], target)
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, b"       E"), b"       E")
        end = bytes.fromhex("445356542000000020000102123440") + bytes(12)
        self.g.receive("dv", end, radio.radio, edge=self.edge)
        self.assertTrue(radio.public_confirmed)
        challenge = radio.rebind_challenge
        reply = lookup()
        self.assertEqual(reply[16:32], b"REF012 GREF012 A")
        self.assertNotIn(target, self.g.ingress.lookups)
        self.assertEqual(radio.rebind_challenge, challenge)

        fields = bytes(3) + target + b"REF012 G" + b"CQCQCQ  N0TEST  9700"
        voice_header = header(b"\x98\x76", fields)
        self.g.receive("dv", voice_header, (PUBLIC_IP, 40001), edge=self.edge)
        self.g.receive("dv", voice_header, ("9.9.9.10", 40000), edge=self.edge)
        self.key(PUBLIC_IP, target, b"       U")
        self.assertIsNone(radio.header)
        room.begin.assert_not_called()
        self.g.receive("dv", voice_header, radio.radio, edge=self.edge)
        self.assertEqual(radio.action, ("voice", ""))
        room.begin.assert_called_once()
        self.g.receive("dv", end[:12] + b"\x98\x76" + end[14:], radio.radio, edge=self.edge)

        for to in (b"/REF012A", b"REF012A ", b"REF012 A"):
            self.key(PUBLIC_IP, target, to)
            self.assertEqual(radio.action, ("voice", "REF012 A"))
            self.g.receive("dv", end, radio.radio, edge=self.edge)
        self.key(PUBLIC_IP, target, b"REF012B ")
        self.assertIsNone(radio.header)

        # A cached repeater answer cannot key a room selected subsequently.
        room.name = "REF030 C"
        self.key(PUBLIC_IP, target, b"CQCQCQ  ")
        self.assertIsNone(radio.header)
        self.assertNotEqual(lookup()[24:32], target)

        room.name = "REF012 A"
        self.g.receive("presence", presence()[:-1] + b"H", (PUBLIC_IP, 33446), edge=self.edge)
        # A shared address does not identify the caller of an anonymous lookup.
        self.assertNotEqual(lookup()[24:32], target)
        self.assertEqual(lookup(33445)[24:32], target)
        self.assertNotEqual(lookup(33446)[24:32], target)

    async def test_cowboy_repeater_lookup_names_new_target_for_verified_radio(self):
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        radio.notifier.cancel()
        self.g.settings["cowboy_linking"] = True
        target = b"REF030 C"
        def lookup():
            self.g.receive("route", REPEATER_QUERY + target, (PUBLIC_IP, 34567), edge=self.edge)
            return self.edge.sockets["route"].sent[-1][0]

        # A predictable route cannot verify the device, even for a configured Cowboy link.
        lookup()
        self.key(PUBLIC_IP, target, b"CQCQCQ  ")
        self.assertFalse(radio.public_confirmed)
        self.assertIsNone(radio.header)
        info = b"       I"
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, info), info)
        end = bytes.fromhex("445356542000000020000102123440") + bytes(12)
        self.g.receive("dv", end, radio.radio, edge=self.edge)
        self.assertTrue(radio.public_confirmed)
        self.assertIsNone(radio.room)
        self.g.link = Mock()
        self.assertEqual(lookup()[16:32], b"REF030 GREF030 C")
        self.assertNotIn(target, self.g.ingress.lookups)
        self.g.link.assert_not_called()

        self.key("9.9.9.10", target, b"CQCQCQ  ")
        self.key(PUBLIC_IP, target, b"/REF012A")
        self.assertIsNone(radio.header)
        self.g.link.assert_not_called()
        self.key(PUBLIC_IP, target, b"CQCQCQ  ")
        self.assertEqual(radio.action, ("select", "REF030 C"))
        self.g.link.assert_called_once_with(radio, "REF030 C")
        self.g.receive("dv", end, radio.radio, edge=self.edge)

        old = Mock(state="linked", floor=None)
        old.name = "REF012 A"
        radio.room = old
        self.assertEqual(lookup()[24:32], target)
        self.key(PUBLIC_IP, target, b"/REF030C")
        self.assertEqual(radio.action, ("select", "REF030 C"))
        self.assertEqual(self.g.link.call_count, 2)
        old.begin.assert_not_called()
        self.g.receive("dv", end, radio.radio, edge=self.edge)

        self.g.settings["cowboy_linking"] = False
        self.key(PUBLIC_IP, target, b"REF030 C")
        self.assertIsNone(radio.header)
        self.assertEqual(self.g.link.call_count, 2)

    async def test_ic9700_repeater_talk_aliases_keep_the_linked_module(self):
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        radio.notifier.cancel()
        end = bytes.fromhex("445356542000000020000102123440") + bytes(12)
        def lookup(field):
            self.g.receive("route", REPEATER_QUERY + field, (PUBLIC_IP, 34567), edge=self.edge)
            return self.edge.sockets["route"].sent[-1][0]

        self.assertNotEqual(lookup(b"TALK   A")[24:32], b"TALK   A")
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, b"       I"), b"       I")
        self.g.receive("dv", end, radio.radio, edge=self.edge)
        room = Mock(state="linked", floor=None)
        room.name = "REF012 C"
        radio.room = room
        self.g.settings["allow_tx"] = True
        for field, ur in ((b"TALK   A", b"CQCQCQ  "), (b"RPTTX  A", b"/RPTTX A"),
                          (b"REFTX  A", b"REFTX  A"), (b"TALK   B", b"TALK    ")):
            with self.subTest(field=field):
                self.assertEqual(lookup(field)[16:32], field[:7] + b"G" + field)
                self.assertNotIn(field, self.g.ingress.lookups)
                self.key(PUBLIC_IP, field, ur)
                self.assertEqual(radio.action, ("voice", ""))
                self.g.receive("dv", end, radio.radio, edge=self.edge)
        self.assertEqual(room.begin.call_count, 4)
        self.assertIs(radio.room, room)
        self.g.settings["talk_aliases"] = []
        self.key(PUBLIC_IP, b"REFTX  A", b"CQCQCQ  ")
        self.assertNotEqual(radio.action[0], "voice")
        self.assertNotEqual(lookup(b"REFTX  A")[24:32], b"REFTX  A")
        self.assertNotEqual(lookup(b"TEST1  A")[24:32], b"TEST1  A")

    async def test_cached_wifi_info_after_cellular_echo(self):
        wifi = "208.67.220.220"
        self.reg(wifi)
        info = b"       I"
        stale = bytes(self.route(wifi, info))
        # The minutes-old Wi-Fi lookup can no longer start a pairing challenge.
        self.g.ingress.lookups[stale].issued -= 120
        self.reg()
        phone = self.g.radios[PUBLIC_IP]
        self.key(PUBLIC_IP, stale, info)
        self.assertFalse(phone.public_confirmed)

        echo = b"       E"
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, echo), echo)
        end = b"DSVT" + bytes.fromhex("2000000020000102123440") + bytes(12)
        self.g.receive("dv", end, phone.radio, edge=self.edge)
        self.assertTrue(phone.public_confirmed)
        self.key(PUBLIC_IP, stale, echo)
        self.assertIsNone(phone.header)
        self.key(PUBLIC_IP, stale, info)
        self.assertEqual(phone.action, ("info", ""))
        self.g.receive("dv", end, phone.radio, edge=self.edge)
        self.assertEqual(self.g.last["info"]["radio"], PUBLIC_IP)
        notices = [phone.signals.get_nowait()[0] for _ in range(phone.signals.qsize())]
        self.assertIn("info_idle", notices)
        self.assertNotIn(stale, phone.routes)
        self.assertEqual(self.g.ingress.lookups[stale].control_ip, wifi)

    async def test_same_operator_on_lan_and_public_separate_per_ip_sessions(self):
        self.g.receive("presence", presence(), (LAN_IP, 33445))
        self.reg()
        self.reg("208.67.220.220", "K1TEST")
        self.assertEqual(set(self.g.radios), {LAN_IP, PUBLIC_IP, "208.67.220.220"})
        self.assertEqual(set(self.g.enrollment), {LAN_IP})
        self.assertTrue(self.g.radios[PUBLIC_IP].public_session)
        self.assertFalse(self.g.radios[LAN_IP].public_session)
        self.apply()
        self.assertIn(PUBLIC_IP, self.g.radios)
        self.doc["station"]["public_relay"] = False
        self.apply()
        self.reg()
        self.assertEqual(set(self.g.radios), {LAN_IP})

    async def test_verified_cached_echo_only_returns_to_matching_radio(self):
        self.reg()
        desktop = self.g.radios[PUBLIC_IP]
        desktop.notifier.cancel()
        self.g.receive("presence", presence()[:-1] + b"H", (PUBLIC_IP, 33446), edge=self.edge)
        phone = self.g.ingress.groups[PUBLIC_IP]["N0TEST", "N0TEST H"]
        phone.notifier.cancel()
        ur, info = b"       E", b"       I"
        info_route = self.route(PUBLIC_IP, info)
        self.key(PUBLIC_IP, info_route, info, b"N0TEST T")
        desktop_peer = (PUBLIC_IP, 40000)
        prefix = bytes.fromhex("4453565420000000200001021234")
        end = prefix + b"\x41" + bytes(12)
        self.g.receive("dv", end, desktop_peer, edge=self.edge)
        self.assertTrue(desktop.public_confirmed)

        stale = b"OLDWIFIB"
        self.assertNotIn(stale, self.g.ingress.lookups)
        for peer, token, my in (
            ((PUBLIC_IP, 40010), stale, b"N0TEST T"),
            (desktop_peer, stale, b"N0TEST H"),
            (desktop_peer, stale, b"W1OTHER "),
            (desktop_peer, info_route, b"N0TEST T"),
        ):
            fields = bytes(3) + token + token[:7] + b"G" + ur + my + b"TEST"
            self.g.receive("dv", header(b"\x12\x34", fields), peer, edge=self.edge)
            self.assertIsNone(desktop.header)
            self.assertIsNone(phone.header)
        self.assertFalse(self.edge.sockets["dv"].sent)

        self.key(PUBLIC_IP, stale, ur, b"N0TEST T")
        self.assertEqual(desktop.action, ("echo", ""))
        payload = bytes(range(12))
        self.g.receive("dv", prefix + b"\0" + payload, desktop_peer, edge=self.edge)
        self.g.receive("dv", end, desktop_peer, edge=self.edge)
        await desktop.playback
        packets = self.edge.sockets["dv"].sent
        self.assertEqual({peer for _, peer in packets}, {desktop_peer})
        self.assertEqual(packets[0][0][42:54], b"N0TEST TECHO")
        self.assertEqual(packets[-2][0][15:], payload)
        self.assertEqual(packets[-1][0][14] & 64, 64)
        self.assertFalse(phone.public_confirmed)

    async def test_radio_ping_uses_current_dv_peer_and_live_settings(self):
        self.assertEqual(self.g.settings["radio_ping_seconds"], 14)
        self.g.receive("presence", presence(), (LAN_IP, 33445))
        self.reg()
        self.doc["station"]["radio_ping_seconds"] = 1
        self.apply()
        await asyncio.sleep(1.05)
        ping_peers = [peer for data, peer in self.g.sockets["dv"].sent if data == b"PING"]
        self.assertEqual(ping_peers, [(LAN_IP, 40000)])
        self.assertFalse(self.edge.sockets["dv"].sent)

        route = self.route(PUBLIC_IP, b"CQCQCQ  ")
        fields = bytes(3) + route + route[:7] + b"G" + b"CQCQCQ  N0TEST  TEST"
        peer = (PUBLIC_IP, 54321)
        self.g.receive("dv", header(b"\x12\x34", fields), peer, edge=self.edge)
        radio = self.g.radios[PUBLIC_IP]
        seen = radio.seen
        await asyncio.sleep(1.05)
        self.assertIn((b"PING", peer), self.edge.sockets["dv"].sent)
        self.assertEqual(radio.seen, seen)
        timer = radio.ping_timer
        self.g.remove(PUBLIC_IP)
        self.assertTrue(timer.cancelled())
        timer = self.g.radios[LAN_IP].ping_timer
        self.doc["station"]["radio_ping_seconds"] = 0
        self.apply()
        self.assertTrue(timer.cancelled())
        self.assertIsNone(self.g.radios[LAN_IP].ping_timer)

    async def test_presence_admission_does_not_override_enrollments_or_bans(self):
        self.doc["radios"].append(
            dict(ip="208.67.220.222", ingress="relay", operator="N1TEST", terminal="N1TEST T")
        )
        self.doc["rules"] = [
            dict(match="N0BANN", action="ban", reason="Test callsign ban"),
            dict(match="208.67.222.220", action="ban", reason="Test IP ban"),
        ]
        self.apply()
        self.g.receive("route", PRESENCE + b"CQCQCQ  ", (PUBLIC_IP, 34567), edge=self.edge)
        self.assertFalse(self.edge.sockets["route"].sent)
        for ip, call in (
            (LAN_IP, "N0TEST"),
            (PUBLIC_IP, "N0BANN"),
            ("208.67.222.220", "N0TEST"),
            ("208.67.220.222", "N0TEST"),
        ):
            self.reg(ip, call)
        for pkt in (bytes(32), presence("CQCQCQ"), presence()[:24] + b"N1TEST T"):
            self.g.receive("presence", pkt, (PUBLIC_IP, 34567), edge=self.edge)
        self.g.receive("presence", presence(), (PUBLIC_IP, 34567))
        self.assertFalse(self.g.radios)
        self.assertFalse(self.edge.sockets["presence"].sent)
        self.reg("208.67.220.222", "N1TEST")
        self.assertFalse(self.g.radios["208.67.220.222"].public_session)

    async def test_capacity_expiry_and_in_use_address_rejection(self):
        self.doc["station"]["max_public_sessions"] = 1
        self.apply()
        self.reg()
        self.reg(PUBLIC_IP, "K1TEST")
        self.reg("208.67.220.220", "K1TEST")
        self.assertEqual(len(self.edge.sockets["presence"].sent), 1)
        radio = self.g.radios[PUBLIC_IP]
        self.assertEqual(radio.owner, "N0TEST")
        radio.seen -= self.g.settings["public_idle_seconds"] + 1
        self.g.renew_leases()
        self.reg("208.67.220.220", "K1TEST")
        self.assertEqual(set(self.g.radios), {"208.67.220.220"})

    async def test_two_terminals_share_both_ips_and_stream_id(self):
        # Here NAT chooses different presence, lookup and media ports for each
        # device. Route requests have no caller field; the RF headers do.
        ur = b"       I"
        radios = []
        for module, port in ((b"T", 50000), (b"H", 50001)):
            self.g.receive("presence", presence()[:-1] + module, (PUBLIC_IP, port), edge=self.edge)
            radios.append(self.g.ingress.groups[PUBLIC_IP]["N0TEST", "N0TEST " + module.decode()])
        def ptt(token, my, port):
            fields = bytes(3) + token + token[:7] + b"G" + ur + my + b"TEST"
            self.g.receive("dv", header(b"\x01\x23", fields), (PUBLIC_IP, port), edge=self.edge)

        first = self.route(PUBLIC_IP, ur)
        ptt(first, b"N0TEST  ", 52000)
        self.assertFalse(any(r.public_confirmed for r in radios))
        ptt(first, b"N0TEST T", 52000)
        second = self.route(PUBLIC_IP, ur)
        ptt(second, b"N0TEST H", 52000)
        self.assertFalse(radios[1].public_confirmed)
        ptt(second, b"N0TEST H", 52001)
        self.assertEqual([r.radio for r in radios], [(PUBLIC_IP, 52000), (PUBLIC_IP, 52001)])
        end = b"DSVT" + bytes.fromhex("2000000020000102012340") + bytes(12)
        self.g.receive("dv", end, (PUBLIC_IP, 52001), edge=self.edge)
        self.assertIsNotNone(radios[0].header)
        self.assertIsNone(radios[1].header)
        self.g.remove(PUBLIC_IP)
        self.assertIs(self.g.ingress.media_owner((PUBLIC_IP, 52001)), radios[1])
        self.assertIsNone(self.g.ingress.media_owner((PUBLIC_IP, 52000)))

    async def test_route_from_earlier_registration_cannot_bind_replacement(self):
        self.reg()
        info = b"       I"
        old_route = self.route(PUBLIC_IP, info)
        self.g.remove(PUBLIC_IP)
        self.reg()
        replacement = self.g.radios[PUBLIC_IP]
        self.key(PUBLIC_IP, old_route, info)
        self.assertFalse(replacement.public_confirmed)
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, info), info)
        self.assertTrue(replacement.public_confirmed)

    async def test_unlinked_same_ip_radio_uses_public_idle_timeout(self):
        self.reg()
        ur = b"       I"
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, ur), ur)
        radio = self.g.radios[PUBLIC_IP]
        self.assertTrue(radio.public_confirmed)
        self.assertIsNone(radio.room)
        radio.seen -= self.g.settings["public_idle_seconds"] + 1
        self.g.renew_leases()
        self.assertNotIn(PUBLIC_IP, self.g.radios)
        self.assertEqual(self.g.last["session_expired"]["lease_seconds"], self.g.settings["public_idle_seconds"])

    async def test_split_phone_after_link_attempt_and_idle_does_not_take_desktop_downlink(self):
        from terminal import protocols as p
        from terminal.g3 import END
        from terminal.room import Room

        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic()
        self.enterContext(patch("station.time", clock))
        self.enterContext(patch("terminal.radio.time", clock))
        self.enterContext(patch("terminal.admission.time", clock))
        self.edge.renew_local = Mock(return_value=True)
        self.edge.bind_media = Mock()
        self.reg()
        desktop_peer = (PUBLIC_IP, 40000)
        phone_peer = ("208.67.222.220", 55348)
        self.g.receive("presence", presence()[:-1] + b"H", (PUBLIC_IP, 33446), edge=self.edge)
        desktop, phone = (self.g.ingress.groups[PUBLIC_IP]["N0TEST", f"N0TEST {module}"]
                          for module in ("T", "H"))
        desktop.notifier.cancel()
        phone.notifier.cancel()

        def send_call(peer, token, ur, my, stream, count):
            fields = bytes(3) + token + token[:7] + b"G" + ur + my + b"TEST"
            packet = header(stream.to_bytes(2, "big"), fields)
            prefix = packet[:4] + b"\x20" + packet[5:14]
            self.g.receive("dv", packet, peer, edge=self.edge)
            for i in range(count):
                self.g.receive("dv", prefix + bytes([i % 21]) + bytes(12), peer, edge=self.edge)
            self.g.receive("dv", prefix + bytes([64 | (count % 21)]) + END, peer, edge=self.edge)

        echo, info, link = b"       E", b"       I", b"/REF030C"
        desktop_route = self.route(PUBLIC_IP, info)
        send_call(desktop_peer, desktop_route, info, b"N0TEST T", 1, 1)
        target = p.parse_target("REF030 C")
        room = Room(self.g, target, ("127.0.0.1", 20001))
        self.g.rooms[room.name] = room
        room.state = "linked"
        desktop.room = room
        room.members.add(desktop)
        phone_route = self.route(PUBLIC_IP, echo)
        send_call(phone_peer, phone_route, echo, b"N0TEST H", 2, 1)
        await phone.local_task
        send_call(phone_peer, self.route(PUBLIC_IP, link), link, b"N0TEST H", 3, 21)
        await phone.proof_task
        self.assertTrue(phone.proof.sent)
        sent = self.edge.sockets["dv"].sent
        sent.clear()
        clock.monotonic.return_value += 12
        prior_exchange = phone.local_exchange
        for peer, token, ur, my in (
            ((phone_peer[0], phone_peer[1] + 1), phone_route, echo, b"N0TEST H"),
            (phone_peer, phone_route, echo, b"N0TEST T"),
            (phone_peer, desktop_route, info, b"N0TEST H"),
            (phone_peer, phone_route, info, b"N0TEST H"),
        ):
            send_call(peer, token, ur, my, 4, 10)
        self.assertIs(phone.local_exchange, prior_exchange)
        self.assertFalse(sent)
        send_call(phone_peer, phone_route, echo, b"N0TEST H", 5, 1)
        await phone.local_task
        self.assertEqual(sent[0][0][50:54], b"ECHO")
        self.assertIsNotNone(phone.proof)
        self.assertFalse(phone.proof.guesses)

        clock.monotonic.return_value += 375
        self.g.renew_leases()
        sent.clear()
        # A route cached from an earlier registration is absent from this
        # gateway's lookup cache. The exact endpoint and MY still identify
        # this local command after the pending link proof has timed out.
        send_call(phone_peer, b"OLDWIFIB", echo, b"N0TEST H", 6, 1)
        await phone.local_task
        self.assertEqual(sent[0][0][50:54], b"ECHO")
        self.assertFalse(phone.public_confirmed)
        self.assertIsNone(phone.room)
        self.edge.bind_media.assert_not_called()
        self.assertEqual(room.members, {desktop})

        self.edge.retire_candidate.assert_not_called()
        clock.monotonic.return_value += 601
        self.assertIsNone(self.g.ingress.media_owner(phone_peer))
        self.edge.retire_candidate.assert_called_once_with(phone_peer, PUBLIC_IP)
        self.assertIs(self.g.ingress.media_owner(desktop_peer), desktop)
        self.edge.retire_candidate.reset_mock()

        send_call(phone_peer, self.route(PUBLIC_IP, echo), echo, b"N0TEST H", 7, 1)
        await phone.local_task
        self.assertIs(self.g.ingress.media_owner(phone_peer), phone)
        clock.monotonic.return_value += 35
        new_peer = (phone_peer[0], phone_peer[1] + 1)
        send_call(new_peer, self.route(PUBLIC_IP, echo), echo, b"N0TEST H", 8, 1)
        await phone.local_task
        self.edge.retire_candidate.assert_called_once_with(phone_peer, PUBLIC_IP)
        self.assertIsNone(self.g.ingress.media_owner(phone_peer))
        self.assertIs(self.g.ingress.media_owner(new_peer), phone)
        self.edge.retire_candidate.reset_mock()

        self.g.remove(phone.session_id)
        self.edge.retire_candidate.assert_called_once_with(new_peer, PUBLIC_IP)
        self.assertIsNone(self.g.ingress.media_owner(new_peer))
        self.assertIs(self.g.ingress.media_owner(desktop_peer), desktop)
        sent.clear()
        rf = p.build_rf_header(target, "W1TEST", suffix="NET")
        room.receive(p.build_header_packet(target, rf, 5150))
        sample = bytes(range(9))
        room.receive(p.build_voice_packet(target, rf, sample, 0, 5150))
        room.receive(p.build_voice_packet(target, rf, None, 1, 5150, end=True))
        async with asyncio.timeout(2):
            while room.floor is not None:
                await asyncio.sleep(0.01)
        self.assertEqual({peer for _, peer in sent}, {desktop_peer})
        self.assertEqual(sent[-2][0][15:24], sample)
        self.assertEqual(sent[-1][0][14] & 64, 64)
        self.assertEqual(room.state, "linked")
        room.close()

    async def test_unlinked_split_ip_radio_retains_verified_return_path_until_lease_expiry(self):
        self.edge.bind_media = Mock(return_value=True)
        self.edge.unbind_media = Mock()
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        media = ("208.67.220.220", 40000)
        cq = b"CQCQCQ  "
        self.key(media[0], self.route(PUBLIC_IP, cq), cq)
        prefix = bytes.fromhex("4453565420000000200001021234")
        for seq in range(21):
            self.g.receive("dv", prefix + bytes([seq]) + bytes(12), media, edge=self.edge)
        end = prefix + b"\x40" + bytes(12)
        self.g.receive("dv", end, media, edge=self.edge)
        await radio.proof_task
        code = self.edge.sockets["dv"].sent[0][0][42:50]
        self.key(media[0], self.route(PUBLIC_IP, code), code)
        self.g.receive("dv", end, media, edge=self.edge)
        self.assertTrue(radio.public_confirmed)
        self.assertIsNone(radio.room)

        radio.seen -= self.g.settings["public_idle_seconds"] + 1
        self.g.renew_leases()
        self.assertIs(self.g.ingress.media_owner(media), radio)
        self.edge.unbind_media.assert_not_called()

        radio.seen -= self.g.settings["lease_hours"] * 3600
        self.g.renew_leases()
        self.assertNotIn(PUBLIC_IP, self.g.radios)
        self.assertIsNone(self.g.ingress.media_owner(media))
        self.edge.unbind_media.assert_called_once_with(media)
        self.assertEqual(self.g.last["session_expired"]["lease_seconds"], self.g.settings["lease_hours"] * 3600)

    async def test_presence_keeps_registration_but_sweep_retires_idle_local_candidate(self):
        self.edge.renew_local = Mock(return_value=True)
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        peer = ("208.67.222.220", 40000)
        echo = b"       E"
        self.key(peer[0], self.route(PUBLIC_IP, echo), echo)
        prefix = bytes.fromhex("4453565420000000200001021234")
        self.g.receive("dv", prefix + b"\0" + bytes(12), peer, edge=self.edge)
        self.g.receive("dv", prefix + b"\x41" + bytes(12), peer, edge=self.edge)
        await radio.local_task
        radio.local_exchange.expires = time.monotonic() - 1
        self.reg()
        self.g.renew_leases()
        self.edge.retire_candidate.assert_called_once_with(peer, PUBLIC_IP)
        self.assertIs(self.g.radios[PUBLIC_IP], radio)
        self.assertIsNone(self.g.ingress.media_owner(peer))
        self.g.renew_leases()
        self.edge.retire_candidate.assert_called_once_with(peer, PUBLIC_IP)

    async def test_confirmed_listener_uses_radio_lease_through_quiet_periods(self):
        from terminal.protocols import parse_target
        from terminal.room import Room

        self.reg()
        self.key(PUBLIC_IP, self.route(PUBLIC_IP, b"       I"), b"       I")
        radio = self.g.radios[PUBLIC_IP]
        self.assertTrue(radio.public_confirmed)
        room = Room(self.g, parse_target("REF030 C"), ("127.0.0.1", 20001))
        self.g.rooms[room.name] = room
        room.state = "linked"
        room.members.add(radio)
        radio.room = room
        radio.seen -= self.g.settings["public_idle_seconds"] + 120
        self.g.renew_leases()
        self.assertIs(self.g.radios[PUBLIC_IP].room, room)
        radio.seen -= self.g.settings["lease_hours"] * 3600
        self.g.renew_leases()
        self.assertNotIn(PUBLIC_IP, self.g.radios)
        self.assertEqual(self.g.last["session_expired"]["target"], "REF030 C")
        room.close()

    async def test_guest_ptt_requires_issued_route_and_registration_identity(self):
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        self.assertTrue(radio.signals.empty())
        self.key(PUBLIC_IP, b"XLXPRV A", b"CQCQCQ  ")
        self.assertIsNone(radio.header)
        ur = b"       E"
        token = self.route(PUBLIC_IP, ur)
        self.key(PUBLIC_IP, token, ur, call=b"N1OTHER ")
        self.assertIsNone(radio.header)
        self.key(PUBLIC_IP, token, ur)
        self.assertIsNotNone(radio.header)
        self.assertEqual(radio.action[0], "echo")
        self.g.remove(PUBLIC_IP)
        self.reg()
        self.key(PUBLIC_IP, token, ur)
        self.assertIsNone(self.g.radios[PUBLIC_IP].header)

    async def test_moderation_reload_applies_to_existing_guest(self):
        self.reg()
        self.doc["rules"] = [dict(match="N0TEST", action="mute", reason="Test mute")]
        self.apply()
        self.assertEqual(self.g.policy(self.g.radios[PUBLIC_IP]), "mute")
        self.doc["rules"][0]["action"] = "ban"
        self.apply()
        self.assertNotIn(PUBLIC_IP, self.g.radios)
        self.reg()
        self.assertNotIn(PUBLIC_IP, self.g.radios)

    async def test_kick_and_ip_ban_require_the_actual_session_and_observed_wan_peer(self):
        self.g.config.write_bytes(self.g.last_good.read_bytes())
        self.g.receive("presence", presence(), (LAN_IP, 33445))
        self.reg()
        lan, remote = self.g.status()["sessions"]
        self.assertEqual((lan["radio_ip"], lan["internet_ip"]), (LAN_IP, ""))
        self.assertEqual((remote["radio_ip"], remote["internet_ip"]), ("", PUBLIC_IP))
        with self.assertRaisesRegex(ValueError, "No internet peer"):
            moderate_session(self.g, "ban-ip", dict(radio_ip=LAN_IP, session_id=lan["session_id"], hours=0))
        with self.assertRaisesRegex(ValueError, "observed peer"):
            update_rule(self.doc, "rule", dict(mode="ban", match=LAN_IP, hours=0, reason="test"))
        data = dict(radio_ip=PUBLIC_IP, session_id=remote["session_id"], hours="1")
        moderate_session(self.g, "kick", data)
        self.reg()
        with self.assertRaisesRegex(ValueError, "ended"):
            moderate_session(self.g, "ban-ip", data)
        data["session_id"] = self.g.radios[PUBLIC_IP].session_id
        moderate_session(self.g, "ban-ip", data)
        self.reg()
        self.assertEqual(set(self.g.radios), {LAN_IP})
        self.assertEqual(tomlkit.parse(self.g.config.read_text())["rules"][0]["match"], PUBLIC_IP)
        self.g.apply(self.g.config.read_text())
        self.reg()
        self.assertNotIn(PUBLIC_IP, self.g.radios)

    async def test_expiring_inhibit_and_radio_ban_can_be_revoked_independently(self):
        self.reg()
        terminal = self.g.radios[PUBLIC_IP].terminal
        update_rule(self.doc, "ban-radio", dict(callsign=terminal, hours=0))
        update_rule(self.doc, "rule", dict(match=terminal, mode="mute", hours=1, reason="test"))
        self.apply()
        self.reg()
        self.assertNotIn(PUBLIC_IP, self.g.radios)
        with self.assertRaisesRegex(ValueError, "specific"):
            update_rule(self.doc, "revoke", dict(match=terminal))
        update_rule(self.doc, "revoke", dict(match=terminal, mode="ban"))
        self.apply()
        self.reg()
        self.assertEqual(self.g.policy(self.g.radios[PUBLIC_IP]), "mute")
        self.assertTrue(self.g.status()["sessions"][0]["muted"])
        self.doc["rules"][0]["expires"] = 1
        self.apply()
        self.assertEqual(self.g.policy(self.g.radios[PUBLIC_IP]), "allow")
        self.assertFalse(self.g.status()["sessions"][0]["muted"])

    async def test_legacy_network_ban_cannot_match_a_private_radio_ip(self):
        self.doc["rules"] = [dict(match="10.0.0.0/8", action="ban", reason="test")]
        self.apply()
        self.g.receive("presence", presence(), (LAN_IP, 33445))
        self.assertIn(LAN_IP, self.g.radios)

    async def test_guest_dv_port_is_bound_once_after_verified_header(self):
        self.reg()
        radio = self.g.radios[PUBLIC_IP]
        token = self.route(PUBLIC_IP, b"       E")
        fields = bytes(3) + token + token[:7] + b"G" + b"       EN0TEST  TEST"
        first = header(b"\x12\x34", fields)
        translated = (PUBLIC_IP, 53719)
        other = (PUBLIC_IP, 50770)

        def recv(packet, peer):
            self.g.receive("dv", packet, peer, edge=self.edge)

        recv(first[:-2] + bytes(2), other)
        recv(first, (PUBLIC_IP, 53))
        self.assertFalse(radio.public_confirmed)
        self.assertEqual(radio.radio, (PUBLIC_IP, 40000))
        recv(first, translated)
        self.assertTrue(radio.public_confirmed)
        self.assertEqual(radio.radio, translated)
        end = first[:4] + b"\x20" + first[5:14] + b"\x40" + bytes(12)
        recv(end, other)
        self.assertIsNotNone(radio.header)
        recv(end, translated)
        self.assertIsNone(radio.header)
        recv(header(b"\x12\x35", fields), other)
        self.assertIsNone(radio.header)
        self.assertEqual(radio.radio, translated)
