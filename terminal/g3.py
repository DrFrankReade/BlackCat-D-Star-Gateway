"""Icom G3 datagrams, stream lifecycle, and paced playback shared by both endpoints."""

import asyncio
from dataclasses import dataclass
import os
import secrets
import socket
import time

PORTS = {"presence": 12346, "route": 12345, "dv": 40000}
END = bytes.fromhex("55 c8 7a 00 00 00 00 00 00 25 1a c6")
MAX_FRAMES = 1500
FRAME_PERIOD = 0.020


def wait_for_frame(deadline):
    # Python 3.11+ time.sleep uses a high-resolution waitable timer on Windows.
    # Wait in a worker so UDP and status requests keep running on the event loop.
    remaining = deadline - time.perf_counter()
    if remaining > 0:
        time.sleep(remaining)


def pfcs(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return (crc ^ 0xFFFF).to_bytes(2, "little")


def is_printable_field(field: bytes) -> bool:
    return all(0x20 <= byte <= 0x7E for byte in field)


def frame_sequence(flags: int) -> int | None:
    """DV sequences run from 0 to 20. Bit 6 marks the end of the stream."""
    seq = flags & 0x1F
    if flags & 0xA0 or seq > 20:
        return None
    return seq


@dataclass(frozen=True, slots=True)
class G3Header:
    """An incoming G3 voice header. Keep RF callsigns padded for wire comparisons."""

    packet: bytes
    stream: bytes
    flags: bytes
    route: bytes
    ur: bytes
    my: bytes

    @classmethod
    def from_datagram(cls, data):
        if (len(data) != 56 or data[:4] != b"DSVT" or data[4] != 0x10
                or data[8] != 0x20 or data[14] != 0x80):
            return None
        return cls(data, data[12:14], data[15:18], data[18:26], data[34:42], data[42:50])

    @property
    def callsign(self):
        # Public ingress looks up a possible owner before validating the RF fields.
        return self.my.decode("ascii", errors="replace").strip()

    def valid_rf(self):
        return is_printable_field(self.packet[18:54]) and pfcs(self.packet[15:54]) == self.packet[54:]


class Receiver(asyncio.DatagramProtocol):
    def __init__(self, endpoint, leg):
        self.endpoint = endpoint
        self.leg = leg

    def datagram_received(self, data, peer):
        self.endpoint.receive(self.leg, data, peer)

    def error_received(self, exc):
        self.endpoint.event("socket_error", leg=self.leg, error=str(exc))


@dataclass(slots=True)
class _PlayingStream:
    prefix: bytes
    peer: tuple
    next_sequence: int = 0

    def end_packet(self, sequence):
        return self.prefix + bytes([sequence | 0x40]) + END


class G3Endpoint:
    def __init__(self, radio, advertised, radio_port=40000):
        self.radio = (radio, radio_port)
        self.advertised = socket.inet_aton(advertised)
        self.sockets = {}
        self.header = None
        self.frames = []
        self.timeout = None
        self.playback = None
        self.private_stream = None
        self.action = None

    def event(self, kind, **fields):
        raise NotImplementedError

    def send(self, leg, packet, peer):
        self.sockets[leg].sendto(packet, peer)

    def reset_stream(self):
        if self.timeout:
            self.timeout.cancel()
        self.timeout = None
        self.header = None
        self.frames = []
        self.action = None

    async def echo(self, original, frames, end_seq):
        await asyncio.sleep(0.45)
        await self.play(original, frames, end_seq, original[42:50], b"ECHO", "echo")

    def interrupt_playback(self):
        """End the current private stream before another DV header takes its place."""
        if self.playback is None or self.playback.done():
            return False
        self.playback.cancel()
        stream = self.private_stream
        if stream is None:
            return False  # Still in radio turnaround. No header went out.
        self.private_stream = None
        self.send("dv", stream.end_packet(stream.next_sequence), stream.peer)
        return True

    async def play(self, original, frames, end_seq, sender, suffix, kind,
                   *, peer=None, header_repeats=5):
        peer = self.radio if peer is None else peer
        stream = (1 + secrets.randbelow(65535)).to_bytes(2, "big")
        if stream == original[12:14]:
            stream = (int.from_bytes(stream, "big") % 65535 + 1).to_bytes(2, "big")
        prefix = b"DSVT" + bytes.fromhex("10 00 00 00 20 00 01 02") + stream
        fields = bytes(3) + original[18:34] + b"CQCQCQ  " + sender + suffix
        header = prefix + b"\x80" + fields + pfcs(fields)
        self.event(kind + "_start", frames=len(frames), stream=stream.hex())
        for _ in range(header_repeats):
            self.send("dv", header, peer)
        outgoing = _PlayingStream(prefix[:4] + b"\x20" + prefix[5:], peer)
        if asyncio.current_task() is self.playback:
            self.private_stream = outgoing
        try:
            await self.play_frames(outgoing, frames, end_seq, kind)
        finally:
            if self.private_stream is outgoing:
                self.private_stream = None

    async def play_frames(self, outgoing, frames, end_seq, kind):
        started = deadline = previous = time.perf_counter()
        max_gap = 0.0
        for sequence, payload in frames:
            sent_at = time.perf_counter()
            max_gap = max(max_gap, sent_at - previous)
            previous = sent_at
            self.send("dv", outgoing.prefix + bytes([sequence]) + payload, outgoing.peer)
            outgoing.next_sequence = (sequence + 1) % 21
            # Stay on the stream clock. After a stall, limit catch-up to 2 ms per slot.
            deadline = max(deadline + FRAME_PERIOD, sent_at + FRAME_PERIOD - 0.002)
            if os.name == "nt":
                await asyncio.to_thread(wait_for_frame, deadline)
            else:
                await asyncio.sleep(max(0, deadline - time.perf_counter()))
        ended = time.perf_counter()
        self.send("dv", outgoing.end_packet(end_seq), outgoing.peer)
        self.event(
            kind + "_end",
            frames=len(frames),
            mean_slot_ms=round((ended - started) * 1000 / len(frames), 2),
            max_gap_ms=round(max(max_gap, ended - previous) * 1000, 2),
        )
