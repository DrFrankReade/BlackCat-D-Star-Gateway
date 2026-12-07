"""Priority playback of one console message on one terminal session."""

import asyncio
import time

from .g3 import END


# Long enough for the maximum five-minute PTT plus speech and radio turnaround.
ANNOUNCEMENT_TIMEOUT = 360


class RadioAnnouncement:
    def __init__(self, radio, text):
        self.radio = radio
        self.ready = False
        self.audio_task = None
        self.task = asyncio.create_task(self.deliver(text))

    def interrupt_for_ptt(self):
        if self.audio_task is self.radio.playback and self.audio_task and not self.audio_task.done():
            self.radio.interrupt_playback()

    def changing_endpoint(self):
        # Keep the established listener usable until the replacement is proved.
        self.ready = False
        self.interrupt_for_ptt()

    async def deliver(self, text):
        radio = self.radio
        try:
            async with asyncio.timeout(ANNOUNCEMENT_TIMEOUT):
                frames = await radio.gateway.render_announcement(text)
                await self.play_when_released(frames)
                radio.event("admin_announcement_sent", terminal=radio.terminal)
        except TimeoutError:
            radio.event("admin_announcement_expired", terminal=radio.terminal)
        except Exception as exc:
            radio.event("admin_announcement_error", terminal=radio.terminal, error=str(exc))
        finally:
            radio.announcement = None

    def preempt_downlink(self):
        radio = self.radio
        interrupted = radio.interrupt_playback()
        floor = radio.down
        if floor is not None:
            # Room.forward drops just this subscriber on its next slot. Other
            # listeners keep their floor, sequence numbers and normal EOT.
            radio.down_frame(floor, floor["slot"] or 0, END, True)
            return True
        return interrupted

    async def wait_for_receiver(self):
        radio = self.radio
        turnaround = radio.gateway.speech.settings["turnaround_ms"] / 1000
        while True:
            # A split-IP handset may be in the middle of proving a new port. An
            # Echo-only candidate is never an address for unsolicited speech.
            changing_peer = radio.public_session and radio.candidate_peer not in (None, radio.radio)
            if changing_peer:
                self.ready = False
                await asyncio.sleep(0.05)
                continue
            if not self.ready:
                # Reserve only a usable receiver, once speech is ready. A new
                # reflector call can no longer race us during radio turnaround.
                self.ready = True
                if self.preempt_downlink():
                    radio.last_release = time.monotonic()
            if radio.header or (radio.local_exchange and radio.local_exchange.active):
                await asyncio.sleep(0.05)
                continue
            remaining = radio.last_release + turnaround - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(remaining)

    async def play_when_released(self, frames):
        radio = self.radio
        while True:
            await self.wait_for_receiver()
            radio.playback = self.audio_task = asyncio.create_task(
                radio.play(radio.private_header(), frames, len(frames) % 21,
                           radio.gateway.speech.sender, b"ADMN", "admin_voice")
            )
            try:
                # Own cancellation here so expiry or disconnect can send EOT
                # on the original port before the child discards its cursor.
                await asyncio.shield(self.audio_task)
                return
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    self.interrupt_for_ptt()
                    raise
                # A half-duplex handset keyed during the message. Start again
                # after release so the operator can hear the complete warning.
