"""Private radio voice and slow-data status."""

import re

from .protocols import NULL_AMBE_FRAME, SLOW_DATA_IDLE, SLOW_DATA_SYNC

# Allow the complete operating instructions at the slowest supported voice speed.
EXPLICIT_LINK_SECONDS = 120

NOTICE_VARIABLES = {
    "speech": {"target": "Spoken reflector and module. Empty for events without a target."},
    "display": {"room": "Reflector and module as text, e.g. REF012 A. Empty for events without a target."},
}

NOTICE_GROUPS = {
    "Gateway connection": {
        "welcome": (
            "Gateway connection established. Link a reflector to begin communicating.",
            "GATEWAY CONNECTED",
        ),
        "connected": ("Gateway connection established.", "GATEWAY CONNECTED"),
        "idle": ("System not linked. Link to a reflector to begin communicating.", "NOT LINKED"),
    },
    "Reflector linking": {
        "linking": ("Linking to {target}.", "LINKING {room}"),
        "linked": ("Linked to {target}.", "LINKED {room}"),
        "explicit_linked": (
            "Linked to {target}. To transmit, set your radio's DIRECT INPUT [[ ˈɑːɹ ]] [[ pˈiː ]] "
            "[[ tˈiː ]] to TALK - that's the letters [[ tˈiː ]] [[ ˈeɪ ]] [[ ˈɛl ]] [[ kˈeɪ ]] "
            "for the outgoing call sign to transmit on the reflector.",
            "Set TO = TALK",
        ),
        "cowboy_link": (
            "Linked to {target} - Please repeat your last transmission.",
            "LINKED {room}",
        ),
        "unlinked": ("Reflector unlinked.", "REFLECTOR UNLINKED"),
        "unknown": ("Unknown reflector.", "UNKNOWN REFLECTOR"),
        "failed": ("Unable to link to {target}.", "NO REPLY {room}"),
        "refused": ("Link refused by {target}.", "LINK REFUSED"),
        "dropped": ("{target} disconnected us.", "DROPPED BY {room}"),
        "retry": ("Lost connection to {target}. Retrying.", "RETRYING {room}"),
        "restored": ("Reconnected to {target}.", "RESTORED {room}"),
        "offline": ("Reflector offline.", "REFLECTOR OFFLINE"),
    },
    "Transmissions": {
        "busy": ("Module busy.", "MODULE BUSY"),
        "limit": ("Transmit time limit.", "TX TIME LIMIT"),
        "disabled": ("Reflector access is disabled.", "ACCESS DISABLED"),
        "select": ("Select a reflector.", "SELECT A REFLECTOR"),
        "direct": ("Callsign routing is unavailable.", "CALLSIGN UNSUPPORTED"),
        "gateway_cq": ("Gateway C Q is unavailable.", "GATEWAY CQ UNAVAIL"),
    },
    "Repeater information": {
        "info_idle": ("D-Star terminal gateway. No reflector linked.", "NOT LINKED"),
        "info_linked": ("D-Star terminal gateway. Linked to {target}.", "LINKED {room}"),
        "info_linking": ("D-Star terminal gateway. Linking to {target}.", "LINKING {room}"),
        "info_retry": ("D-Star terminal gateway. Reconnecting to {target}.", "RETRYING {room}"),
    },
}
EVENTS = {event: templates for group in NOTICE_GROUPS.values() for event, templates in group.items()}

# The short fallback is deliberately specific to Repeater Information.
SHORT = {
    "info_linked": "Gateway linked.",
    "info_idle": "Gateway unlinked.",
    "info_linking": "Gateway linking.",
    "info_retry": "Gateway reconnecting.",
}


def display_cycle(text):
    if not re.fullmatch(r"[ -~]{1,20}", text):
        raise ValueError("Display requires 1–20 printable ASCII characters")
    raw = text.encode().ljust(20)
    slots = [SLOW_DATA_SYNC]
    for index in range(4):
        block = bytes([0x40 + index]) + raw[index * 5 : index * 5 + 5]
        for half in (block[:3], block[3:]):
            slots.append(bytes(a ^ b for a, b in zip(half, bytes.fromhex("704f93"))))
    return slots + [SLOW_DATA_IDLE] * 12


def render(speech, event, room, templates):
    spoken, display = templates[event]
    display = display.format(room=room)
    text = spoken.format(target=" ".join(speech.target_words(room)))
    error = ""
    audio = b""
    if speech.encoder and text:
        try:
            if event == "explicit_linked":
                audio = speech.render(text, room, max_seconds=EXPLICIT_LINK_SECONDS)
            else:
                audio = speech.render(text, room)
        except Exception as exc:
            error = str(exc)
        if event in SHORT and (len(audio) >= 750 * 9 or not audio):
            try:
                audio = speech.render(SHORT[event], "")
                text = SHORT[event]
                if len(audio) >= 750 * 9:
                    raise ValueError("Information fallback exceeds speech budget")
            except Exception as exc:
                error, audio = str(exc), b""
    return voice_frames(audio, display), text, display, error


def render_announcement(speech, text):
    """The console supplies literal speech, without status template substitutions."""
    audio = speech.render(text, "")
    if not audio or len(audio) % 9:
        raise ValueError("Speech synthesis produced no usable D-STAR audio.")
    return voice_frames(audio, "ADMIN MESSAGE")


def voice_frames(audio, display):
    cycle = display_cycle(display)
    count = max(len(audio) // 9, 42)
    return [
        (i % 21, (audio[9 * i : 9 * i + 9] or NULL_AMBE_FRAME) + cycle[i % 21])
        for i in range(count)
    ]
