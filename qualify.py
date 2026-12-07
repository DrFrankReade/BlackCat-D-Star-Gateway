"""Exercise the real room scheduler and radio UDP egress on Linux loopback."""

import argparse
import asyncio
import json
import resource
import socket
import tempfile
from types import SimpleNamespace

from station import Gateway
from terminal import protocols as p
from terminal.room import Room


class Probe:
    def __init__(self, loop, ip, room):
        self.room = room
        self.rx = self.wrong = self.gaps = 0
        self.expected = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((ip, 40000))
        self.sock.setblocking(False)
        loop.add_reader(self.sock, self.drain)

    def drain(self):
        while True:
            try:
                data, _ = self.sock.recvfrom(2048)
            except BlockingIOError:
                return
            if len(data) == 56:
                self.expected = 0
            elif len(data) == 27 and not data[14] & 64:
                self.wrong += data[15] != self.room
                self.gaps += self.expected != data[14]
                self.expected = (data[14] + 1) % 21
                self.rx += 1


async def run(seconds, fanout):
    loop = asyncio.get_running_loop()
    with tempfile.TemporaryDirectory() as tmp:
        g = Gateway(
            SimpleNamespace(
                state=tmp,
                advertise="127.0.0.1",
                radio="127.1.1.1",
                terminal="N0CALL T",
                operator="N0CALL",
                callsign="N0CALL",
                config="gateway.toml",
                hosts="DStar_Hosts.example.json",
                database="",
            )
        )
        wire = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        g.sockets = {k: wire for k in ("presence", "route", "dv")}
        members = [200] + [16] * 15 + [15] * 4 if fanout == 500 else [fanout]
        probes, rooms = [], []
        for idx, n in enumerate(members):
            target = p.parse_target(f"REF{idx:03} A")
            room = Room(g, target, ("127.0.0.1", 1))
            room.state = "linked"
            rooms.append(room)
        for i in range(max(fanout, 1000)):
            ip = f"127.99.{i // 250}.{i % 250 + 1}"
            g.enrollment[ip] = dict(operator="N0CALL", terminal="N0CALL T")
            g.receive("presence", bytes(8) + b"N0CALL  N0CALL  N0CALL T", (ip, 20000))
            radio = g.radios[ip]
            radio.notifier.cancel()
            if i < fanout:
                idx = next(k for k in range(len(members)) if i < sum(members[: k + 1]))
                room = rooms[idx]
                radio.room = room
                room.members.add(radio)
                probes.append(Probe(loop, ip, idx))
        slots = 0
        for offset in range(0, seconds, 30):
            for room in rooms:
                room.begin(None, 1, p.build_rf_header(room.target, "N0CALL"))
            started = loop.time()
            batch = min(30, seconds - offset) * 50
            for i in range(batch):
                await asyncio.sleep(max(0, started + i * 0.02 - loop.time()))
                for idx, room in enumerate(rooms):
                    room.enqueue(None, i % 21, bytes([idx]) * 12)
            slots += batch
            await asyncio.sleep(0.3)
            for room in rooms:
                room.finish()
            # This benchmark isolates the scheduler and UDP fan-out.
            while not g.history.queue.empty():
                g.history.queue.get_nowait()
                g.history.queue.task_done()
            g.history.pending_frames = 0
            if offset % 300 == 0:
                print(
                    json.dumps(
                        dict(
                            elapsed_active_seconds=offset + batch / 50,
                            received=sum(p.rx for p in probes),
                            scheduler_p99_late_ms=g.status()["scheduler_p99_late_ms"],
                        )
                    ),
                    flush=True,
                )
        await asyncio.sleep(0.05)
        seen = sum(p.rx for p in probes)
        wrong = sum(p.wrong for p in probes)
        gaps = sum(p.gaps for p in probes)
        print(
            json.dumps(
                dict(
                    seconds=seconds,
                    registered=len(g.radios),
                    listeners=fanout,
                    rooms=len(rooms),
                    expected=slots * fanout,
                    received=seen,
                    sequence_gaps=gaps,
                    wrong_room=wrong,
                    scheduler_p99_late_ms=g.status()["scheduler_p99_late_ms"],
                    peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                )
            ),
            flush=True,
        )
        for probe in probes:
            loop.remove_reader(probe.sock)
            probe.sock.close()
        wire.close()
        return (
            seen == slots * fanout
            and wrong == 0
            and gaps == 0
            and g.status()["scheduler_p99_late_ms"] < 20
        )


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--listeners", type=int, choices=(500, 1000), default=500)
    args = ap.parse_args()
    raise SystemExit(0 if asyncio.run(run(args.seconds, args.listeners)) else 1)
