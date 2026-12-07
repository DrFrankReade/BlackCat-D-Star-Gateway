"""Validate administrative form submissions and apply their requested changes."""

import asyncio
import io
import ipaddress
import re
import wave

from aiohttp import web
import tomlkit

from .admin_auth import ACTOR, ROLE
from .config import atomic, talk_aliases
from .moderation import announcement_text, update_rule
from .notices import EVENTS, EXPLICIT_LINK_SECONDS
from .protocols import parse_target


# These fields accompany the revision included in every form.
FIELDS = {
    "link": ("radio_ip", "room"),
    "unlink": ("radio_ip",),
    "enroll": ("radio_ip", "terminal", "operator", "startup"),
    "remove": ("radio_ip",),
    "rule": ("match", "mode", "reason", "hours"),
    "revoke": ("match",),
    "ban-radio": ("callsign", "hours"),
    "ban-ip": ("radio_ip", "session_id", "hours"),
    "kick": ("radio_ip", "session_id"),
    "announce": ("radio_ip", "session_id", "message"),
    "block-reflector": ("host", "hours"),
    "disconnect-reflector": ("target",),
    "settings": ("toml",),
    "import-settings": ("file",),
    "label-version": ("version", "label"),
    "notice": ("event", "speech", "display"),
    "client-tx": (),
    "cowboy-linking": (),
    "talk-aliases": ("aliases",),
    "rollback": ("version",),
    "upload": ("file",),
    "activate": ("version",),
    "preview": ("event", "room"),
}
OPERATOR_ACTIONS = {
    "link", "unlink", "rule", "revoke", "ban-radio", "ban-ip", "kick", "announce",
    "block-reflector", "disconnect-reflector",
}
STATION_CHECKBOXES = {"client-tx": "allow_tx", "cowboy-linking": "cowboy_linking"}


def validate_form(action, form):
    fields = ("revision", *FIELDS[action])
    if action == "notice" and "reset" in form:
        fields += ("reset",)
    if action == "rollback" and "label" in form:
        fields += ("label",)
    # Browsers omit an unchecked checkbox from the submission.
    checkbox = STATION_CHECKBOXES.get(action)
    if checkbox and checkbox in form:
        fields += (checkbox,)
        if form[checkbox] != "on":
            raise ValueError(f"Invalid {checkbox} setting")
    if action == "enroll" and "ingress" in form:
        fields += ("ingress",)
    if action == "activate" and "active_version" in form:
        fields += ("active_version",)
    if action == "revoke" and "mode" in form:
        fields += ("mode",)
    if action in ("link", "unlink") and "session_id" in form:
        fields += ("session_id",)
    if set(form) != set(fields):
        raise ValueError("Unexpected or missing form fields")
    for key in fields:
        if len(form.getall(key)) != 1:
            raise ValueError(f"Duplicate {key} field")
        value = form[key]
        if key == "file":
            if not isinstance(value, web.FileField):
                raise ValueError("Select a file to upload")
        elif not isinstance(value, str):
            raise ValueError(f"Expected text for {key}")
        elif key == "speech":
            if len(value.replace("\r\n", "\n")) > 4096:
                raise ValueError("Voice template exceeds 4096 characters")
        elif key != "toml" and (len(value) > (4096 if key == "display" else 128)
                                or (value and not value.isprintable())):
            raise ValueError(f"Invalid {key} field")


def update_enrollment(doc, action, data):
    ip = str(ipaddress.IPv4Address(data["radio_ip"]))
    radios = [row for row in doc.get("radios", []) if row["ip"] != ip]
    if action == "enroll":
        existing = next((row for row in doc.get("radios", []) if row["ip"] == ip), {})
        row = dict(
            ip=ip,
            terminal=data["terminal"].strip().upper(),
            operator=data["operator"].strip().upper(),
            ingress=data.get("ingress", existing.get("ingress", "lan")),
        )
        startup = data["startup"].strip().upper()
        if startup != "INHERIT":
            row["startup"] = startup
        radios.append(row)
    doc["radios"] = radios


def saved_version(gateway, version):
    if not re.fullmatch("[a-f0-9]{64}", version):
        raise ValueError("Invalid revision")
    path = gateway.state / "config-history" / (version + ".toml")
    if not path.is_file():
        raise ValueError("Saved revision unavailable")
    return path


def settings_change(gateway, action, data):
    if action == "settings":
        # Browsers submit textarea line breaks as CRLF, even on Linux.
        return "Settings", data["toml"].replace("\r\n", "\n")
    if action == "rollback":
        path = saved_version(gateway, data["version"])
        return "Settings", path.read_text(encoding="utf-8")
    doc = tomlkit.parse(tomlkit.dumps(gateway.doc))
    if action == "notice":
        event = data["event"]
        if event not in EVENTS:
            raise ValueError("Unknown announcement")
        notices = doc.setdefault("notices", tomlkit.table())
        if "reset" in data:
            key = data["reset"]
            if key not in ("speech", "display"):
                raise ValueError("Unknown reset option")
            if event in notices:
                notices[event].pop(key, None)
                if not notices[event]:
                    del notices[event]
        else:
            values = (data["speech"].replace("\r\n", "\n"), data["display"])
            # Keep unmodified defaults inherited when only the other field is edited.
            override = {k: v for k, v, default in zip(("speech", "display"), values, EVENTS[event])
                        if v != default}
            if override:
                notices[event] = override
            else:
                notices.pop(event, None)
        return f"Settings?event={event}#voice-defaults", tomlkit.dumps(doc)
    if action in STATION_CHECKBOXES or action == "talk-aliases":
        if "station" not in doc:
            doc.add("station", tomlkit.table())
        if action == "talk-aliases":
            value = data["aliases"].strip()
            doc["station"]["talk_aliases"] = talk_aliases(value.split(",") if value else [])
        else:
            key = STATION_CHECKBOXES[action]
            doc["station"][key] = key in data
        return "Settings", tomlkit.dumps(doc)
    if action in ("enroll", "remove"):
        update_enrollment(doc, action, data)
        return "Radios", tomlkit.dumps(doc)
    update_rule(doc, action, data)
    return "Moderation", tomlkit.dumps(doc)


async def preview(gateway, data):
    event = data["event"]
    if event not in gateway.templates:
        raise ValueError("Unknown announcement")
    room = str(parse_target(data["room"])) if data["room"] else ""
    _, text, screen, error = await gateway.render_notice(event, room)
    if error:
        raise ValueError(error)
    options = {"max_seconds": EXPLICIT_LINK_SECONDS} if event == "explicit_linked" else {}
    pcm = await asyncio.to_thread(gateway.speech.pcm, text, room, **options)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(pcm)
    return web.Response(
        body=output.getvalue(), content_type="audio/wav", headers={"X-DStar-Display": screen}
    )


async def submit(gateway, request):
    action = request.match_info["action"]
    if action not in FIELDS:
        raise web.HTTPNotFound()
    if request[ROLE] != "admin" and action not in OPERATOR_ACTIONS:
        raise web.HTTPForbidden()
    data = await request.post()
    validate_form(action, data)
    revision = data["revision"]
    detail = " ".join(
        data[key] for key in ("match", "mode", "callsign", "radio_ip", "host", "target", "version", "event")
        if key in data
    )
    if action == "announce":
        detail += " session " + data["session_id"]
    if "hours" in data:
        detail += f' ({data["hours"]} hours)' if data["hours"] != "0" else " (permanent)"
    if action in STATION_CHECKBOXES:
        detail = "enabled" if STATION_CHECKBOXES[action] in data else "disabled"
    async with gateway.lock:
        if revision != gateway.revision:
            raise web.HTTPConflict(text="Settings changed. Reload before saving.")
        await gateway.history.audit(request[ACTOR], action + " requested", detail[:160])
        if action == "preview":
            return await preview(gateway, data)
        if action == "label-version":
            path = saved_version(gateway, data["version"]).with_suffix(".label")
            atomic(path, data["label"].strip().encode())
            dest = "Settings"
        elif action == "import-settings":
            # The HTTP multipart reader already enforces the application's upload limit.
            raw = await asyncio.to_thread(data["file"].file.read)
            if not raw:
                raise ValueError("Select a nonempty settings file")
            await gateway.rpc("settings", raw.decode("utf-8-sig").replace("\r\n", "\n"), revision=revision)
            await gateway.refresh()
            dest = "Settings"
        elif action in ("link", "unlink"):
            target = [data["radio_ip"], data.get("room", "")]
            if "session_id" in data:
                target.append(data["session_id"])
            await gateway.rpc(action, target, revision=revision)
            dest = "Links"
        elif action == "announce":
            await gateway.rpc(action, dict(radio_ip=data["radio_ip"], session_id=data["session_id"],
                                           message=announcement_text(data["message"])), revision=revision)
            dest = "Radios?announcement=queued"
        elif action in ("kick", "ban-ip"):
            await gateway.rpc(action, {key: data[key] for key in FIELDS[action]}, revision=revision)
            await gateway.refresh()
            dest = "Radios"
        elif action == "disconnect-reflector":
            await gateway.rpc(action, data["target"], revision=revision)
            dest = "Links"
        elif action == "activate":
            await gateway.rpc("activate", [data.get("active_version", gateway.directory.version),
                                           data["version"]], revision=revision)
            dest = "Hosts"
        elif action == "upload":
            payload = await asyncio.to_thread(data["file"].file.read, 4_000_001)
            detail = await asyncio.to_thread(gateway.directory.stage, payload)
            dest = "Settings?version=" + detail + "#host-file"
        else:
            dest, raw = settings_change(gateway, action, data)
            await gateway.rpc("settings", raw, revision=revision)
            await gateway.refresh()
        await gateway.history.audit(
            request[ACTOR], action + " applied", (detail + " " + gateway.revision)[:320]
        )
    raise web.HTTPSeeOther("/page/" + dest)
