"""Per-transmission state when a public terminal has a separate DV endpoint."""

import asyncio
from dataclasses import dataclass, field
import secrets
import string

from .g3 import G3Header
from .notices import display_cycle
from .protocols import NULL_AMBE_FRAME


AUTO_REPLY_FLAGS = b"\x06\x00\x00"


@dataclass
class MediaProof:
    """Verify the proposed return address before binding it to a reflector."""

    peer: tuple
    stream: bytes
    my: bytes
    request: tuple
    expires: float
    frames: int = 0
    code: bytes = b""
    sent: bool = False
    guesses: set = field(default_factory=set)
    directed: bool = False
    first_sent_at: float = 0.0
    receipt: G3Header | None = None
    receipt_deadline: float = 0.0
    receipt_limit: float = 0.0

    def matches_sender(self, call, peer):
        return self.peer == peer and self.my == call.my

    def superseded_by(self, call, peer, request):
        """A new operator selection can cancel an outstanding automatic link."""
        if not self.directed or call.flags != bytes(3) or not self.matches_sender(call, peer):
            return False
        return request[0] == "unlink" or (request[0] in ("link", "select") and request != self.request)

    def matches_lookup(self, field, repeater, issued_at):
        return (self.sent and self.code == field and not repeater
                and (not self.directed or issued_at >= self.first_sent_at))

    def issue_code(self):
        # A stock handset returns this caller in UR. Keep a valid callsign
        # shape and a trailing blank for the eighth (module) column.
        letters = string.ascii_uppercase
        first = secrets.choice(letters) if self.directed else "V"
        suffix = "".join(secrets.choice(letters) for _ in range(5))
        self.code = f"{first}{secrets.randbelow(10)}{suffix} ".encode("ascii")

    def accept_directed_receipt(self, call, now, route_expires, settings, released):
        """Bind only after the same automatic reply reaches end-of-transmission."""
        if call.flags != AUTO_REPLY_FLAGS or call.stream == self.stream:
            return False
        if released:
            return call == self.receipt and now < self.receipt_deadline
        if self.receipt is None or now >= self.receipt_deadline:
            self.receipt = call
            self.receipt_limit = min(route_expires, self.expires, now + settings["tx_limit"])
            self.extend_receipt(now, settings["stream_gap"])
        return False

    def extend_receipt(self, now, gap):
        self.receipt_deadline = min(self.receipt_limit, now + gap)

    def command_on_release(self):
        # A confirmation PTT may complete a command, but never becomes
        # reflector voice or an echo of the handset's automatic payload.
        if self.request[0] == "select":
            return "paired_select", self.request[1]
        if self.request[0] in ("info", "link", "shortcut", "unlink"):
            return self.request
        return "info", ""


@dataclass
class LocalExchange:
    """One private Echo or Info PTT, which may earn a local-only reply lease."""

    peer: tuple
    expires: float
    header: G3Header
    command: str
    started: float
    last_frame: float
    established: bool = False
    frames: int = 0
    voice: list = field(default_factory=list)
    active: bool = True
    timer: asyncio.TimerHandle | None = None

    def busy_or_duplicate(self, call, now, gap):
        idle = now - self.last_frame
        return (self.active and idle < gap) or (self.header == call and idle < 0.5)

    def deadline(self, settings):
        return min(self.last_frame + settings["stream_gap"], self.started + settings["tx_limit"])

    def finish_input(self):
        self.active = False
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def has_reply_budget(self):
        # Nine frames carry a complete text message; Echo can return a single slot.
        return self.frames >= (1 if self.command == "echo" else 9)

    async def render_info(self, render_notice, room):
        """Choose the richest notice that fits the frames this PTT paid for."""
        event = "info_" + (room.state if room else "idle")
        target = room.name if room else ""
        frames, _, display, _ = await render_notice(event, target)
        if len(frames) <= self.frames:
            return frames, display, "full"
        frames, _, display, _ = await render_notice(event, target, compact=True)
        if len(frames) <= self.frames:
            return frames, display, "compact"
        cycle = display_cycle(display)
        frames = [(i, NULL_AMBE_FRAME + slow) for i, slow in enumerate(cycle[:self.frames])]
        return frames, display, "display_only"
