"""The gateway's session log, callsign totals and filtered CSV export."""

import csv
import io
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html import escape
from urllib.parse import urlencode

from aiohttp import web

from .admin_auth import ROLE
from .admin_lists import bounds, pagination, PAGE_SIZES
from .analytics import ACTIVITY, BATCH, SESSIONS, VIEWS, VIEW_KINDS, Search

PRESETS = (
    ("today", "Today"),
    ("yesterday", "Yesterday"),
    ("week", "This week"),
    ("month", "This month"),
    ("year", "This year"),
    ("1h", "Last hour"),
    ("12h", "Last 12 hours"),
    ("24h", "Last 24 hours"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
)


def h(value):
    return escape(str(value), quote=True)


def utc_stamp(value):
    stamp = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(seconds=value)
    return stamp.isoformat(timespec="seconds")


def timestamp(value):
    stamp = utc_stamp(value)
    return f'<time datetime="{stamp}">{stamp[:10]} {stamp[11:19]} UTC</time>'


def period_control(search):
    presets = "".join(
        f'<button type="button" data-period="{key}">{name}</button>'
        for key, name in PRESETS
    )
    start, end = utc_stamp(search.start), utc_stamp(search.end)
    return f"""
    <div class="period-picker" data-start="{search.start}" data-end="{search.end}">
      <button type="button" data-step="-1" aria-label="Previous period">‹</button>
      <button type="button" id="period-open" aria-haspopup="dialog">
        {h(start[:16].replace("T", " "))} – {h(end[:16].replace("T", " "))} UTC</button>
      <button type="button" data-step="1" aria-label="Next period">›</button>
    </div>
    <dialog class="period-dialog" aria-labelledby="period-title">
      <h2 id="period-title">Time period</h2>
      <div class="period-layout">
        <div class="period-presets">{presets}</div>
        <form id="period-form" class="period-fields">
          <label>From <input id="period-start" type="datetime-local" step="1" required></label>
          <label>To <input id="period-end" type="datetime-local" step="1" required></label>
          <small id="period-zone"></small>
          <div class="period-buttons"><button type="button" id="period-cancel">Cancel</button>
          <button type="submit">Apply period</button></div>
        </form>
      </div>
    </dialog>"""


def view_switch(search):
    links = []
    for view, title in VIEWS.items():
        filters = {k: v for k, v in search.filters.items() if k != "kind" or
                   view not in VIEW_KINDS or v in VIEW_KINDS[view]}
        url = "/page/Analytics?" + urlencode(
            {"start": search.start, "end": search.end, "view": view, "q": search.text,
             "size": search.size or "scroll",
             **(filters if view != "totals" else {})}
        )
        current = ' aria-current="page"' if search.view == view else ""
        links.append(f'<a href="{h(url)}"{current}>{title}</a>')
    return (
        '<div class="view-switch" aria-label="Analytics view">'
        + "".join(links)
        + "</div>"
    )


def filter_form(search):
    controls = "".join(
        f'<input type="hidden" name="{k}" value="{h(v)}">'
        for k, v in search.params().items()
        if k not in search.filters and k not in ("size", "q")
    )
    choices = [(str(n), str(n)) for n in PAGE_SIZES] + [("scroll", "Continuous scroll")]
    options = "".join(f'<option value="{k}"{" selected" if k == str(search.size or "scroll") else ""}>{v}</option>'
                      for k, v in choices)
    controls += (f'<label>Search<input type="search" name="q" value="{h(search.text)}" maxlength="128"></label>'
                 f'<label>Show entries<select name="size">{options}</select></label>')
    if search.view == "totals":
        return '<form class="list-toolbar log-filters">' + controls + '<button>Apply</button></form>'
    for key, label in (
        ("callsign", "Callsign"),
        ("room", "Reflector"),
    ):
        controls += (
            f'<label>{label}<input name="{key}" maxlength="128" '
            f'value="{h(search.filters.get(key, ""))}"></label>'
        )
    current = search.filters.get("kind", "")
    kinds = dict.fromkeys(VIEW_KINDS.get(search.view, ACTIVITY))
    if current:
        kinds[current] = None
    options = "".join(
        f'<option value="{h(k)}"{" selected" if k == current else ""}>{h(ACTIVITY.get(k, k))}</option>'
        for k in kinds
    )
    controls += '<label>Activity<select name="kind"><option value="">Any activity</option>' + options + '</select></label>'
    chips = "".join(f'<a href="{h(search.page_url(**{k: ""}))}" aria-label="Remove {h(k)} filter">'
                    f'{h(ACTIVITY.get(v, v) if k == "kind" else v)} ×</a>' for k, v in search.filters.items())
    if chips:
        chips += f'<a href="{h(search.page_url(**dict.fromkeys(search.filters, "")))}">Clear filters</a>'
    return (
        '<form class="list-toolbar log-filters">'
        + controls
        + "<button>Filter</button></form>"
        + '<a class="export-link" href="/export?'
        + h(urlencode(search.params()))
        + '">Export this view</a><div class="active-filters">' + chips + '</div>'
    )


def headings(search):
    result = []
    for key, label in search.columns.items():
        selected = key == search.sort
        direction = "desc" if selected and search.direction == "asc" else "asc"
        state = (
            ("ascending" if search.direction == "asc" else "descending")
            if selected
            else "none"
        )
        mark = (" ↑" if search.direction == "asc" else " ↓") if selected else ""
        url = search.page_url(sort=key, direction=direction)
        result.append(
            f'<th scope="col" aria-sort="{state}"><a class="sort-link" '
            f'href="{h(url)}">{h(label)}{mark}</a></th>'
        )
    return "".join(result) + '<th scope="col" aria-label="Actions"></th>'


def cell(search, row, key):
    value = row[key]
    if key == "started":
        return timestamp(value)
    if key == "kind":
        if search.view in VIEW_KINDS:
            counters = ", ".join(f"{h(SESSIONS[k])}: {h(row[k])}"
                                 for k in ("frames", "voice_bytes", "picture_bytes", "text_bytes")
                                 if row[k])
            if counters:
                return f"<details><summary>{h(ACTIVITY.get(value, value))}</summary>{counters}</details>"
        return h(ACTIVITY.get(value, value))
    if key in ("room", "callsign") and value:
        changes = {key: value}
        if search.view == "totals":
            changes.update(view="sessions", sort="started", direction="desc")
        label = "Receiving radio · " if key == "callsign" and row.get("kind") == "radio_rx" else ""
        return f'{label}<a href="{h(search.page_url(**changes))}">{h(value)}</a>'
    return h(value)


def record(page, search, row):
    cells = "".join(f"<td>{cell(search, row, key)}</td>" for key in search.columns)
    room = row.get("room", "")
    callsign = "" if row.get("kind") == "upstream_rx" else row["callsign"]
    menu = page.row_actions(callsign=callsign, host=room[:6])
    return "<tr>" + cells + "<td>" + menu + "</td></tr>"


async def batch(page, search):
    rows = await search.rows(page.g.history)
    visible = rows[:BATCH]
    more = (
        search.page_url(after=search.cursor(visible[-1])) if len(rows) > BATCH else ""
    )
    return "".join(record(page, search, row) for row in visible), more


async def render(page):
    search = Search.parse(page.req.query)
    pager = more = ""
    if search.size:
        number = min(2**31 - 1, max(1, int(page.req.query.get("page", 1))))
        async def read(n):
            return await replace(search, number=n, after=None).rows(page.g.history, search.size)
        records = await read(number)
        if not records and number > 1:
            records = await read(1)
            number, _, _ = bounds(number, records[0]["match_count"] if records else 0, search.size)
            if number > 1:
                records = await read(number)
        rows = "".join(record(page, search, row) for row in records)
        if records:
            _, pages, _ = bounds(number, records[0]["match_count"], search.size)
            pager = pagination(number, pages, search.params())
    else:
        rows, more = await batch(page, search)
    content = (
        '<link rel="stylesheet" href="/analytics.css"><script defer src="/analytics.js"></script>'
        + '<div class="analytics-toolbar">'
        + view_switch(search)
        + period_control(search)
        + "</div>"
    )
    content += filter_form(search)
    if search.view != "totals":
        days = page.g.settings.get("detail_days", 30)
        if search.start < time.time() - days * 86400:
            content += f"<p>Detailed activity is retained for {days} days. Older callsign totals are available by whole UTC day.</p>"
    else:
        content += "<p>Archived totals are available for complete UTC days within this period.</p>"
    if not rows:
        if search.view == "local" and not (search.filters or search.text):
            recent_hour = search.end - search.start == 3600 and abs(search.end - time.time()) < 60
            period = "the last hour" if recent_hour else "this period"
            return (content + f'<p>No local activity in {period}.</p>'
                    + f'<a href="{h(search.page_url(start=max(0, search.end - 86400)))}">Last 24 hours</a> · '
                    + f'<a href="{h(search.page_url(view="reflector"))}">View reflector traffic</a>')
        return (
            content
            + '<p class="empty-state">No records for this period and filters.</p>'
        )
    content += (
        '<div class="table-scroll"><table><thead><tr>'
        + headings(search)
        + '</tr></thead><tbody id="log-rows">'
        + rows
        + "</tbody></table></div>"
    )
    if more:
        content += (
            f'<a id="more-rows" class="load-more" href="{h(more)}">Load more entries</a>'
            '<span id="log-status" role="status"></span>'
        )
    return content + pager


async def fragment(page):
    if page.role == "viewer":
        raise web.HTTPForbidden()
    search = Search.parse(page.req.query)
    rows, more = await batch(page, search)
    return web.json_response({"rows": rows, "next": more})


async def export(g, req):
    if req[ROLE] == "viewer":
        raise web.HTTPForbidden()
    params = dict(req.query)
    params.pop("after", None)
    params.setdefault("view", "sessions")  # Existing direct export links request raw records.
    search = Search.parse(params)
    if search.view == "totals":
        raise web.HTTPBadRequest(text="Choose an activity view to export records.")
    rows = await search.rows(g.history, 501)
    response = web.StreamResponse(
        headers={
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": "attachment; filename=gateway-traffic.csv",
        }
    )
    await response.prepare(req)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    keys = [key for key in rows[0] if key != "id"] if rows else list(SESSIONS)
    writer.writerow(keys)
    while True:
        for row in rows[:500]:
            writer.writerow(
                csv_value(utc_stamp(row[k]) if k == "started" else row[k]) for k in keys
            )
        await response.write(buffer.getvalue().encode())
        if len(rows) <= 500:
            break
        last = rows[499]
        search = replace(search, after=(last[search.sort], last["id"]))
        rows = await search.rows(g.history, 501)
        buffer.seek(0)
        buffer.truncate()
    return response


def csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value
