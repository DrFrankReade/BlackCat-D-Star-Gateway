"""Match public G3 registrations, route lookups and voice endpoints across NAT."""

import base64
from collections import OrderedDict
from dataclasses import dataclass, replace
import re
import secrets
import time

from .edge import PRESENCE
from .g3 import is_printable_field
from .radio import destination_action


# The station and terminal fields carry the callsign in seven columns, plus
# an optional module. Login uses the common callsign, independent of module.
PUBLIC_CALL = re.compile(rb"(?=[A-Z0-9/]*[A-Z])(?=[A-Z0-9/]*[0-9])[A-Z0-9]+(?:/[A-Z0-9]+)*")
LOOKUP_SECONDS = 10


def public_identity(data):
    if len(data) != 32 or data[:8] != PRESENCE:
        return None
    owner = data[16:24].rstrip(b" ")
    if len(owner) > 7 or not PUBLIC_CALL.fullmatch(owner):
        return None
    base = owner.ljust(7, b" ")
    for field in (data[8:16], data[24:32]):
        if field[:7] != base or field[7:8] not in b" ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            return None
    return owner.decode("ascii"), data[24:32].rstrip(b" ").decode("ascii")


@dataclass
class Lookup:
    control_ip: str
    field: bytes
    repeater: bool
    issued: float
    identity: tuple | None
    registration_limit: int

    def matches_cached_command(self, radio, ur):
        if self.field != ur:
            return False
        if self.identity is None:
            return self.control_ip == radio.control_ip
        return self.identity == (radio.owner, radio.terminal)


def radio_for_anonymous_lookup(group, lookup, my, media_owner):
    """Match MY against registrations that existed when the route was issued."""
    base = my[:7].rstrip() if len(my) == 8 else my
    eligible = [
        radio for radio in group.values()
        if radio.registration_id <= lookup.registration_limit and radio.owner in (my, base)
    ]
    # An exact terminal (including its module) wins over a shared operator call.
    candidates = [radio for radio in eligible if radio.terminal == my] or eligible
    if media_owner in candidates:
        return media_owner
    return candidates[0] if len(candidates) == 1 else None


class PublicIngress:
    """Resolve anonymous G3 lookups when a NAT serves several terminal identities."""

    def __init__(self):
        self.groups = {}
        self.last_registration = 0
        self.lookups = OrderedDict()
        self.media = {}

    def add(self, radio, peer):
        radio.control_peer = peer
        self.last_registration += 1
        radio.registration_id = self.last_registration
        radio.indexed_candidate = None
        self.groups.setdefault(peer[0], {})[radio.owner, radio.terminal] = radio

    def remove(self, radio):
        group = self.groups[radio.control_ip]
        del group[radio.owner, radio.terminal]
        if not group:
            del self.groups[radio.control_ip]
        self.retire_candidate(radio)
        if self.media.get(radio.radio) is radio:
            del self.media[radio.radio]

    def lookup(self, packet, peer, group):
        if len(packet) != 16 or packet[:8] not in (PRESENCE, b"\x00\x04\x10" + bytes(5)):
            return
        field = packet[8:]
        if not is_printable_field(field) or not field.strip():
            return
        # The lookup contains UR only. Some clients reuse the presence source
        # port, others use a separate mapping. In the latter case defer choosing
        # the radio until its header supplies MY and the observed DV endpoint.
        matches = [r for r in group.values() if r.control_peer == peer]
        radio = next(iter(group.values())) if len(group) == 1 else None
        if len(matches) == 1:
            radio = matches[0]
        transport = radio or next(iter(group.values()))
        now = time.monotonic()
        repeater = bool(packet[2] & 16)
        if radio and repeater and radio.bound_repeater_route(field):
            # The IC-9700 checks the named repeater before sending any DV.
            # This reply is private to the already-bound radio. Never add it to
            # the challenge index used to admit or move a voice endpoint.
            radio.seen = now
            self.reply_lookup(transport, packet, peer, field)
            return
        prefix = base64.b32encode(secrets.token_bytes(5))[:7]
        gateway = prefix + b"G"
        reflector_lookup = (repeater and transport.gateway.settings.get("cowboy_linking", False)
                            and destination_action(field.decode("ascii"), True)[0] == "select")
        if reflector_lookup and gateway == field[:7] + b"G":
            # The conventional gateway name conveys no proof of receiving the reply.
            return
        route = field if reflector_lookup else prefix + b"B"
        token = route + gateway if reflector_lookup else route
        if token in self.lookups:
            return
        identity = (radio.owner, radio.terminal) if radio else None
        self.lookups[token] = Lookup(peer[0], field, repeater, now, identity, self.last_registration)
        if len(self.lookups) > 16384:
            self.lookups.popitem(last=False)
        if radio:
            radio.remember_public_route(token, field, repeater, now)
            radio.seen = now
        self.reply_lookup(transport, packet, peer, route, gateway)

    @staticmethod
    def reply_lookup(transport, packet, peer, route, gateway=None):
        reply = bytearray(packet)
        reply[2] |= 0x80
        transport.send("route", reply + (gateway or route[:7] + b"G") + route + transport.advertised, peer)

    def header_route(self, header, peer):
        # Named repeater answers keep the destination in RPT2 and carry the
        # challenge in RPT1. Match both wire fields as one internal route key.
        # Keep the original packet intact for RF validation and media delivery.
        named = header.packet[18:34]
        owner = self.media.get(peer)
        if named in self.lookups or (owner and named in owner.routes):
            return replace(header, route=named)
        return header

    def retire_candidate(self, radio):
        peer = radio.indexed_candidate
        radio.indexed_candidate = None
        if peer is None or self.media.get(peer) is not radio:
            return
        if radio.public_confirmed and radio.radio == peer:
            return
        del self.media[peer]
        radio.edge.retire_candidate(peer, radio.control_ip)

    def media_owner(self, peer, *, replacing=False):
        radio = self.media.get(peer)
        if radio and not ((radio.public_confirmed and radio.radio == peer) or radio.candidate_peer == peer):
            if not replacing and radio.indexed_candidate == peer:
                self.retire_candidate(radio)
            return None
        return radio

    def resolve(self, token, peer, my, ur):
        """Choose the session for a header without moving its media binding."""
        # A fresh header can reclaim this exact socket. Let sync_media replace
        # its old index without retiring the relay candidate it just obtained.
        owner = self.media_owner(peer, replacing=True)
        lookup = self.lookups.get(token)
        local = owner and owner.cached_local_command(peer, my, ur)
        if local and lookup and not lookup.matches_cached_command(owner, ur):
            return None
        if owner and (local or token in owner.routes):
            radio = owner
        elif lookup:
            radio = self._lookup_radio(lookup, token, peer, my, owner)
        else:
            return None
        if radio is None or (owner is not None and radio is not owner):
            return None
        # A header naming a second registered terminal cannot borrow the first
        # terminal's cached route, even when both use the same public address.
        named_terminal = self.groups[radio.control_ip].get((my[:7].rstrip(), my))
        return radio if named_terminal is None or named_terminal is radio else None

    def _lookup_radio(self, lookup, token, peer, my, owner):
        group = self.groups.get(lookup.control_ip, {})
        radio = group.get(lookup.identity)
        if time.monotonic() - lookup.issued > LOOKUP_SECONDS:
            # Only the attributed radio on its own control IP can reuse this
            # lookup after expiry. A new cellular endpoint needs a fresh route.
            if radio is None or peer[0] != lookup.control_ip or token not in radio.routes:
                return None
        if lookup.identity is None:
            return radio_for_anonymous_lookup(group, lookup, my, owner)
        if radio is None or radio.registration_id > lookup.registration_limit:
            return None
        return radio

    def deliver_header(self, radio, header, peer):
        """Deliver an admitted header, then index the endpoint accepted by the radio."""
        local = radio.cached_local_command(peer, header.callsign, header.ur)
        lookup = None if local else self.lookups.get(header.route)
        if lookup and header.route not in radio.routes:
            if not radio.remember_public_route(header.route, lookup.field, lookup.repeater, lookup.issued):
                return
        old_peer = radio.radio
        radio.receive_validated_header(header, peer)
        self.sync_media(radio, old_peer)
        if lookup and (radio.header == header.packet or radio.candidate_peer == peer):
            lookup.identity = (radio.owner, radio.terminal)

    def sync_media(self, radio, old_peer):
        peers = {radio.radio} if radio.public_confirmed else set()
        candidate = radio.candidate_peer
        if candidate:
            peers.add(candidate)
        if radio.indexed_candidate != candidate:
            self.retire_candidate(radio)
        if old_peer not in peers and self.media.get(old_peer) is radio:
            del self.media[old_peer]
        for peer in peers:
            self.media[peer] = radio
        radio.indexed_candidate = candidate
