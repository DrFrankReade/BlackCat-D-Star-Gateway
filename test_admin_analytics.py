"""Exercise analytics periods, sorting, continuation and moderation targets."""

import json
import re
import unittest
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from aiohttp import web

from terminal import admin_analytics
from terminal.admin_auth import ROLE
from terminal.admin_pages import AdminPage
from terminal.analytics import BATCH, Search, VIEW_KINDS
from terminal.history import History


class AnalyticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_numbered_query_keeps_search_when_paging_and_exporting(self):
        record = dict(id=UUID(int=1), started=1000, room="REF001 A", callsign="N0CALL",
                      kind="voice", duration=2, frames=0, voice_bytes=0, picture_bytes=0,
                      text_bytes=0, match_count=65)
        history = SimpleNamespace(query=AsyncMock(return_value=[record]))
        page = self.page(history, dict(start="500", end="2000", page="2", size="25", q="REF001"))
        content = await admin_analytics.render(page)
        sql, args = history.query.await_args.args
        self.assertIn("count(*) OVER()", sql)
        self.assertIn("OFFSET %s", sql)
        self.assertEqual(args[-2:], (25, 25))
        self.assertIn('aria-current="page">2', content)
        self.assertIn('rel="next"', content)
        export = unescape(re.search(r'class="export-link" href="([^"]+)"', content)[1])
        query = dict(parse_qsl(urlsplit(export).query))
        self.assertEqual(query["q"], "REF001")
        self.assertNotIn("page", query)
        self.assertNotIn('id="more-rows"', content)

    async def test_default_and_filtered_views(self):
        default = Search.parse({})
        self.assertEqual((default.view, default.end - default.start), ("local", 3600))
        for view, kinds in VIEW_KINDS.items():
            search = Search.parse({"view": view, "room": "ref012 a"})
            history = SimpleNamespace(query=AsyncMock(return_value=[]))
            await search.rows(history)
            sql, args = history.query.await_args.args
            self.assertIn("kind = ANY(%s) AND room = %s", sql)
            self.assertEqual(args[2:4], (list(kinds), "REF012 A"))
            self.assertNotIn("frames", search.columns)
            row = {"callsign": "N0CALL", "room": "REF012 A", "kind": kinds[0]}
            anchor = admin_analytics.cell(search, row, "callsign")
            query = dict(parse_qsl(urlsplit(unescape(re.search(r'href="([^"]+)"', anchor)[1])).query))
            self.assertEqual(query, {k: str(v) for k, v in (search.params() | {"callsign": "N0CALL"}).items()})

    async def test_bounded_log_and_next_page_with_equal_sort_values(self):
        records = [
            {
                "id": UUID(int=i + 1),
                "started": 90000.1,
                "callsign": "N0CALL",
                "room": "REF001 A",
                "kind": "talk",
                "duration": 1,
                "frames": 40,
                "voice_bytes": 360,
                "picture_bytes": 0,
                "text_bytes": 0,
            }
            for i in range(BATCH + 1)
        ]
        history = SimpleNamespace(query=AsyncMock(side_effect=[records, records[-1:]]))
        page = self.page(
            history,
            {
                "start": "86400",
                "end": "172800",
                "view": "sessions",
                "callsign": "n0call",
                "sort": "frames",
                "size": "scroll",
                "direction": "asc",
            },
        )
        content = await admin_analytics.render(page)
        self.assertEqual(content.count("Actions for "), BATCH)
        self.assertIn("Ban callsign", content)
        self.assertNotIn("Ban internet IP", content)
        self.assertNotIn('name="days"', content)
        href = re.search(r'id="more-rows"[^>]*href="([^"]+)"', content)[1]
        page.req.query = dict(parse_qsl(urlsplit(unescape(href)).query))
        response = await admin_analytics.fragment(page)
        self.assertEqual(json.loads(response.text)["next"], "")
        sql, args = history.query.await_args.args
        self.assertIn("at >= %s AND at < %s AND callsign = %s", sql)
        self.assertIn("(frames,id) > (%s,%s)", sql)
        self.assertIn("ORDER BY frames ASC, id ASC LIMIT %s", sql)
        self.assertEqual(
            args, (86400, 172800, "N0CALL", 40, UUID(int=BATCH), BATCH + 1)
        )

    async def test_totals_bound_archive_days_and_reverse_sort(self):
        history = History("")
        history.query = AsyncMock(return_value=[])
        query = {
            "start": "86401",
            "end": "259210",
            "view": "totals",
            "sort": "linked_seconds",
            "direction": "desc",
            "after": '[16,"N0CALL"]',
        }
        await Search.parse(query).rows(history)
        sql, args = history.query.await_args.args
        self.assertIn("day >= %s AND day < %s", sql)
        self.assertIn("(linked_seconds,callsign) < (%s,%s)", sql)
        self.assertEqual(args[-5:], (2, 3, 16, "N0CALL", BATCH + 1))

    async def test_fragment_requires_operator(self):
        page = self.page(None, {})
        page.role = "viewer"
        with self.assertRaises(web.HTTPForbidden):
            await admin_analytics.fragment(page)

    def test_invalid_bounds_sort_and_cursor(self):
        for change in (
            {"end": "1", "start": "1"},
            {"days": "367"},
            {"days": "0"},
            {"direction": "up"},
            {"sort": "unknown"},
            {"view": "missing"},
            {"after": "not a cursor"},
            {"after": '[0,"not a uuid"]'},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Search.parse(change)

    @staticmethod
    def page(history, query):
        class Request(dict):
            pass

        req = Request({ROLE: "operator"})
        req.query = query
        return AdminPage(SimpleNamespace(history=history, doc={}, settings={}), req)
