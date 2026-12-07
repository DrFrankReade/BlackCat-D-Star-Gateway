"""Exercise the announcement controls through the authenticated console."""

from html import unescape
import json
import re
import unittest

from test_admin import AdminHTTPFixture
from terminal.moderation import ANNOUNCEMENT_MAX_CHARS


class AnnouncementConsoleTests(AdminHTTPFixture, unittest.IsolatedAsyncioTestCase):
    async def test_radio_menu_targets_current_session_and_monitor_has_no_action(self):
        status = self.g.status()
        ip = "192.0.2.1"
        status["sessions"].extend(
            dict(ip=ip, terminal=call, callsign="TEST", session_id=session)
            for call, session in (("TEST   H", "first"), ("TEST   B", "second"))
        )
        self.g.enrollment["192.0.2.2"] = dict(terminal="OTHER  A", operator="OTHER")
        response = await self.client.get("/page/Radios", headers=self.headers("operator"))
        html = await response.text()
        self.assertEqual(response.status, 200, html)
        menus = [json.loads(unescape(item)) for item in re.findall(r'data-actions="([^"]+)"', html)]
        self.assertEqual(len(menus), 3)
        for actions, session in zip(menus[:2], ("first", "second")):
            announcement, = (a for a in actions if a.get("endpoint") == "announce")
            self.assertEqual(announcement["fields"], dict(radio_ip=ip, session_id=session))
            monitor, = (a for a in actions if a["label"] == "Monitor radio TX Stream")
            self.assertEqual(monitor, {"label": "Monitor radio TX Stream", "disabled": True})
        self.assertFalse(any(a["label"] in ("Send voice announcement", "Monitor radio TX Stream")
                             for a in menus[2]))
        self.assertIn(f'name="message" type="text" maxlength="{ANNOUNCEMENT_MAX_CHARS}"', html)
        viewer = await self.client.get("/page/Radios", headers=self.headers("viewer"))
        self.assertNotIn('data-actions=', await viewer.text())
        monitor = await self.client.post("/action/monitor", headers=self.headers("admin"))
        self.assertEqual(monitor.status, 404)
        self.g.rpc.assert_not_awaited()

    async def test_announcement_requires_authorized_current_form_with_one_short_message(self):
        endpoint = "/action/announce"
        form = dict(revision=self.g.revision, radio_ip="192.0.2.1", session_id="first",
                    message="Please release PTT.")
        for role, origin, updates, status in (
            ("viewer", True, {}, 403),
            ("operator", False, {}, 403),
            ("operator", True, {"revision": "stale"}, 409),
            ("operator", True, {"message": "  "}, 400),
            ("admin", True, {"message": "a" * (ANNOUNCEMENT_MAX_CHARS + 1)}, 400),
            ("admin", True, {"message": "a\nb"}, 400),
        ):
            with self.subTest(role=role, updates=updates):
                headers = self.headers(role)
                if not origin:
                    del headers["Origin"]
                res = await self.client.post(endpoint, headers=headers, data=form | updates)
                self.assertEqual(res.status, status, await res.text())
        duplicate = list(form.items()) + [("message", "again")]
        missing = {key: value for key, value in form.items() if key != "session_id"}
        for fields in (duplicate, missing):
            res = await self.client.post(endpoint, headers=self.headers("operator"), data=fields)
            self.assertEqual(res.status, 400)
        self.g.rpc.assert_not_awaited()

        for role in ("admin", "operator"):
            with self.subTest(role=role):
                res = await self.client.post(endpoint, headers=self.headers(role),
                                             data=form | {"message": " Please release PTT. "})
                self.assertEqual(res.status, 200, await res.text())
                self.assertIn("Voice announcement queued", await res.text())
                payload = {key: form[key] for key in ("radio_ip", "session_id", "message")}
                self.g.rpc.assert_awaited_once_with("announce", payload, revision=self.g.revision)
                recorded_actor, action, detail = self.g.history.audit.await_args.args
                self.assertEqual((recorded_actor, action), (role, "announce applied"))
                self.assertIn("192.0.2.1 session first", detail)
                self.assertNotIn(form["message"], detail)
                self.g.rpc.reset_mock()

    async def test_station_refusal_is_reported_without_success_confirmation(self):
        self.g.rpc.side_effect = ValueError("Radio session ended.")
        res = await self.client.post("/action/announce", headers=self.headers("operator"),
                                     data=dict(revision=self.g.revision, radio_ip="192.0.2.1",
                                               session_id="expired", message="Test"))
        self.assertEqual(res.status, 400)
        self.assertIn("Radio session ended", await res.text())
        self.assertEqual([c.args[1] for c in self.g.history.audit.await_args_list],
                         ["announce requested"])
