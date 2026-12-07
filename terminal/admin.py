"""Loopback administration for an operator or an SSH tunnel."""

import asyncio
import json
from pathlib import Path

from aiohttp import web
import tomlkit

from .admin_actions import submit
from .admin_auth import ROLE, security_middleware
from . import admin_analytics
from .admin_pages import AdminPage, live_record


ASSETS = {
    "/admin-ui.css": "admin_ui.css", "/admin-ui.js": "admin_ui.js",
    "/analytics.css": "analytics.css", "/analytics.js": "analytics.js",
    "/live.js": "admin_live.js", "/black-cat.png": "black-cat.png",
}


async def set_security_headers(request, response):
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'self'; script-src 'self'; "
                "img-src 'self'; media-src 'self' blob:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
            ),
        }
    )


def application(g):
    async def page(req):
        return await AdminPage(g, req).render(req.match_info.get("tab", "Overview"))

    async def export(req):
        return await admin_analytics.export(g, req)

    async def analytics_rows(req):
        return await admin_analytics.fragment(AdminPage(g, req))

    async def action(req):
        return await submit(g, req)

    async def download_settings(req):
        if req[ROLE] != "admin":
            raise web.HTTPForbidden()
        return web.Response(body=tomlkit.dumps(g.doc).encode(), content_type="application/toml",
                            headers={"Content-Disposition": 'attachment; filename="gateway.toml"'})

    app = web.Application(middlewares=[security_middleware(g, ASSETS)], client_max_size=4_100_000)

    async def live(req):
        cursor = int(req.headers.get("Last-Event-ID", req.query.get("since", g.sequence)))
        stream = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"}
        )
        await stream.prepare(req)
        try:
            while True:
                await g.refresh()
                if cursor > g.sequence:
                    cursor = 0
                batch = [
                    e
                    for e in g.events
                    if e["id"] > cursor and (req[ROLE] != "viewer" or e["event"] != "muted")
                ]
                cursor = g.sequence
                records = [live_record(e) for e in batch]
                data = f"id: {cursor}\ndata: {json.dumps(records)}\n\n" if batch else ": heartbeat\n\n"
                await asyncio.wait_for(stream.write(data.encode()), 3)
                await asyncio.sleep(2)
        except (ConnectionError, TimeoutError):
            return stream

    app.on_response_prepare.append(set_security_headers)
    async def asset(req):
        return web.FileResponse(Path(__file__).with_name(ASSETS[req.path]))

    for route in ASSETS:
        app.router.add_get(route, asset)
    app.router.add_get("/events", live)
    app.router.add_get("/settings/download", download_settings)
    app.router.add_get("/export", export)
    app.router.add_get("/analytics/rows", analytics_rows)
    app.router.add_get("/", page)
    app.router.add_get("/page/{tab}", page)
    app.router.add_post("/action/{action}", action)
    return app
