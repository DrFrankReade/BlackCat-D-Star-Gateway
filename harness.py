"""Single-radio Icom G3 bench endpoint. All media stays on the local link."""

import argparse
import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import socket
from collections import Counter
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from speech import ROOT, TARGET, Speech


from terminal.g3 import END as END, MAX_FRAMES, PORTS, G3Endpoint, Receiver, pfcs

ECHO = b"REF012 A"


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Bench(G3Endpoint):
    def __init__(self, radio, advertised, log, radio_port=40000, speech=None, config_path=None):
        super().__init__(radio, advertised, radio_port)
        self.log = log
        self.counts = Counter()
        self.last = {}
        self.speech = speech
        self.config_path = Path(config_path) if config_path else None
        self.config_stamp = self.config_path.stat().st_mtime_ns if self.config_path else None
        self.routes = {}
        self.linked_target = ""
        self.preparing_speech = False

    async def bind(self, host, ports):
        loop = asyncio.get_running_loop()
        for leg, port in ports.items():
            transport, _ = await loop.create_datagram_endpoint(
                lambda: Receiver(self, leg), local_addr=(host, port), family=socket.AF_INET
            )
            self.sockets[leg] = transport

    def event(self, kind, **fields):
        record = dict(time=stamp(), event=kind, **fields)
        self.counts[kind] += 1
        self.last[kind] = {k: v for k, v in record.items() if k != "hex"}
        self.log.info(json.dumps(record))

    def send(self, leg, packet, peer):
        self.sockets[leg].sendto(packet, peer)
        self.event("tx_" + leg, peer=peer, hex=packet.hex())

    def receive(self, leg, data, peer):
        if peer[0] != self.radio[0]:
            self.counts["other_peer"] += 1
            return
        self.event("rx_" + leg, peer=peer, hex=data.hex())
        if leg == "route" or (leg == "dv" and len(data) == 56):
            self.refresh_config()
        if leg == "dv":
            self.media(data)
            return
        if len(data) != {"presence": 32, "route": 16}[leg] or data[2] & 0x80:
            self.event("unknown_control", leg=leg)
            return
        reply = bytearray(data)
        reply[2] |= 0x80
        reply[3] = 0
        if leg == "presence":
            self.event("registered", terminal=data[24:32].decode("ascii", "replace"))
            self.send(leg, reply + self.advertised, peer)
        else:
            field = data[8:]
            repeater = bool(data[2] & 0x10)
            route = self.local_route(field, repeater)
            accepted = route is not None
            reply[3] = 0 if accepted else 1
            self.event("lookup", target=data[8:].decode("ascii", "replace"),
                       repeater=repeater, accepted=accepted)
            dest = route or ECHO
            self.send(leg, reply[:8] + (ECHO if dest == ECHO else field) + dest[:7] + b"G" + dest +
                      (self.advertised if accepted else bytes(4)), peer)

    def refresh_config(self):
        if not self.config_path or self.header or (self.playback and not self.playback.done()):
            return
        try:
            stamp = self.config_path.stat().st_mtime_ns
            if stamp == self.config_stamp:
                return
            self.config_stamp = stamp
            speech = Speech.load(self.config_path)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
            self.event("config_error", error=str(exc))
            return
        self.speech = speech if speech.encoder else None
        if not self.speech:
            self.routes.clear()
            self.linked_target = ""
        self.event("config_reloaded", speech=bool(self.speech))

    def local_route(self, field, repeater):
        if field in (ECHO, b"/REF012A"):
            return ECHO
        if not self.speech or not all(32 <= ch <= 126 for ch in field) or not field.strip():
            return None
        value = field.decode()
        target = value[:6] + " " + value[6]
        if repeater:
            # Keep the selected repeater identity on the G3 leg, as for REF012 A.
            self.routes[field] = ("link", value) if TARGET.fullmatch(value) else ("gateway_cq", "")
            return field
        if value.endswith("L") and TARGET.fullmatch(target):
            action = ("link", target)
        elif value == "       L":
            action = ("link", self.speech.default_target)
        elif value in ("       U", "       I", "       E"):
            action = ({"U": "unlink", "I": "info", "E": "echo"}[value[-1]], "")
        elif value.strip() in ("HOTSPOT", "CQCQCQ"):
            action = ("talk", "")
        else:
            action = ("direct", "")
        # G3 may normalize UR to CQ. Return a distinct local RPT2 so cached
        # and interleaved lookups identify the intended action at actual PTT.
        digest = hashlib.sha256(bytes([repeater]) + field).hexdigest()[:6].upper()
        route = ("T" + digest + "B").encode()
        if self.routes.get(route, action) != action:
            return None
        self.routes[route] = action
        return route

    def expire(self):
        self.event("stream_timeout")
        self.reset_stream()

    def arm_timeout(self):
        if self.timeout:
            self.timeout.cancel()
        self.timeout = asyncio.get_running_loop().call_later(1.5, self.expire)

    def media(self, data):
        if len(data) not in (27, 56) or data[:4] != b"DSVT" or data[8] != 0x20:
            self.counts["unknown_dv"] += 1
            return
        if len(data) == 56 and data[4] == 0x10:
            self.receive_header(data)
        elif len(data) == 27 and data[4] == 0x20:
            self.receive_frame(data)

    def header_action(self, rpt2, ur):
        action = self.routes.get(rpt2)
        if action is None and self.speech and ur != b"CQCQCQ  ":
            # The IC-9700 can reuse a route issued before the bench restarted.
            if self.local_route(ur, False) == rpt2:
                action = self.routes.get(rpt2)
        if rpt2 == ECHO or ur in (ECHO, b"/REF012A"):
            return "echo", ""
        if action is None and self.speech and ur == b"CQCQCQ  ":
            destination = rpt2.decode("ascii", "replace")
            return ("link", destination) if TARGET.fullmatch(destination) else ("talk", "")
        return action

    def receive_header(self, data):
        if self.header == data:
            return
        # The bench reports CRC failures so a captured header remains available for diagnosis.
        rpt2, rpt1, ur, my = (data[i:i + 8].decode("ascii", "replace") for i in (18, 26, 34, 42))
        self.event("header", stream=data[12:14].hex(), rpt2=rpt2, rpt1=rpt1, ur=ur, my=my,
                   crc_ok=pfcs(data[15:54]) == data[54:])
        action = self.header_action(data[18:26], data[34:42])
        if action is None:
            self.event("unmapped_header")
            return
        if self.preparing_speech and self.playback:
            self.playback.cancel()
            self.preparing_speech = False
        elif self.playback and not self.playback.done():
            return
        if self.header:
            return
        self.header = data
        self.action = action
        self.arm_timeout()

    def receive_frame(self, data):
        if not self.header or data[12:14] != self.header[12:14]:
            return
        seq = data[14] & 0x1f
        if seq > 20:
            return

        action, target = self.action
        echo_audio = action == "echo" or (action == "talk" and self.linked_target)
        if data[14] & 0x40:
            if not echo_audio:
                self.finish_command(action, target, self.header)
            elif self.frames:
                self.playback = asyncio.create_task(self.echo(self.header, self.frames, seq))
            self.reset_stream()
        elif len(self.frames) >= MAX_FRAMES:
            self.event("echo_too_long")
            self.reset_stream()
        else:
            if echo_audio:
                self.frames.append((seq, data[15:]))
            self.arm_timeout()

    def finish_command(self, action, target, header):
        if action == "link":
            if target == ECHO.decode():
                self.linked_target = target
                outcome = "linked"
            else:
                outcome = "link_failed"
        elif action == "unlink":
            outcome = "unlinked" if self.linked_target else "not_linked"
            self.linked_target = ""
        elif action in ("talk", "info"):
            outcome = "linked" if self.linked_target else "not_linked"
            target = self.linked_target
        else:
            outcome = action
        reason = "Reflector transport unavailable." if outcome == "link_failed" else ""
        text = self.speech.message(outcome, target, reason)
        if outcome == "linked":
            text = (text + " " + self.speech.message("bench_suffix")).strip()
        self.event("announcement", outcome=outcome, target=target, text=text)
        if text:
            self.preparing_speech = True
            self.playback = asyncio.create_task(self.announce(header, text, target))

    async def announce(self, original, text, target):
        try:
            _, encoded = await asyncio.gather(
                asyncio.sleep(self.speech.settings["turnaround_ms"] / 1000),
                asyncio.to_thread(self.speech.render, text, target))
            self.preparing_speech = False
            frames = []
            for offset in range(0, len(encoded), 9):
                seq = len(frames) % 21
                slow = b"\x55\x2d\x16" if seq == 0 else b"\x16\x29\xf5"
                frames.append((seq, encoded[offset:offset+9] + slow))
            await self.play(original, frames, len(frames) % 21, self.speech.sender, b"INFO", "speech")
        except Exception as exc:
            self.preparing_speech = False
            self.event("speech_error", error=str(exc))

    async def status(self, reader, writer):
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 2)
            path = request.split(b"\r\n", 1)[0].split()
            ok = len(path) == 3 and path[:2] in ([b"GET", b"/"], [b"GET", b"/status"])
            body = json.dumps(dict(mode="local echo", pid=os.getpid(), radio=self.radio,
                                   local_link=self.linked_target, speech=bool(self.speech),
                                   counts=self.counts, last=self.last), indent=2).encode() if ok else b"{}"
            code = b"200 OK" if ok else b"404 Not Found"
            writer.write(b"HTTP/1.1 " + code + b"\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass
        finally:
            writer.close()

    def close(self):
        self.reset_stream()
        if self.playback:
            self.playback.cancel()
        for transport in self.sockets.values():
            transport.close()


async def serve(args):
    Path(args.logs).mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("bench")
    log.setLevel(logging.INFO)
    log.addHandler(RotatingFileHandler(Path(args.logs) / "packets.jsonl", maxBytes=8_000_000,
                                       backupCount=3, encoding="utf-8"))
    speech = Speech.load(args.config)
    if speech.encoder and speech.message("not_linked"):
        await asyncio.to_thread(speech.render, speech.message("not_linked"))
    bench = Bench(args.radio, args.advertise, log, speech=speech if speech.encoder else None,
                  config_path=args.config)
    try:
        await bench.bind(args.bind, PORTS)
        server = await asyncio.start_server(bench.status, args.status_bind, 8073)
        bench.event("ready", bind=args.bind, advertise=args.advertise, ports=PORTS)
        print(f"Listening on {args.bind} for {args.radio}. Status on {args.status_bind}:8073", flush=True)
        async with server:
            await server.serve_forever()
    finally:
        bench.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="192.0.2.10")
    parser.add_argument("--advertise", default="192.0.2.10")
    parser.add_argument("--radio", default="192.0.2.20")
    parser.add_argument("--status-bind", default="127.0.0.1")
    parser.add_argument("--logs", default="logs")
    parser.add_argument("--config", default=ROOT / "gateway.toml")
    args = parser.parse_args()
    for address in (args.bind, args.advertise, args.radio, args.status_bind):
        ipaddress.IPv4Address(address)
    try:
        asyncio.run(serve(args))
    except KeyboardInterrupt:
        pass
