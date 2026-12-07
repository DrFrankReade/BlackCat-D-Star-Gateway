"""Shared validation and persistence helpers for station moderation rules."""

import ipaddress
import time

from .config import TERMINAL
from .protocols import parse_target


ANNOUNCEMENT_MAX_CHARS = 120


def announcement_text(value):
    """Accept one short line of literal speech from either management entry point."""
    if not isinstance(value, str) or not value.isprintable() or not value.strip():
        raise ValueError("Enter a single line of text for the announcement.")
    text = value.strip()
    if len(text) > ANNOUNCEMENT_MAX_CHARS:
        raise ValueError(f"Keep the announcement to {ANNOUNCEMENT_MAX_CHARS} characters or fewer.")
    return text


def callsign_match(value):
    key = value.strip().upper()
    if not TERMINAL.fullmatch(key):
        raise ValueError("Select a terminal or operator callsign")
    return key


def reflector_match(host):
    target = parse_target(host)
    if host.strip().upper() != target.name:
        raise ValueError("Select a six-character reflector name")
    return "REFLECTOR:" + target.name


def revoke(doc, match, mode=None):
    matches = [r for r in doc.get("rules", []) if r["match"].strip().upper() == match]
    if mode is None and len({r["action"] for r in matches}) > 1:
        raise ValueError("Select the specific moderation action to revoke")
    doc["rules"] = [
        rule
        for rule in doc.get("rules", [])
        if rule["match"].strip().upper() != match or (mode is not None and rule["action"] != mode)
    ]


def set_rule(doc, match, action, hours, reason):
    hours = int(hours)
    if not 0 <= hours <= 87600:
        raise ValueError("Invalid expiry hours")
    revoke(doc, match, action)
    doc["rules"].append(
        dict(
            match=match,
            action=action,
            reason=reason,
            expires=time.time() + hours * 3600 if hours else 0,
        )
    )


def update_rule(doc, action, data):
    if action == "ban-radio":
        set_rule(doc, callsign_match(data["callsign"]), "ban", data["hours"], "Admin radio ban")
    elif action == "block-reflector":
        set_rule(doc, reflector_match(data["host"]), "block", data["hours"], "Admin reflector block")
    elif action == "revoke":
        mode = data.get("mode")
        if mode is not None and mode not in ("ban", "mute", "block"):
            raise ValueError("Unknown moderation action")
        revoke(doc, data["match"].strip().upper(), mode)
    else:
        match = data["match"].strip().upper()
        if data["mode"] not in ("mute", "ban"):
            raise ValueError("Select a moderation action")
        if data["mode"] == "ban":
            try:
                ipaddress.ip_network(match, strict=False)
            except ValueError:
                callsign_match(match)
            else:
                raise ValueError("To ban an internet IP, select an observed peer in Radios")
        set_rule(doc, match, data["mode"], data["hours"], data["reason"])
