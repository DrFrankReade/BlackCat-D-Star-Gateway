"""Context-sensitive controls for a radio, callsign, or reflector row."""

from html import escape
import json
from .config import TARGET
from .moderation import ANNOUNCEMENT_MAX_CHARS


def row_actions(page, *, terminal="", radio_ip="", internet_ip="", session_id="",
                operator="", callsign="", room="", host="", host_address=""):
    if page.role == "viewer":
        return ""
    actions = []

    def add(label, endpoint, target, fields, timed=False):
        actions.append(dict(label=label, endpoint=endpoint, target=target, fields=fields, timed=timed))

    live = {"radio_ip": radio_ip, "session_id": session_id}
    if radio_ip and session_id:
        add("Send voice announcement", "announce", terminal or radio_ip, live)
        actions.append({"label": "Monitor radio TX Stream", "disabled": True})
        add("Kick radio", "kick", terminal or radio_ip, live)
        if internet_ip:
            add("Ban internet IP", "ban-ip", internet_ip, live, timed=True)
    identities = dict.fromkeys(identity for identity in (terminal, operator, callsign) if identity)
    for identity in identities:
        kind = "radio" if identity == terminal else "operator" if identity == operator else "callsign"
        key = identity.strip().upper()
        if (key, "ban") not in page.active_rules:
            add("Ban " + kind, "ban-radio", identity, {"callsign": identity}, timed=True)
        if (key, "mute") in page.active_rules:
            add("Lift transmit inhibit", "revoke", identity, {"match": identity, "mode": "mute"})
        else:
            add("Inhibit " + kind + " transmit", "rule", identity,
                {"match": identity, "mode": "mute", "reason": "Transmit inhibit"}, timed=True)
    if room:
        add("Disconnect reflector", "disconnect-reflector", room, {"target": room})
    reflector = host or room[:6]
    if reflector and TARGET.fullmatch(reflector + " A"):
        key = "REFLECTOR:" + reflector
        if (key, "block") in page.active_rules:
            add("Unblock reflector", "revoke", reflector, {"match": key, "mode": "block"})
        else:
            add("Block reflector", "block-reflector", reflector, {"host": reflector}, timed=True)
    if host_address:
        add("Copy host address", "copy", host_address, {})
    if not actions:
        return ""
    target = terminal or callsign or room or host or radio_ip or operator
    return (
        '<button type="button" class="row-actions" aria-haspopup="dialog" aria-label="Actions for '
        + escape(target, quote=True) + '" data-actions="'
        + escape(json.dumps(actions, separators=(",", ":")), quote=True) + '">⋮</button>'
    )


def action_dialog(revision):
    return (
        '<dialog id="row-dialog" aria-labelledby="action-title"><div class="dialog-head">'
        '<h2 id="action-title">Row actions</h2><button type="button" aria-label="Close" '
        'data-close>×</button></div><div id="action-list"></div>'
        '<form method="post" id="action-form" hidden><input type="hidden" name="revision" value="'
        + escape(str(revision), quote=True) + '"><div id="action-fields"></div>'
        '<label id="action-message" hidden>Spoken message'
        f'<input name="message" type="text" maxlength="{ANNOUNCEMENT_MAX_CHARS}" '
        r'pattern=".*\S.*" aria-describedby="action-note" required disabled></label>'
        '<label id="action-duration">Duration<select name="hours">'
        '<option value="1">1 hour</option><option value="24">24 hours</option>'
        '<option value="168">7 days</option><option value="720">30 days</option>'
        '<option value="0">Permanent</option></select></label>'
        '<p id="action-note"></p><div class="dialog-footer"><button type="button" data-close>'
        'Cancel</button><button class="primary" id="action-submit">Apply</button></div></form></dialog>'
    )
