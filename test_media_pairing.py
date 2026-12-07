"""Return-path verification when CG-NAT gives the DV flow a separate IPv4 address."""

import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from terminal.admission import PublicIngress
from terminal.edge import PRESENCE
from terminal.g3 import END
from terminal.notices import display_cycle
from terminal.protocols import NULL_AMBE_FRAME
from terminal.radio import MAX_LOCAL_STREAMS, Radio, header


class SplitMediaCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.media = ("208.67.220.220", 55003)
        self.edge = Mock(advertise="198.51.100.10", sockets={"dv": Mock()})
        self.gateway = SimpleNamespace(
            settings={"stream_gap": 1, "tx_limit": 60, "startup": ""},
            allowed_my=lambda r, my: my == r.owner,
            event=Mock(), record=Mock(), link=Mock(),
            speech=SimpleNamespace(sender=b"K1GATE  "),
            local_streams=set(),
        )
        presence = bytes(8) + b"N0TEST BN0TEST  N0TEST H"
        self.radio = Radio(self.gateway, "208.67.222.222", presence, edge=self.edge, public_session=True)
        self.radio.notifier.cancel()
        self.addCleanup(self.radio.leave)
        self.stream = 0

    def key(self, ur, peer=None, route=None, my=b"N0TEST  ", flags=bytes(3)):
        self.stream += 1
        stream = self.stream.to_bytes(2, "big")
        route = route or self.radio.route(ur, False)
        fields = flags + route + route[:7] + b"G" + ur + my + b"ID52"
        packet = header(stream, fields)
        self.radio.receive("dv", packet, peer or self.media)
        return packet[:4] + b"\x20" + packet[5:14]

    def release(self, prefix, frames=0, peer=None):
        peer = peer or self.media
        for i in range(frames):
            self.radio.receive("dv", prefix + bytes([i % 21]) + bytes(12), peer)
        self.radio.receive("dv", prefix + bytes([0x40 | frames % 21]) + END, peer)


class MediaPairingTests(SplitMediaCase):
    async def test_admin_link_waits_for_verified_radio_and_end_of_its_call(self):
        self.radio.admin_tune("link", "REF030 C")
        self.gateway.link.assert_not_called()
        known_peer = (self.radio.control_ip, 40000)
        info = self.key(b"       I", peer=known_peer)
        self.assertTrue(self.radio.public_confirmed)
        self.radio.apply_pending()
        self.gateway.link.assert_not_called()
        self.release(info, peer=known_peer)
        await asyncio.sleep(0)  # The receive callback applies the tune on the next loop iteration.
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertIsNone(self.radio.pending_tune)

    async def test_admin_link_waits_while_radio_owns_the_reflector_floor(self):
        self.radio.public_confirmed = True
        room = Mock(state="linked", floor={"source": self.radio})
        self.radio.room = room
        self.radio.admin_tune("link", "REF030 C")
        self.gateway.link.assert_not_called()
        # Room.finish notifies the source, then clears its floor before yielding.
        self.radio.floor_ended()
        room.floor = None
        await asyncio.sleep(0)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertIsNone(self.radio.pending_tune)

    async def test_non_opted_in_same_room_reselection_still_uses_manual_pairing(self):
        room = Mock(state="linked", floor=None)
        room.name = "REF030 C"
        self.radio.room = room
        self.radio.public_confirmed = True
        self.radio.radio = self.media
        self.radio.last_dv = time.monotonic() - 31
        self.radio.start_talking = Mock(side_effect=AssertionError("Unverified microphone audio"))
        peer = (self.media[0], self.media[1] + 1)
        self.release(self.key(b"/REF030C", peer=peer), frames=21, peer=peer)
        await self.radio.proof_task
        packets = self.edge.sockets["dv"].sendto.call_args_list
        headers = [send.args[0] for send in packets if len(send.args[0]) == 56]
        self.assertEqual(len(headers), 1)
        self.assertEqual(headers[0][34:42], b"CQCQCQ  ")
        self.assertEqual(headers[0][50:54], b"PAIR")
        self.assertEqual(self.radio.radio, self.media)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()
        self.radio.start_talking.assert_not_called()

    async def test_pairing_reports_info_after_cq_and_bounds_downlink(self):
        self.release(self.key(b"CQCQCQ  "), frames=21)
        await self.radio.proof_task
        sends = self.edge.sockets["dv"].sendto.call_args_list
        self.assertEqual({c.args[1] for c in sends}, {self.media})
        self.assertEqual(sum(len(c.args[0]) for c in sends), 56 + 22 * 27)
        code = sends[0].args[0][42:50]
        self.assertRegex(code, rb"^V[0-9][A-Z]{5} $")
        self.assertFalse(self.radio.public_confirmed)
        self.assertTrue(self.radio.signals.empty())
        self.edge.bind_media.assert_not_called()

        peer = (self.media[0], self.media[1] + 1)
        self.key(code, peer=peer)
        self.assertFalse(self.radio.public_confirmed)
        self.key(code, route=self.radio.route(b"       I", False))
        self.assertFalse(self.radio.public_confirmed)
        self.release(self.key(code))
        self.edge.bind_media.assert_called_once_with(self.media)
        self.assertTrue(self.radio.public_confirmed)
        self.assertIsNone(self.radio.candidate_peer)
        self.assertEqual(self.radio.radio, self.media)
        self.assertEqual(self.radio.signals.get_nowait()[0], "info_idle")

    async def test_unbound_echo_returns_only_the_completed_input_stream(self):
        command = b"       E"
        token = self.radio.route(command, False)
        prefix = self.key(command, route=token)
        self.release(prefix, frames=2, peer=(self.media[0], self.media[1] + 1))
        self.assertIsNone(self.radio.local_task)
        payload = bytes(range(12))
        self.radio.receive("dv", prefix + b"\x02" + payload, self.media)
        self.radio.receive("dv", prefix + b"\x43" + END, self.media)
        await self.radio.local_task
        packets = [c.args for c in self.edge.sockets["dv"].sendto.call_args_list]
        self.assertEqual([peer for _, peer in packets], [self.media] * 3)
        self.assertEqual([len(data) for data, _ in packets], [56, 27, 27])
        self.assertEqual(packets[0][0][42:54], b"N0TEST  ECHO")
        self.assertEqual(packets[1][0][14:], b"\x02" + payload)
        self.assertEqual(packets[2][0][14:], b"\x43" + END)
        self.assertFalse(self.radio.public_confirmed)
        self.assertIsNone(self.radio.proof)
        self.edge.bind_media.assert_not_called()

        # A cached route can serve another paid request only at this same candidate.
        self.radio.rebind_challenge = None
        self.radio.next_local = 0
        self.release(self.key(command, route=token), frames=1)
        await self.radio.local_task
        self.assertEqual(self.edge.sockets["dv"].sendto.call_count, 6)
        self.radio.local_exchange.expires = 0
        self.key(command, route=token)
        self.assertIsNone(self.radio.candidate_peer)
        self.assertEqual(self.edge.sockets["dv"].sendto.call_count, 6)

    async def test_unbound_info_selects_whole_speech_or_display_within_budget(self):
        cycle = display_cycle("NOT LINKED")
        def render(event, room, *, compact=False):
            self.assertEqual((event, room), ("info_idle", ""))
            size = 16 if compact else 24
            return ([(i % 21, bytes([i]) * 9 + cycle[i % 21]) for i in range(size)],
                    "Unlinked.", "NOT LINKED", "")
        self.gateway.render_notice = AsyncMock(side_effect=render)
        for budget, size in ((24, 24), (20, 16), (9, 9)):
            self.radio.next_local = 0
            self.edge.sockets["dv"].sendto.reset_mock()
            self.release(self.key(b"       I"), frames=budget)
            await self.radio.local_task
            packets = [c.args[0] for c in self.edge.sockets["dv"].sendto.call_args_list]
            self.assertEqual(packets[0][42:54], b"K1GATE  INFO")
            self.assertEqual(len(packets), 2 + size)
            self.assertLessEqual(sum(map(len, packets)), 56 + (budget + 1) * 27)
            self.assertEqual([p[24:27] for p in packets[1:10]], cycle[:9])
            if budget == 9:
                self.assertEqual({p[15:24] for p in packets[1:-1]}, {NULL_AMBE_FRAME})
            else:
                self.assertGreater(len({p[15:24] for p in packets[1:-1]}), 10)
        self.assertFalse(self.radio.public_confirmed)
        self.assertTrue(self.radio.signals.empty())
        self.release(self.key(b"/REF030C"), frames=21)
        await self.radio.proof_task
        self.assertTrue(self.radio.proof.sent)
        self.assertIsNotNone(self.radio.local_exchange)
        self.assertFalse(self.radio.public_confirmed)

    async def test_only_completed_local_calls_renew_the_unverified_return_path(self):
        clock = Mock(wraps=time)
        start = time.monotonic()
        echo, info = b"       E", b"       I"
        frames = [(0, bytes(12))] * 9
        self.gateway.render_notice = AsyncMock(return_value=(frames, "Unlinked.", "NOT LINKED", ""))
        with patch("terminal.radio.time", clock):
            clock.monotonic.return_value = start
            route = self.radio.route(echo, False)
            self.release(self.key(echo, route=route), frames=1)
            await self.radio.local_task
            for elapsed, ur, token, count, suffix in (
                (390, info, b"OLDCACHE", 9, b"INFO"),
                (780, echo, route, 1, b"ECHO"),
            ):
                clock.monotonic.return_value = start + elapsed
                self.edge.sockets["dv"].sendto.reset_mock()
                self.release(self.key(ur, route=token), frames=count)
                await self.radio.local_task
                packets = self.edge.sockets["dv"].sendto.call_args_list
                self.assertEqual(len(packets), count + 2)
                self.assertEqual(packets[0].args[0][50:54], suffix)
                self.assertEqual({p.args[1] for p in packets}, {self.media})
                self.assertFalse(self.radio.public_confirmed)

            # An incomplete PTT near the idle limit cannot keep the route alive.
            clock.monotonic.return_value = start + 780 + 599
            prefix = self.key(echo, route=route)
            self.radio.receive("dv", prefix + b"\0" + bytes(12), self.media)
            clock.monotonic.return_value += 2
            self.release(prefix)
            self.assertIsNone(self.radio.candidate_peer)
            self.key(echo, route=route)
            self.assertIsNone(self.radio.candidate_peer)
            self.assertEqual(self.edge.sockets["dv"].sendto.call_count, 3)
            self.edge.unbind_media.assert_not_called()
        self.edge.bind_media.assert_not_called()

    async def test_new_dv_port_requires_a_fresh_lookup_after_local_inactivity(self):
        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic()
        new_peer = (self.media[0], self.media[1] + 1)
        echo = b"       E"
        with patch("terminal.radio.time", clock):
            cached = self.radio.route(echo, False)
            self.release(self.key(echo, route=cached), frames=1)
            await self.radio.local_task
            self.edge.sockets["dv"].sendto.reset_mock()
            clock.monotonic.return_value += 35
            self.release(self.key(echo, peer=new_peer, route=cached), frames=1, peer=new_peer)
            self.assertEqual(self.radio.candidate_peer, self.media)
            self.edge.sockets["dv"].sendto.assert_not_called()
            fresh = self.radio.route(echo, False)
            self.release(self.key(echo, peer=new_peer, route=fresh), frames=1, peer=new_peer)
            await self.radio.local_task
            self.assertEqual(self.radio.candidate_peer, new_peer)
            self.edge.unbind_media.assert_not_called()
            self.assertEqual({c.args[1] for c in self.edge.sockets["dv"].sendto.call_args_list},
                             {new_peer})
            self.assertFalse(self.radio.public_confirmed)

    async def test_unfinished_local_ptt_releases_its_slot_and_audio(self):
        command = b"       E"
        self.gateway.local_streams.update(range(MAX_LOCAL_STREAMS))
        self.key(command)
        self.assertIsNone(self.radio.local_exchange)
        self.gateway.local_streams.clear()
        prefix = self.key(command)
        self.radio.receive("dv", prefix + b"\0" + bytes(12), self.media)
        local = self.radio.local_exchange
        self.assertEqual(len(local.voice), 1)
        self.assertIn(self.radio, self.gateway.local_streams)
        local.last_frame -= self.gateway.settings["stream_gap"] + 1
        self.radio.check_local_input(local)
        self.assertFalse(local.active)
        self.assertFalse(local.voice)
        self.assertNotIn(self.radio, self.gateway.local_streams)
        self.radio.receive("dv", prefix + b"\x40" + END, self.media)
        self.assertIsNone(self.radio.local_task)

    async def test_short_incomplete_stale_and_wrong_identity_do_not_produce_output(self):
        ur = b"/REF030C"
        route = self.radio.route(ur, False)
        self.radio.rebind_challenge = route, time.monotonic() - 1
        self.key(ur, route=route)
        self.key(ur, my=b"W1OTHER ")
        self.assertIsNone(self.radio.candidate_peer)
        self.release(self.key(ur), frames=20)
        self.assertIsNone(self.radio.candidate_peer)
        prefix = self.key(ur)
        self.release(prefix, frames=30, peer=(self.media[0], 43212))
        self.assertIsNone(self.radio.proof_task)
        self.radio.proof.expires = 0
        self.release(prefix, frames=30)
        self.assertIsNone(self.radio.candidate_peer)
        self.edge.sockets["dv"].sendto.assert_not_called()
        self.assertFalse(self.radio.public_confirmed)
        self.gateway.link.assert_not_called()

    async def test_guesses_consume_the_challenge_and_replay_cannot_move_endpoint(self):
        self.release(self.key(b"/REF030C"), frames=21)
        await self.radio.proof_task
        code = self.radio.proof.code
        for index in range(3):
            self.key(f"V0GUESS{index}".encode())
        self.assertIsNone(self.radio.candidate_peer)
        self.key(code)
        self.assertFalse(self.radio.public_confirmed)
        self.assertIsNone(self.radio.candidate_peer)
        self.assertTrue(self.radio.signals.empty())

    async def test_link_runs_only_after_confirmation_release_and_split_binding_retires(self):
        self.gateway.settings["cowboy_linking"] = True
        self.release(self.key(b"/REF030C"), frames=25)
        await self.radio.proof_task
        code = self.radio.proof.code
        self.gateway.link.assert_not_called()
        token = b"SHARED2B"
        self.radio.remember_public_route(token, code, False, time.monotonic())
        prefix = self.key(code, route=token)
        self.assertTrue(self.radio.public_confirmed)
        self.gateway.link.assert_not_called()
        self.release(prefix)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.radio.last_dv -= 31
        local = (self.radio.control_ip, 41001)
        self.release(self.key(b"       I", peer=local), peer=local)
        self.assertEqual(self.radio.radio, local)
        self.edge.unbind_media.assert_called_once_with(self.media)


class DirectedReceiptTests(SplitMediaCase):
    terminal = b"N0TEST H"
    link = b"REF030CL"
    # These three RF flag octets were captured on the real ID-52 PLUS auto-reply.
    auto_flags = bytes.fromhex("06 00 00")

    async def asyncSetUp(self):
        self.enterContext(patch.dict(os.environ, DSTAR_AUTO_RECEIPT_TERMINAL=self.terminal.decode()))
        await super().asyncSetUp()
        self.gateway.allowed_my = lambda radio, my: my in (radio.owner, radio.terminal)
        self.gateway.ingress = Mock()
        self.first_eot = asyncio.Event()
        self.sent = []
        self.edge.sockets["dv"].sendto.side_effect = self.observe

    def observe(self, packet, peer):
        self.sent.append((packet, peer))
        if len(packet) == 27 and packet[14] & 0x40:
            self.first_eot.set()

    async def request_link(self, frames=84):
        self.request_route = self.radio.route(self.link, False)
        request = self.key(self.link, my=self.terminal, route=self.request_route)
        self.release(request, frames)
        self.assertIsNotNone(self.radio.proof_task)
        await asyncio.wait_for(self.first_eot.wait(), 3)
        first = self.sent[0][0]
        self.assertEqual(first[34:42], self.terminal)
        self.assertEqual(first[50:54], b"    ")
        self.assertRegex(first[42:50], rb"^[A-Z][0-9][A-Z]{5} $")
        return first[42:50]

    def reply(self, destination, **kwargs):
        return self.key(destination, my=self.terminal, flags=self.auto_flags, **kwargs)

    async def test_linked_terminal_reselects_after_port_change_without_upstream_audio(self):
        room = Mock(state="linked", floor=None)
        room.name = "REF030 C"
        self.gateway.link.side_effect = lambda radio, target: setattr(radio, "room", room)
        code = await self.request_link(frames=21)
        self.release(self.reply(code), frames=1)
        self.assertIs(self.radio.room, room)
        self.assertEqual(self.radio.radio, self.media)
        self.edge.bind_media.reset_mock()
        self.gateway.link.reset_mock()

        slash = b"/REF030C"
        moved = (self.media[0], self.media[1] + 1)
        self.radio.start_talking = Mock(return_value="voice")
        self.release(self.key(slash, my=self.terminal), frames=1)
        self.radio.start_talking.assert_called_once()
        self.assertEqual(room.enqueue.call_count, 2)
        self.radio.start_talking.reset_mock()
        room.enqueue.reset_mock()
        self.sent.clear()
        self.first_eot.clear()

        clock = Mock(wraps=time)
        clock.monotonic.return_value = self.radio.last_dv + 29
        with patch("terminal.radio.time", clock):
            premature = self.radio.route(slash, False)
            self.release(self.key(slash, route=premature, my=self.terminal, peer=moved), 21, moved)
            self.assertIsNone(self.radio.proof)
            clock.monotonic.return_value += 2
            self.release(self.key(slash, route=premature, my=self.terminal, peer=moved), 21, moved)
            self.assertIsNone(self.radio.proof)
            token = self.radio.route(slash, False)
            for ur, my, flags in ((b"CQCQCQ  ", self.terminal, bytes(3)),
                                  (slash, b"N0TEST  ", bytes(3)),
                                  (slash, self.terminal, self.auto_flags)):
                with self.subTest(ur=ur, my=my, flags=flags):
                    self.release(self.key(ur, route=token, my=my, flags=flags, peer=moved), 21, moved)
                    self.assertIsNone(self.radio.proof)
            self.release(self.key(slash, route=token, my=self.terminal, peer=moved), 21, moved)
            self.assertIsNotNone(self.radio.proof_task)
            await asyncio.wait_for(self.first_eot.wait(), 3)
            offer = self.sent[0][0]
            self.assertEqual(offer[34:42], self.terminal)
            self.assertEqual(offer[50:54], b"    ")
            self.assertEqual({peer for _, peer in self.sent}, {moved})
            code = offer[42:50]
            answer = self.reply(code, peer=moved)
            self.radio.receive("dv", answer + bytes(13), moved)
            self.assertEqual(self.radio.radio, self.media)
            self.gateway.link.assert_not_called()
            self.edge.bind_media.assert_not_called()
            self.edge.unbind_media.assert_not_called()
            self.radio.receive("dv", answer + b"\x41" + END, moved)
            self.edge.bind_media.assert_called_once_with(moved)
            self.edge.unbind_media.assert_called_once_with(self.media)
            self.assertEqual(self.radio.radio, moved)
            self.assertIs(self.radio.room, room)
            self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
            self.radio.start_talking.assert_not_called()
            room.enqueue.assert_not_called()
            self.release(self.key(slash, peer=moved, my=self.terminal), 1, moved)
            self.radio.start_talking.assert_called_once()

    async def test_previous_destination_then_current_nonce_links_on_matching_eot(self):
        self.enterContext(patch("terminal.radio.DIRECTED_RETRY_SECONDS", 0.25))
        code = await self.request_link()
        self.release(self.reply(self.link, route=self.request_route), frames=41)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()
        await self.radio.proof_task
        calls = [data for data, _ in self.sent if len(data) == 56]
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0][12:14], calls[1][12:14])
        for data in calls:
            self.assertEqual(data[15:18], bytes(3))
            self.assertEqual(data[34:54], self.terminal + code + b"    ")

        room = Mock(state="linked")
        room.name = "REF030 C"
        self.gateway.link.side_effect = lambda radio, target: setattr(radio, "room", room)
        self.radio.start_talking = Mock(side_effect=AssertionError("Receipt was transmitted upstream"))
        token = self.radio.route(code, False)
        answer = self.reply(code, route=token)
        self.radio.receive("dv", answer + bytes(13), self.media)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()
        self.radio.receive("dv", answer + b"\x41" + END, self.media)
        self.edge.bind_media.assert_called_once_with(self.media)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertTrue(self.radio.public_confirmed)
        self.assertEqual(self.radio.radio, self.media)

        # RS-MS3A may duplicate a header/EOT or emit a further automatic call.
        self.radio.receive("dv", answer + b"\x41" + END, self.media)
        self.release(self.reply(code, route=token), 41)
        # On the newly linked room, a normal slash-destination PTT would transmit audio.
        self.release(self.reply(b"/REF030C"), 41)
        self.edge.bind_media.assert_called_once_with(self.media)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.radio.start_talking.assert_not_called()
        room.enqueue.assert_not_called()

    async def test_directed_challenges_stay_within_request_packet_and_byte_budgets(self):
        self.enterContext(patch("terminal.radio.DIRECTED_RETRY_SECONDS", 0.25))
        frames = 21
        self.release(self.key(self.link, my=self.terminal), frames - 1)
        self.assertIsNone(self.radio.proof_task)
        self.assertFalse(self.sent)
        code = await self.request_link(frames)
        await self.radio.proof_task
        packets = [data for data, _ in self.sent]
        self.assertEqual({peer for _, peer in self.sent}, {self.media})
        self.assertEqual(sum(len(data) == 56 for data in packets), 2)
        self.assertEqual(sum(len(data) == 27 and bool(data[14] & 64) for data in packets), 2)
        self.assertLessEqual(len(packets), frames + 2)
        self.assertLessEqual(sum(map(len, packets)), 56 + (frames + 1) * 27)
        for data in packets:
            if len(data) == 56:
                self.assertEqual(data[34:54], self.terminal + code + b"    ")
            elif data[14] & 64:
                self.assertEqual(data[15:], END)
            else:
                self.assertEqual(data[15:24], NULL_AMBE_FRAME)
        self.assertFalse(self.radio.public_confirmed)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

    async def test_incomplete_spoofed_or_expired_automatic_replies_do_not_bind(self):
        code = await self.request_link()
        token = self.radio.route(code, False)
        # A second NAT port, another public IP, and the registration IP all
        # fail the media return-path check, even with the right UR and MY.
        for peer in ((self.media[0], self.media[1] + 1), ("9.9.9.10", self.media[1]),
                     (self.radio.control_ip, self.media[1])):
            with self.subTest(peer=peer):
                self.release(self.reply(code, peer=peer, route=token), frames=1, peer=peer)
                self.assertFalse(self.radio.public_confirmed)
                self.edge.bind_media.assert_not_called()

        for flags in (bytes(3), bytes.fromhex("06 00 01")):
            with self.subTest(flags=flags):
                self.release(self.key(code, route=token, my=self.terminal, flags=flags), frames=1)
                self.assertFalse(self.radio.public_confirmed)
        # The display of the owner's base callsign may match, but this is not
        # the terminal identity on the original request.
        self.release(self.key(code, route=token, my=b"N0TEST  ", flags=self.auto_flags), frames=1)
        self.assertFalse(self.radio.public_confirmed)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

        answer = self.reply(code, route=token)
        wrong_eot = answer[:12] + b"\x04\x00" + b"\x40" + END
        self.radio.receive("dv", wrong_eot, self.media)
        self.radio.receive("dv", answer + b"\x40" + END, (self.media[0], self.media[1] + 1))
        self.assertFalse(self.radio.public_confirmed)
        self.assertIsNotNone(self.radio.proof)
        self.radio.proof.expires = time.monotonic() - 1
        self.radio.receive("dv", answer + b"\x40" + END, self.media)
        self.assertFalse(self.radio.public_confirmed)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

    async def test_removal_cancels_second_challenge_and_consumes_no_more_credit(self):
        await self.request_link()
        pending = self.radio.proof_task
        count = len(self.sent)
        self.radio.leave()
        await asyncio.gather(pending, return_exceptions=True)
        self.assertEqual(len(self.sent), count)
        self.assertIsNone(self.radio.proof)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

    async def test_nonce_requires_fresh_lookup_and_correct_dv_destination(self):
        code = await self.request_link()
        stale = b"OLDTESTB"
        self.radio.remember_public_route(stale, code, False, self.radio.proof.first_sent_at - .01)
        self.release(self.reply(code, route=stale), 41)
        token = self.radio.route(code, False)
        wrong = code[:6] + (b"A" if code[6:7] != b"A" else b"B") + b" "
        self.release(self.reply(wrong, route=token), 41)
        self.assertFalse(self.radio.public_confirmed)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()
        self.release(self.reply(code, route=token), 41)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")

    async def test_contiguous_handset_receipt_can_exceed_the_inactivity_timeout(self):
        code = await self.request_link()
        self.gateway.settings["stream_gap"] = 0.2
        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic()
        with patch("terminal.radio.time", clock):
            prefix = self.reply(code)
            for index in range(41):
                clock.monotonic.return_value += .020
                self.radio.receive("dv", prefix + bytes([index % 21]) + bytes(12), self.media)
            self.gateway.link.assert_not_called()
            clock.monotonic.return_value += .020
            self.radio.receive("dv", prefix + b"\x54" + END, self.media)
            self.gateway.link.assert_called_once_with(self.radio, "REF030 C")

    async def test_late_frame_cannot_revive_interrupted_receipt(self):
        code = await self.request_link()
        clock = Mock(wraps=time)
        clock.monotonic.return_value = time.monotonic()
        with patch("terminal.radio.time", clock):
            prefix = self.reply(code)
            self.radio.receive("dv", prefix + bytes(13), self.media)
            clock.monotonic.return_value += self.gateway.settings["stream_gap"] + .01
            self.radio.receive("dv", prefix + b"\x01" + bytes(12), self.media)
            self.radio.receive("dv", prefix + b"\x42" + END, self.media)
            self.assertFalse(self.radio.public_confirmed)
            self.edge.bind_media.assert_not_called()
            self.gateway.link.assert_not_called()

    async def test_operator_unlink_cancels_pending_directed_link(self):
        code = await self.request_link()
        self.release(self.key(b"       U", my=self.terminal), 6)
        self.release(self.reply(code), 41)
        self.assertIsNone(self.radio.proof)
        self.assertFalse(self.radio.public_confirmed)
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

    async def test_operator_unlink_before_first_challenge_cancels_without_output(self):
        self.enterContext(patch("terminal.radio.DIRECTED_RETRY_SECONDS", 0.1))
        self.release(self.key(self.link, my=self.terminal), 21)
        pending = self.radio.proof_task
        proof = self.radio.proof
        self.assertIsNotNone(pending)
        self.assertIsNotNone(proof)
        other_peer = (self.media[0], self.media[1] + 1)
        self.release(self.key(b"       U", my=self.terminal, peer=other_peer), 6, peer=other_peer)
        self.release(self.key(b"       U", my=b"N0TEST  "), 6)
        self.release(self.key(b"       U", my=self.terminal, flags=self.auto_flags), 6)
        self.assertIs(self.radio.proof, proof)
        self.release(self.key(b"       U", my=self.terminal), 6)
        await asyncio.gather(pending, return_exceptions=True)
        self.assertIsNone(self.radio.proof)
        self.assertEqual(self.sent, [])
        self.edge.bind_media.assert_not_called()
        self.gateway.link.assert_not_called()

    async def test_nonce_lookup_by_other_terminal_behind_same_router_is_rejected(self):
        from station import Gateway

        ingress = self.gateway.ingress = PublicIngress()
        self.gateway.identity_policy = Mock(return_value="allow")
        self.edge.sockets["route"] = Mock()
        phone_control = (self.radio.control_ip, 33446)
        desktop_control = (self.radio.control_ip, 33445)
        ingress.add(self.radio, phone_control)
        desktop = Radio(self.gateway, desktop_control[0], PRESENCE + b"N0TEST BN0TEST  N0TEST T",
                        edge=self.edge, public_session=True)
        desktop.notifier.cancel()
        self.addCleanup(desktop.leave)
        ingress.add(desktop, desktop_control)
        code = await self.request_link()
        ingress.sync_media(self.radio, self.radio.radio)

        def lookup(peer):
            ingress.lookup(PRESENCE + code, peer, ingress.groups[peer[0]])
            packet, destination = self.edge.sockets["route"].sendto.call_args.args
            self.assertEqual(destination, peer)
            return bytes(packet[24:32])

        def deliver(token):
            self.stream += 1
            fields = self.auto_flags + token + token[:7] + b"G" + code + self.terminal + b"ID52"
            packet = header(self.stream.to_bytes(2, "big"), fields)
            prefix = packet[:4] + b"\x20" + packet[5:14]
            for data in (packet, prefix + bytes(13), prefix + b"\x41" + END):
                Gateway.public_dv(self.gateway, data, self.media, self.edge)

        foreign = lookup(desktop_control)
        self.assertIsNone(ingress.resolve(foreign, self.media, self.radio.terminal, code))
        deliver(foreign)
        ambiguous = lookup((phone_control[0], phone_control[1] + 1))
        self.assertIsNone(ingress.lookups[ambiguous].identity)
        deliver(ambiguous)
        self.assertIsNone(ingress.lookups[ambiguous].identity)
        self.assertFalse(self.radio.public_confirmed)
        other_control = ("9.9.9.10", phone_control[1])
        second_phone = Radio(self.gateway, other_control[0], PRESENCE + b"N0TEST BN0TEST  N0TEST H",
                             edge=self.edge, public_session=True)
        second_phone.notifier.cancel()
        self.addCleanup(second_phone.leave)
        ingress.add(second_phone, other_control)
        foreign = lookup(other_control)
        self.assertIsNone(ingress.resolve(foreign, self.media, self.radio.terminal, code))
        deliver(foreign)
        self.edge.bind_media.assert_not_called()
        own = lookup(phone_control)
        self.assertIs(ingress.resolve(own, self.media, self.radio.terminal, code), self.radio)
        deliver(own)
        self.assertTrue(self.radio.public_confirmed)
        self.assertFalse(desktop.public_confirmed)
        self.assertIs(ingress.media_owner(self.media), self.radio)
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertEqual(sum(len(p) == 56 for p, _ in self.sent), 1)

    async def test_other_terminal_still_uses_manual_pairing(self):
        phone = self.radio
        desktop_id = b"N0TEST T"
        self.radio = Radio(self.gateway, phone.control_ip, PRESENCE + b"N0TEST BN0TEST  " + desktop_id,
                           edge=self.edge, public_session=True)
        self.radio.notifier.cancel()
        self.addCleanup(self.radio.leave)
        self.release(self.key(self.link, my=desktop_id), frames=21)
        await self.radio.proof_task
        prompts = [data for data, _ in self.sent if len(data) == 56]
        self.assertEqual(len(prompts), 1)
        self.assertEqual(prompts[0][34:42], b"CQCQCQ  ")
        self.assertEqual(prompts[0][50:54], b"PAIR")
        self.release(self.key(prompts[0][42:50], my=desktop_id))
        self.gateway.link.assert_called_once_with(self.radio, "REF030 C")
        self.assertTrue(self.radio.public_confirmed)
        self.assertFalse(phone.public_confirmed)
