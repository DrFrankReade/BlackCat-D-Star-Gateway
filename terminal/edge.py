"""Local station end of the radio-only SOCK_SEQPACKET link to the radio relay."""

import asyncio
import ipaddress
import os
from pathlib import Path
import socket
import stat
import struct

from .g3 import is_printable_field


# One record contains the leg, original UDP peer and one G3 datagram.
HEADER = struct.Struct("!B4sH")
LEGS = {1: "presence", 2: "route", 3: "dv"}
MAX_RECORD = HEADER.size + 56
EDGE_UID = 10001
PRESENCE = bytes.fromhex("0004000000000000")
REPEATER_QUERY = bytes.fromhex("0004100000000000")


def decode(record):
    if not HEADER.size < len(record) <= MAX_RECORD:
        return None
    leg_id, ip, port = HEADER.unpack_from(record)
    payload = record[HEADER.size :]
    leg = LEGS.get(leg_id)
    if not port:
        return None
    if leg == "presence":
        valid = len(payload) == 32 and payload[:8] == PRESENCE and is_printable_field(payload[8:])
    elif leg == "route":
        valid = (
            len(payload) == 16
            and payload[:8] in (PRESENCE, REPEATER_QUERY)
            and is_printable_field(payload[8:])
        )
    elif leg == "dv":
        valid = (len(payload), payload[:5]) in ((56, b"DSVT\x10"), (27, b"DSVT\x20")) and payload[
            8
        ] == 0x20
    else:
        return None
    return (leg, payload, (socket.inet_ntoa(ip), port)) if valid else None


class EdgeTransport:
    def __init__(self, edge, leg_id):
        self.edge = edge
        self.leg_id = leg_id

    def sendto(self, payload, peer):
        self.edge.send_record(self.leg_id, payload, peer)


class RadioEdge:
    def __init__(self, gateway, path, advertise):
        self.gateway = gateway
        self.path = Path(path)
        self.advertise = str(ipaddress.IPv4Address(advertise))
        self.loop = asyncio.get_running_loop()
        self.listener = self.channel = None
        self.sockets = {name: EdgeTransport(self, leg_id) for leg_id, name in LEGS.items()}

    def bind_media(self, peer):
        return self.send_record(4, b"BIND", peer)

    def unbind_media(self, peer):
        self.send_record(4, b"UNBIND", peer)

    def renew_local(self, peer):
        return self.send_record(4, b"LOCAL", peer)

    def retire_candidate(self, peer, control_ip):
        return self.send_record(4, b"RETIRE" + socket.inet_aton(control_ip), peer)

    def send_record(self, leg_id, payload, peer):
        channel = self.channel
        if channel is None:
            return False
        address, port = peer
        record = HEADER.pack(leg_id, socket.inet_aton(address), port) + payload
        try:
            channel.send(record)
            return True
        except BlockingIOError:
            # Media is lossy. Binding transitions require both sides to agree.
            if leg_id == 4 and payload in (b"BIND", b"UNBIND"):
                self.loop.call_soon(self.disconnect, channel)
        except OSError:
            # Finish the current radio callback before tearing down its session.
            self.loop.call_soon(self.disconnect, channel)
        return False

    @classmethod
    def from_env(cls, gateway):
        path = os.environ.get("GATEWAY_EDGE_SOCKET")
        ip = os.environ.get("GATEWAY_EDGE_ADVERTISE")
        if not (path or ip):
            return None
        if not (path and ip and os.path.isabs(path)):
            raise ValueError(
                "Configure both an absolute edge socket path and advertised IPv4 address"
            )
        edge = cls(gateway, path, ip)
        edge.start()
        return edge

    def start(self):
        parent = self.path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o022:
            raise ValueError("The station must own its edge directory and control writes to it")
        if os.path.lexists(self.path):
            old = self.path.lstat()
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
                raise ValueError("Edge socket path is occupied")
            self.path.unlink()
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            listener.setblocking(False)
            listener.bind(str(self.path))
            self.path.chmod(0o600)
            listener.listen(1)
            self.loop.add_reader(listener, self.accept)
        except BaseException:
            listener.close()
            raise
        self.listener = listener

    def accept(self):
        try:
            channel, _ = self.listener.accept()
        except BlockingIOError:
            return
        creds = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _, uid, _ = struct.unpack("3i", creds)
        if uid != EDGE_UID or self.channel is not None:
            channel.close()
            return
        channel.setblocking(False)
        self.channel = channel
        self.loop.add_reader(channel, self.receive)
        self.gateway.event("radio_edge_connected")

    def receive(self):
        try:
            # One extra byte detects truncated or oversized records.
            record = self.channel.recv(MAX_RECORD + 1)
        except BlockingIOError:
            return
        except OSError:
            record = b""
        if not record:
            self.disconnect()
            return
        packet = decode(record)
        if packet is not None:
            self.gateway.receive(*packet, edge=self)

    def disconnect(self, failed_channel=None):
        if self.channel is None or (
            failed_channel is not None and failed_channel is not self.channel
        ):
            return
        self.loop.remove_reader(self.channel)
        self.channel.close()
        self.channel = None
        for ip, radio in list(self.gateway.radios.items()):
            if radio.edge is self:
                self.gateway.remove(ip)
        self.gateway.event("radio_edge_disconnected")

    def close(self):
        self.disconnect()
        if self.listener is not None:
            self.loop.remove_reader(self.listener)
            self.listener.close()
            self.listener = None
            self.path.unlink(missing_ok=True)
