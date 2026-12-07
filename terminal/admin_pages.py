"""Authenticated administration pages and analytics export."""

import asyncio
from datetime import datetime, timezone
from functools import cached_property
from html import escape
from itertools import islice
import re
import os
from pathlib import Path
import shutil
import time
from urllib.parse import urlencode

from aiohttp import web
import tomlkit

from . import admin_analytics
from .admin_auth import ROLE
from .admin_lists import page_size, entries_select, list_controls, pagination
from .admin_menu import action_dialog, row_actions
from .config import DEFAULTS
from .notices import NOTICE_GROUPS, NOTICE_VARIABLES


PAGES = (
    "Overview",
    "Radios",
    "Links",
    "Reflector Hosts",
    "Analytics",
    "Moderation",
    "Settings",
    "Health",
)


def h(value):
    return escape(str(value), quote=True)


def table(rows):
    if not rows:
        return "<p>No records.</p>"
    return (
        '<div class="table-wrap"><table><thead><tr>'
        + "".join("<th>" + h(k.replace("_", " ")) + "</th>" for k in rows[0])
        + "</tr></thead><tbody>"
        + "".join(
            "<tr>" + "".join("<td>" + h(v) + "</td>" for v in r.values()) + "</tr>" for r in rows
        )
        + "</tbody></table></div>"
    )


def field(key, value="", required=True):
    return f'<label>{h(key.replace("_", " "))}<input name="{h(key)}" value="{h(value)}" maxlength="128" {"required" if required else ""}></label>'


def record_table(headers, rows, *, actions=False, empty="No records."):
    """Escape every data cell. The final cell contains server-generated row controls."""
    head = "".join(f'<th scope="col">{h(label)}</th>' for label in headers)
    if actions:
        head += '<th scope="col" class="actions-col">Actions</th>'
    body = []
    for values, menu in rows:
        cells = "".join(f"<td>{h(v)}</td>" for v in values)
        if actions:
            cells += f'<td class="actions-col">{menu}</td>'
        body.append(f"<tr>{cells}</tr>")
    if not body:
        return f'<p class="empty-state">{h(empty)}</p>'
    return (
        '<div class="table-wrap"><table><thead><tr>' + head + "</tr></thead><tbody>"
        + "".join(body) + "</tbody></table></div>"
    )


def live_record(event):
    timestamp = datetime.fromisoformat(event["time"]).astimezone(timezone.utc)
    return dict(
        time=timestamp.strftime("%Y-%m-%d %H:%M:%S"), event=event["event"],
        radio=event.get("radio", ""), room=event.get("target", ""),
    )


RESTRICTED_PAGES = {"Settings", "Moderation", "Analytics"}


class AdminPage:
    row_actions = row_actions

    def __init__(self, gateway, request):
        self.g = gateway
        self.req = request
        self.role = request[ROLE]

    @cached_property
    def active_rules(self):
        now = time.time()
        return {
            (r["match"].strip().upper(), r["action"])
            for r in self.g.doc.get("rules", [])
            if not r.get("expires") or r["expires"] > now
        }

    def form(self, action, controls, label, extra_buttons=""):
        if self.role == "viewer":
            return ""
        return (
            f'<form method="post" enctype="multipart/form-data" action="/action/{action}">'
            + f'<input type="hidden" name="revision" value="{self.g.revision}">'
            + controls
            + "<button>"
            + h(label)
            + "</button>" + extra_buttons + "</form>"
        )

    async def overview(self):
        status = self.g.status()
        size = page_size(self.req.query)
        metrics = [
            ("Connected radios", len(status["sessions"])),
            ("Reflector links", len(status["rooms"])),
            ("Upstream TX", "Enabled" if self.g.settings["allow_tx"] else "Disabled"),
            ("Lost records", self.g.history.lost),
        ]
        content = '<dl class="metrics">' + "".join(
            f"<div><dt>{h(label)}</dt><dd>{h(value)}</dd></div>" for label, value in metrics
        ) + "</dl>"
        if self.g.history.error:
            content += f'<p role="alert">Storage error · {h(self.g.history.error)}</p>'
        content += (
            '<form class="list-toolbar">' + entries_select(size) + '<button>Apply</button></form>'
            '<h2>Active sessions</h2>'
            + record_table(
                ("Terminal", "Operator", "Reflector", "State", "Last seen (s)"),
                [
                    ((r["terminal"], r["callsign"], r["room"] or "—", r["state"],
                      int(r["last_seen_seconds"])), "")
                    for r in sorted(status["sessions"], key=lambda r: r["last_seen_seconds"])[:size]
                ],
                empty="No active radio sessions.",
            )
        )
        records = (
            live_record(e) for e in reversed(self.g.events)
            if self.role != "viewer" or e["event"] != "muted"
        )
        rows = "".join(
            "<tr>" + "".join(f"<td>{h(v)}</td>" for v in row.values()) + "</tr>"
            for row in islice(records, size)
        )
        if not rows:
            rows = '<tr data-empty><td colspan="4">No recent activity.</td></tr>'
        since = self.g.events[-1]["id"] if self.g.events else 0
        return (
            content + '<div class="section-heading"><h2>Recent activity</h2>'
            '<button type="button" id="pause" aria-pressed="false">Pause updates</button></div>'
            '<div class="table-wrap"><table><thead><tr><th>Time (UTC)</th><th>Event</th>'
            '<th>Radio</th><th>Reflector</th></tr></thead>'
            f'<tbody id="live" data-limit="{size}" data-since="{since}">{rows}</tbody>'
            '</table></div><script defer src="/live.js"></script>'
        )

    async def links(self):
        rooms = sorted(self.g.status()["rooms"], key=lambda r: r["target"])
        controls, rooms, pager = list_controls(self.req.query, rooms,
                                              lambda r: f'{r["target"]} {r["state"]} {r["listeners"]}')
        return controls + record_table(
            ("Reflector / module", "Link state", "Listeners"),
            [
                ((r["target"], r["state"], r["listeners"]), self.row_actions(room=r["target"]))
                for r in rooms
            ],
            actions=self.role != "viewer", empty="No matching reflector links.",
        ) + pager

    async def radios(self):
        sessions = self.g.status()["sessions"]
        live_radios = {(r["ip"], r["terminal"]) for r in sessions}
        entries = [(r["ip"], r) for r in sessions]
        entries.extend((ip, {}) for ip, enrolled in self.g.enrollment.items()
                       if (ip, enrolled["terminal"]) not in live_radios)
        rows = []
        for ip, live in entries:
            enrollment = self.g.enrollment.get(ip, {})
            terminal = live.get("terminal") or enrollment["terminal"]
            operator = live.get("callsign") or enrollment["operator"]
            ingress = live.get("ingress", enrollment.get("ingress", "lan"))
            radio_ip = live.get("radio_ip", ip if ingress == "lan" else "")
            internet_ip = live.get("internet_ip", "")
            media = (f'{live["media_ip"]}:{live["media_port"]}'
                     if live.get("media_ip") and live.get("media_port") else "—")
            values = [
                terminal, operator, radio_ip or "Unavailable", internet_ip or "Unavailable",
                media, ingress, live.get("state", "Offline"), live.get("room") or "—",
            ]
            if self.role != "viewer":
                inhibited = live.get("muted", (operator, "mute") in self.active_rules
                                     or (terminal, "mute") in self.active_rules)
                values.append("Inhibited" if inhibited else "—")
            menu = dict(
                terminal=terminal, operator=operator, radio_ip=ip if live else "",
                internet_ip=internet_ip, session_id=live.get("session_id", ""),
            )
            rows.append((values, menu))
        headers = ["Terminal", "Operator", "Radio IP", "Internet IP", "DV endpoint", "Ingress",
                   "State", "Reflector"]
        if self.role != "viewer":
            headers.append("TX inhibit")
        notice = ""
        if self.role != "viewer" and self.req.query.get("announcement") == "queued":
            notice = '<p role="status">Voice announcement queued for the selected radio.</p>'
        controls, rows, pager = list_controls(self.req.query, rows, lambda row: " ".join(row[0]))
        return notice + controls + record_table(
            headers, [(cells, self.row_actions(**menu)) for cells, menu in rows], actions=self.role != "viewer", empty="No matching radios.",
        ) + pager

    async def moderation(self):
        rules = self.g.doc.get("rules", [])
        labels = {"mute": "Transmit inhibit", "ban": "Ban", "block": "Reflector block"}
        controls, rules, pager = list_controls(
            self.req.query, rules, lambda r: f'{r["match"]} {labels[r["action"]]} {r["reason"]}')
        content = "<h2>Moderation rules</h2>" + controls
        if rules:
            content += ('<div class="table-wrap"><table><thead><tr><th>Target</th><th>Action</th>'
                        '<th>Reason</th><th>Expires (UTC)</th><th>Control</th></tr></thead><tbody>')
            for rule in rules:
                expiry = rule.get("expires", 0)
                until = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(expiry)) if expiry else "Permanent"
                fields = (f'<input type="hidden" name="match" value="{h(rule["match"])}">'
                          f'<input type="hidden" name="mode" value="{h(rule["action"])}">')
                cells = (rule["match"].removeprefix("REFLECTOR:"), labels[rule["action"]],
                         rule["reason"], until)
                content += ("<tr>" + "".join(f"<td>{h(value)}</td>" for value in cells)
                            + "<td>" + self.form("revoke", fields, "Revoke") + "</td></tr>")
            content += "</tbody></table></div>" + pager
        else:
            content += "<p>No moderation rules.</p>"
        content += "<h2>New callsign rule</h2>" + self.form(
            "rule",
            '<label>Callsign<input name="match" required maxlength="8"></label>'
            '<label>Action<select name="mode"><option value="mute">Transmit inhibit</option>'
            '<option value="ban">Ban</option></select></label>'
            + field("reason")
            + '<label>Duration<select name="hours"><option value="1">1 hour</option>'
              '<option value="24">24 hours</option><option value="168">7 days</option>'
              '<option value="0">Permanent</option></select></label>',
            "Apply rule",
        )
        return content

    async def analytics(self):
        return await admin_analytics.render(self)

    def notice_editor(self):
        heading = '<h2 id="voice-defaults">Voice and display defaults</h2>'
        templates = self.g.templates
        if not templates:
            return heading + '<p>No announcements available.</p>'
        event = self.req.query.get("event", next(iter(templates)))
        if event not in templates:
            raise web.HTTPNotFound(text="Unknown announcement")
        groups = []
        for label, events in NOTICE_GROUPS.items():
            options = [
                f'<option value="{h(key)}"{" selected" if key == event else ""}>'
                f'{h(key)}{" (custom)" if templates[key] != default else ""}</option>'
                for key, default in events.items() if key in templates
            ]
            if options:
                groups.append(f'<optgroup label="{h(label)}">{"".join(options)}</optgroup>')
        picker = (
            '<form class="notice-picker" method="get" action="/page/Settings#voice-defaults">'
            '<label>Announcement<select name="event">' + "".join(groups) + '</select></label>'
            '<button>Open announcement</button></form>'
        )
        speech, display = templates[event]
        readonly = ' readonly' if self.role != "admin" else ''
        fields = (
            '<div class="notice-fields"><div><label>Voice message'
            f'<textarea name="speech" rows="4" maxlength="4096" aria-describedby="speech-variables"{readonly}>'
            f'{h(speech)}</textarea></label>{self.variable_help("speech")}</div>'
            '<div><label>Radio display (20 characters after expansion)'
            f'<input name="display" value="{h(display)}" required maxlength="4096" '
            f'aria-describedby="display-variables"{readonly}></label>{self.variable_help("display")}</div></div>'
        )
        panel = f'<h3><code>{h(event)}</code></h3>'
        if self.role == "admin":
            selected = f'<input type="hidden" name="event" value="{h(event)}">'
            panel += self.form(
                "notice", selected + fields, "Save announcement",
                '<button name="reset" value="speech" formnovalidate>Restore default voice</button>'
                '<button name="reset" value="display" formnovalidate>Restore default display</button>',
            )
            panel += self.form(
                "preview", selected + '<label>Preview reflector'
                '<input name="room" value="REF012 A" maxlength="128" required></label>',
                "Preview saved voice as WAV",
            )
            panel += ('<audio hidden controls id="notice-audio"></audio>'
                      '<span id="preview-status" role="status"></span>')
        else:
            panel += fields
        return (
            heading + '<div class="notice-editor">' + picker
            + '<div class="notice-body">' + panel + '</div></div>'
        )

    @staticmethod
    def variable_help(channel):
        variables = " · ".join(
            f'<code>{{{h(name)}}}</code> {h(description)}'
            for name, description in NOTICE_VARIABLES[channel].items()
        )
        return f'<p class="variable-help" id="{channel}-variables">Variables · {variables}</p>'

    async def settings(self):
        if self.role != "admin":
            return '<p>Administrator access required to edit settings.</p>' + self.notice_editor()
        # Make the effective default editable in configurations saved before this setting existed.
        doc = tomlkit.parse(tomlkit.dumps(self.g.doc))
        if "station" not in doc:
            doc.add("station", tomlkit.table())
        doc["station"].setdefault("radio_ping_seconds", DEFAULTS["radio_ping_seconds"])
        aliases = self.g.settings.get("talk_aliases", DEFAULTS["talk_aliases"])
        doc["station"].setdefault("talk_aliases", aliases)
        cowboy = self.g.settings.get("cowboy_linking", DEFAULTS["cowboy_linking"])
        doc["station"].setdefault("cowboy_linking", cowboy)
        content = (
            self.form(
                "client-tx",
                '<label class="tx-checkbox"><input type="checkbox" name="allow_tx"'
                + (' checked' if self.g.settings["allow_tx"] else '')
                + '>Enable client transmission to reflectors</label>',
                "Save transmission setting",
            )
            + self.form(
                "cowboy-linking",
                '<label class="tx-checkbox"><input type="checkbox" name="cowboy_linking"'
                + (' checked' if cowboy else '')
                + ' aria-describedby="cowboy-help">Enable Cowboy Linking</label>',
                "Save Cowboy Linking",
            )
            + '<p id="cowboy-help">Set TO to a reflector and module, such as <code>REF012 A</code>. '
              'If the radio needs to link or change rooms, the first transmission opens the link. '
              'After you release PTT and the link connects, the gateway plays the '
              '<a href="/page/Settings?event=cowboy_link#voice-defaults">repeat announcement</a>.</p>'
            + self.form(
                "talk-aliases",
                '<label>TALK aliases (comma-separated)<input name="aliases" maxlength="128" value="'
                + h(", ".join(aliases)) + '"></label>',
                "Save TALK aliases",
            )
            + self.notice_editor()
            + '<details class="station-config"><summary>Station configuration (TOML)</summary>'
            + self.form(
                "settings",
                '<p>For Terminal Mode radios, the recommended default for '
                '<code>radio_ping_seconds</code> is 14 seconds. This leaves 2 seconds of margin '
                'if one PING is lost on a router with a 30-second UDP offload timeout. '
                'Set it to 0 to disable radio PINGs.</p>'
                '<label>Station configuration<textarea name="toml">'
                + h(tomlkit.dumps(doc))
                + "</textarea></label>",
                "Validate and save",
            )
            + '</details>'
        )
        content += await self.host_update()
        content += '<h2>Settings backups</h2><a href="/settings/download">Download current settings</a>'
        content += self.form("import-settings", '<label>Settings file (TOML)<input type="file" '
                             'name="file" accept=".toml" required></label>', "Validate and restore file")
        versions = sorted(
            (self.g.state / "config-history").glob("*.toml"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if versions:
            options = []
            for p in versions:
                stamp = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
                label = p.with_suffix(".label")
                title = label.read_text(encoding="utf-8") if label.is_file() else ""
                options.append(f'<option value="{h(p.stem)}">{stamp:%Y-%m-%d %H:%M:%S} UTC '
                               f'{h(title)} ({h(p.stem[:8])})</option>')
            content += self.form("rollback", '<label>Saved revision<select name="version">' +
                                 "".join(options) + '</select></label>' + field("label", "", False)
                                 + '<button formaction="/action/label-version">Set revision label</button>',
                                 "Restore selected revision")
        return content

    async def host_update(self):
        directory = self.g.directory
        content = '<h2 id="host-file">Update reflector host file</h2>' + self.form(
            "upload", '<label>Host file (JSON)<input type="file" name="file" '
                      'accept=".json,application/json" required></label>', "Preview changes",
        )
        selected = self.req.query.get("version")
        if selected is None:
            return content
        if not re.fullmatch("[a-f0-9]{64}", selected) or not (directory.path / selected).is_file():
            raise web.HTTPNotFound(text="Uploaded host file unavailable")
        active = directory.version
        if selected == active:
            return content + "<p>This file is already active.</p>"
        diff = await asyncio.to_thread(directory.diff, selected)
        for group, names in diff.items():
            label = f"{h(group.capitalize())} ({len(names)})"
            content += (f"<details><summary>{label}</summary><p>{h(', '.join(names))}</p></details>"
                        if names else f"<p>{label}</p>")
        fields = (f'<input type="hidden" name="version" value="{h(selected)}">'
                  f'<input type="hidden" name="active_version" value="{h(active)}">')
        return content + self.form("activate", fields, "Activate uploaded file")

    async def health(self):
        stat = self.g.status()
        ram = load = "Unavailable"
        try:
            memory = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
            total = int(memory["MemTotal"].split()[0])
            used = total - int(memory["MemAvailable"].split()[0])
            ram = f"{used / 1048576:.2f} / {total / 1048576:.2f} GiB ({used / total:.1%})"
            load = f"{os.getloadavg()[1] / (os.cpu_count() or 1):.1%}"
        except (AttributeError, OSError, KeyError, ValueError, ZeroDivisionError):
            pass
        content = table(
            [
                dict(
                    uptime_seconds=int(time.time() - self.g.started),
                    system_RAM=ram,
                    five_minute_load_per_CPU=load,
                    udp_sockets=len(stat["last"]["ready"]["ports"]),
                    scheduler_p99_late_ms=stat["scheduler_p99_late_ms"],
                    scheduler_slots=stat["scheduler_slots"],
                    telemetry_pending=stat["telemetry_pending"],
                    telemetry_lost=self.g.history.lost,
                    storage_error=self.g.history.error,
                    free_disk_mb=shutil.disk_usage(self.g.state).free // 1048576,
                )
            ]
        )
        content += (
            "<p>Settings revision <code>"
            + h(self.g.revision)
            + "</code></p><p>Directory revision <code>"
            + h(self.g.directory.version)
            + "</code></p>"
        )
        return content

    async def hosts(self):
        query = self.req.query.get("q", "").strip()
        size = page_size(self.req.query)
        directory = self.g.directory
        match = query.upper()
        matches = [
            e for e in directory.hosts
            if match in e.name or match in e.reflector_type or match in e.ipv4
        ]
        matches.sort(key=lambda e: e.name)
        pages = max(1, (len(matches) + size - 1) // size)
        page = max(1, min(int(self.req.query.get("page", 1)), pages))
        start = (page - 1) * size
        updated = datetime.fromtimestamp(directory.marker.stat().st_mtime, timezone.utc)
        active_hosts = {r["target"].split()[0] for r in self.g.status()["rooms"]}
        content = (
            f'<p class="file-updated">Host file last updated <time datetime="{updated.isoformat(timespec="seconds")}">'
            f'{updated:%Y-%m-%d %H:%M:%S} UTC</time></p>'
            '<form class="list-toolbar"><label>Search hosts'
            f'<input name="q" type="search" maxlength="128" value="{h(query)}"></label>'
            + entries_select(size) + '<button>Apply</button></form>'
        )
        content += record_table(
            ("Reflector", "Family", "Address"),
            [
                ((e.name, e.reflector_type, e.ipv4),
                 self.row_actions(host=e.name, host_address=e.ipv4,
                                  room=e.name if e.name in active_hosts else ""))
                for e in matches[start:start + size]
            ],
            actions=self.role != "viewer", empty="No matching hosts.",
        )
        if matches:
            content += (
                '<div class="pagination-bar">'
                f'<span>{start + 1}–{min(start + size, len(matches))} of {len(matches)}</span>'
                + pagination(page, pages, {"q": query, "size": size}) + '</div>'
            )
        selected = self.req.query.get("version")
        if self.role == "admin" and selected is not None:
            raise web.HTTPFound("/page/Settings?" + urlencode({"version": selected}) + "#host-file")
        return content

    async def render(self, tab):
        if tab == "Hosts":
            tab = "Reflector Hosts"
        if tab not in PAGES:
            raise web.HTTPNotFound()
        if self.role == "viewer" and tab in RESTRICTED_PAGES:
            raise web.HTTPForbidden()
        content = await getattr(self, "hosts" if tab == "Reflector Hosts" else tab.lower())()
        nav = "".join(
            f'<a href="/page/{p}"' + (' aria-current="page"' if p == tab else '') + f'>{h(p)}</a>'
            for p in PAGES if self.role != "viewer" or p not in RESTRICTED_PAGES
        )
        dialog = action_dialog(self.g.revision) if self.role != "viewer" else ""
        html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{h(tab)} · Black Cat D-Star Gateway</title><link rel="stylesheet" href="/admin-ui.css">
<script defer src="/admin-ui.js"></script></head><body>
<a class="skip-link" href="#main">Skip to content</a><header class="masthead"><div class="shell">
<img class="gateway-cat" src="/black-cat.png" width="44" height="44" alt="">
<span class="station-name">Black Cat D-Star Gateway</span><span class="access-role">{h(self.role)}</span></div></header>
<div class="tabs"><nav class="shell" aria-label="Administration">{nav}</nav></div>
<main class="shell" id="main"><h1>{h(tab)}</h1>{content}</main>{dialog}</body></html>"""
        return web.Response(text=html, content_type="text/html")
