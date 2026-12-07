"""Exercise the admin HTTP boundary without a live station or reflector."""

import asyncio
import base64
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import encode_basic_auth, FormData
from aiohttp.test_utils import TestClient, TestServer
import tomlkit

from terminal.admin import application
from terminal.config import notice_templates
from terminal.history import History
from terminal.notices import EVENTS
from terminal.admin_pages import PAGES
from terminal.control import control, moderate_session, tune_radio


class StationControlTests(unittest.IsolatedAsyncioTestCase):
    async def exchange(self, gateway, **request):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(request).encode() + b"\n")
        writer = Mock(drain=AsyncMock())
        await control(gateway, reader, writer)
        writer.close.assert_called_once()
        return json.loads(writer.write.call_args.args[0])

    async def test_stale_setting_or_directory_version_is_rejected_before_mutation(self):
        directory = Mock(version="active")
        gateway = SimpleNamespace(lock=asyncio.Lock(), revision="current", directory=directory, apply=Mock())
        stale = await self.exchange(gateway, op="settings", revision="old", value="settings")
        self.assertIn("Settings changed", stale["error"])
        gateway.apply.assert_not_called()
        stale = await self.exchange(gateway, op="activate", revision="current", value=["previous", "candidate"])
        self.assertIn("active host file changed", stale["error"])
        directory.activate.assert_not_called()
        result = await self.exchange(gateway, op="activate", revision="current", value=["active", "candidate"])
        self.assertEqual(result, {"result": "current"})
        directory.activate.assert_called_once_with("candidate")

    async def test_snapshot_and_edits_return_the_current_revision(self):
        gateway = SimpleNamespace(status=lambda: {"rooms": []}, events=[], sequence=4, revision="old",
                                  directory=Mock(version="active"), lock=asyncio.Lock())
        gateway.apply = Mock(side_effect=lambda value, save: setattr(gateway, "revision", "new"))
        result = await self.exchange(gateway, op="settings", revision="old", value="updated")
        self.assertEqual(result, {"result": "new"})
        gateway.apply.assert_called_once_with("updated", save=True)
        view = await self.exchange(gateway, op="snapshot")
        self.assertEqual(view["result"], dict(status={"rooms": []}, events=[], sequence=4,
                                              revision="new", directory="active"))
        self.assertEqual(await self.exchange(gateway, op="unknown", revision="new"),
                         {"error": "Unknown control operation"})

    async def test_announce_addresses_exact_live_session_even_behind_shared_nat(self):
        ip = "192.0.2.10"
        phone = Mock(control_ip=ip, session_id="phone")
        other = Mock(control_ip=ip, session_id="desktop")
        gateway = SimpleNamespace(lock=asyncio.Lock(), revision="current", radios={1: phone, 2: other})
        data = dict(radio_ip=ip, session_id="phone", message="Please identify.")
        for session in ("", "ended", None):
            response = await self.exchange(gateway, op="announce", revision="current",
                                           value={**data, "session_id": session})
            self.assertIn("ended", response["error"])
        phone.queue_announcement.assert_not_called()
        result = await self.exchange(gateway, op="announce", revision="current", value=data)
        self.assertEqual(result, {"result": "current"})
        phone.queue_announcement.assert_called_once_with("Please identify.")
        other.queue_announcement.assert_not_called()


class AdminHTTPFixture:
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state = Path(temp.name)
        history = SimpleNamespace(
            audit=AsyncMock(),
            analytics=AsyncMock(return_value=[]),
            query=AsyncMock(return_value=[]),
            lost=0,
            error="",
        )
        last = {"ready": {"ports": []}}
        marker = state / "active"
        marker.write_text("v1")
        status = dict(
            sessions=[],
            rooms=[],
            counts={},
            last=last,
            scheduler_p99_late_ms=0,
            scheduler_slots=0,
            telemetry_pending=0,
        )
        self.g = SimpleNamespace(
            state=state,
            history=history,
            refresh=AsyncMock(),
            rpc=AsyncMock(),
            last=last,
            lock=asyncio.Lock(),
            revision="a" * 64,
            status=status.copy,
            started=0,
            events=[],
            sequence=0,
            rooms=[],
            radios=[],
            enrollment={},
            settings={"allow_tx": False},
            doc=tomlkit.document(),
            templates={},
            directory=SimpleNamespace(version="v1", path=state, hosts=[], marker=marker),
        )
        self.client = TestClient(TestServer(application(self.g)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def headers(self, role):
        token = (self.g.state / (role + ".token")).read_text()
        return {
            "Authorization": encode_basic_auth(role, token),
            "Origin": str(self.client.make_url("/").origin()),
        }


class AdminTests(AdminHTTPFixture, unittest.IsolatedAsyncioTestCase):
    async def test_admin_pages_and_limited_status(self):
        for page in PAGES:
            with self.subTest(page=page):
                response = await self.client.get("/page/" + page, headers=self.headers("admin"))
                self.assertEqual(response.status, 200, await response.text())
                self.assertIn(f"<h1>{page}</h1>", await response.text())
        status = await (await self.client.get("/status")).json()
        self.assertNotIn("sessions", status)
        self.assertNotIn("counts", status)

    async def test_authentication_and_page_permissions(self):
        secret = base64.b64encode("admin:é".encode()).decode()
        for auth in ("", "Basic " + secret, "Unknown scheme"):
            response = await self.client.get("/", headers={"Authorization": auth})
            self.assertEqual(response.status, 401)
        for page in ("Settings", "Analytics", "Moderation"):
            response = await self.client.get("/page/" + page, headers=self.headers("viewer"))
            self.assertEqual(response.status, 403)

    async def test_link_requires_origin_role_and_current_revision(self):
        data = dict(revision=self.g.revision, radio_ip="127.0.0.2", room="xlxprv a")
        for headers in (self.headers("viewer"), self.headers("admin") | {"Origin": "null"}):
            response = await self.client.post("/action/link", data=data, headers=headers)
            self.assertEqual(response.status, 403)
        response = await self.client.post(
            "/action/link", data=data | {"revision": "old"}, headers=self.headers("admin")
        )
        self.assertEqual(response.status, 409)
        self.g.rpc.assert_not_awaited()

        # A refresh while writing the audit entry must not grant a newer form revision.
        def refresh_revision(*_):
            self.g.revision = "b" * 64

        self.g.history.audit.side_effect = refresh_revision
        response = await self.client.post(
            "/action/link", headers=self.headers("operator"), data=data, allow_redirects=False
        )
        self.assertEqual(response.status, 303)
        self.g.rpc.assert_awaited_once_with(
            "link", ["127.0.0.2", "xlxprv a"], revision=data["revision"]
        )

    async def test_rejects_invalid_form_shapes(self):
        headers = self.headers("admin")
        response = await self.client.post(
            "/action/upload", headers=headers, data={"revision": self.g.revision, "file": "hello"}
        )
        self.assertEqual(response.status, 400)
        fields = FormData()
        fields.add_field("revision", self.g.revision)
        fields.add_field("revision", self.g.revision)
        fields.add_field("version", "v1")
        response = await self.client.post("/action/activate", headers=headers, data=fields)
        self.assertEqual(response.status, 400)
        response = await self.client.post("/action/fetch", headers=headers)
        self.assertEqual(response.status, 404)
        self.g.history.audit.assert_not_awaited()

    async def test_internet_ban_post_is_moderator_only_and_bound_to_a_session(self):
        fields = dict(radio_ip="208.67.222.222", session_id="f" * 24, hours="1")
        data = dict(revision=self.g.revision, **fields)
        for role, changes, status in (
            ("viewer", {}, 403),
            ("operator", {"internet_ip": "208.67.220.220"}, 400),
            ("operator", {"revision": "out-of-date"}, 409),
        ):
            response = await self.client.post(
                "/action/ban-ip", headers=self.headers(role), data=data | changes,
                allow_redirects=False,
            )
            self.assertEqual(response.status, status)
        self.g.rpc.assert_not_awaited()
        response = await self.client.post(
            "/action/ban-ip", headers=self.headers("operator"), data=data, allow_redirects=False,
        )
        self.assertEqual(response.status, 303)
        self.g.rpc.assert_awaited_once_with("ban-ip", fields, revision=self.g.revision)

    async def test_enrollment_and_moderation(self):
        async def save(role, action, fields):
            self.g.rpc.reset_mock()
            res = await self.client.post(
                "/action/" + action,
                headers=self.headers(role),
                data={"revision": self.g.revision, **fields},
                allow_redirects=False,
            )
            self.assertEqual(res.status, 303, await res.text())
            operation, document = self.g.rpc.await_args.args
            self.assertEqual(operation, "settings")
            self.g.doc = tomlkit.parse(document)

        radio = dict(
            radio_ip="127.0.0.2", terminal="n0call t", operator="n0call", startup="inherit"
        )
        await save("admin", "enroll", radio)
        self.assertEqual(self.g.doc["radios"][0]["terminal"], "N0CALL T")
        self.assertNotIn("startup", self.g.doc["radios"][0])
        self.assertEqual(self.g.doc["radios"][0]["ingress"], "lan")
        await save("admin", "enroll", {**radio, "ingress": "relay"})
        self.assertEqual(self.g.doc["radios"][0]["ingress"], "relay")
        rule = dict(match="n0call", mode="mute", reason="Testing", hours="1")
        await save("operator", "rule", rule)
        self.assertEqual(self.g.doc["rules"][0]["match"], "N0CALL")
        await save("operator", "revoke", {"match": "n0call"})
        self.assertEqual(self.g.doc["rules"], [])
        await save("admin", "remove", {"radio_ip": "127.0.0.2"})
        self.assertEqual(self.g.doc["radios"], [])

    async def test_transmission_checkbox_updates_only_the_master_setting(self):
        self.g.doc = tomlkit.parse('[station]\ncallsign = "N0CALL"\n# preserve this comment\n')
        headers = self.headers("admin")
        for enabled in (True, False):
            data = {"revision": self.g.revision}
            if enabled:
                data["allow_tx"] = "on"
            response = await self.client.post("/action/client-tx", headers=headers, data=data,
                                              allow_redirects=False)
            self.assertEqual(response.status, 303)
            op, raw = self.g.rpc.await_args.args
            self.assertEqual(op, "settings")
            self.assertIn("# preserve this comment", raw)
            self.g.doc = tomlkit.parse(raw)
            self.assertEqual(dict(self.g.doc["station"]), dict(callsign="N0CALL", allow_tx=enabled))
            self.g.settings["allow_tx"] = enabled
            page = await self.client.get("/page/Settings", headers=headers)
            checkbox = 'type="checkbox" name="allow_tx"'
            markup = await page.text()
            self.assertIn(checkbox, markup)
            self.assertEqual(checkbox + " checked" in markup, enabled)

    async def test_talk_alias_form_updates_only_aliases(self):
        headers = self.headers("admin")
        self.g.doc = tomlkit.parse('[station]\nallow_tx = false\n')
        page = await self.client.get("/page/Settings", headers=headers)
        self.assertIn('value="RPTTX, REFTX"', await page.text())
        for value, expected in (("rpttx, air", ["RPTTX", "AIR"]), ("", [])):
            data = dict(aliases=value, revision=self.g.revision)
            response = await self.client.post("/action/talk-aliases", data=data, headers=headers,
                                              allow_redirects=False)
            self.assertEqual(response.status, 303)
            self.assertEqual(tomlkit.parse(self.g.rpc.await_args.args[1])["station"],
                             dict(allow_tx=False, talk_aliases=expected))
        self.g.rpc.reset_mock()
        response = await self.client.post("/action/talk-aliases", headers=headers,
                                          data=dict(revision=self.g.revision, aliases="TALK"))
        self.assertEqual(response.status, 400)
        self.g.rpc.assert_not_awaited()

    async def test_cowboy_linking_checkbox_preserves_client_tx_and_notice_overrides(self):
        headers = self.headers("admin")
        self.g.doc = tomlkit.parse('[station]\nallow_tx = true\n[notices.linked]\ndisplay = "ON AIR"\n')
        self.g.settings["allow_tx"] = True
        form = {"revision": self.g.revision}
        for enabled in (True, False):
            data = form | ({"cowboy_linking": "on"} if enabled else {})
            response = await self.client.post("/action/cowboy-linking", headers=headers,
                                              data=data, allow_redirects=False)
            self.assertEqual(response.status, 303, await response.text())
            operation, raw = self.g.rpc.await_args.args
            self.assertEqual(operation, "settings")
            self.g.doc = tomlkit.parse(raw)
            self.assertEqual(self.g.doc["station"], {"allow_tx": True, "cowboy_linking": enabled})
            self.assertEqual(self.g.doc["notices"]["linked"]["display"], "ON AIR")
            self.g.settings["cowboy_linking"] = enabled
            page = await self.client.get("/page/Settings", headers=headers)
            self.assertEqual(page.status, 200)
            checkbox = 'type="checkbox" name="cowboy_linking"'
            markup = await page.text()
            self.assertIn(checkbox, markup)
            self.assertEqual(checkbox + " checked" in markup, enabled)

        self.g.rpc.reset_mock()
        for role, changes, status in (
            ("operator", {}, 403),
            ("admin", {"revision": "stale"}, 409),
            ("admin", {"cowboy_linking": "false"}, 400),
        ):
            response = await self.client.post("/action/cowboy-linking", headers=self.headers(role),
                                              data=form | changes, allow_redirects=False)
            self.assertEqual(response.status, status)
        self.g.rpc.assert_not_awaited()

    async def test_cowboy_notice_editor_selection_save_reset_and_preview(self):
        headers = self.headers("admin")
        self.g.templates = notice_templates({})
        path = "/page/Settings?event=cowboy_link"
        page = await self.client.get(path, headers=headers)
        markup = await page.text()
        self.assertEqual(page.status, 200, markup)
        self.assertEqual(markup.count('action="/action/notice"'), 1)
        self.assertIn(EVENTS["cowboy_link"][0], markup)
        self.assertIn("{target}", markup)
        self.assertIn("{room}", markup)
        self.assertIn('action="/action/preview"', markup)

        async def save(op, raw, **_kwargs):
            self.assertEqual(op, "settings")
            self.g.doc = tomlkit.parse(raw)
            self.g.templates = notice_templates(self.g.doc.unwrap())

        self.g.rpc.side_effect = save
        data = dict(revision=self.g.revision, event="cowboy_link",
                    speech="Repeat on {target}.", display="AGAIN {room}")
        for changes in ({}, {"reset": "speech"}):
            response = await self.client.post("/action/notice", headers=headers, data=data | changes,
                                              allow_redirects=False)
            self.assertEqual(response.status, 303, await response.text())
            self.assertEqual(response.headers["Location"], path + "#voice-defaults")
            expected = EVENTS["cowboy_link"][0] if changes else data["speech"]
            self.assertEqual(self.g.templates["cowboy_link"], (expected, data["display"]))

        self.g.render_notice = AsyncMock(return_value=([], "Repeat on REF030 C.", "AGAIN REF030 C", ""))
        self.g.speech = SimpleNamespace(pcm=lambda *_: bytes(160))
        preview = await self.client.post("/action/preview", headers=headers,
                                         data=dict(revision=self.g.revision, event="cowboy_link", room="REF030C"))
        self.assertEqual(preview.content_type, "audio/wav")
        self.assertEqual(preview.headers["X-DStar-Display"], "AGAIN REF030 C")
        self.assertTrue((await preview.read()).startswith(b"RIFF"))
        self.g.render_notice.assert_awaited_once_with("cowboy_link", "REF030 C")

    async def test_transmission_checkbox_requires_a_current_admin_form(self):
        for role, fields, status in (
            ("operator", {}, 403),
            ("viewer", {}, 403),
            ("admin", {"revision": "stale"}, 409),
            ("admin", {"allow_tx": "false"}, 400),
            ("admin", {"unexpected": "1"}, 400),
        ):
            response = await self.client.post("/action/client-tx", headers=self.headers(role),
                                              data={"revision": self.g.revision, **fields},
                                              allow_redirects=False)
            self.assertEqual(response.status, status)
        self.g.rpc.assert_not_awaited()

    async def test_browser_settings_save_normalizes_crlf(self):
        response = await self.client.post("/action/settings", headers=self.headers("admin"),
                                          data=dict(revision=self.g.revision, toml="[station]\r\nallow_tx = true\r\n"),
                                          allow_redirects=False)
        self.assertEqual(response.status, 303)
        self.g.rpc.assert_awaited_once_with("settings", "[station]\nallow_tx = true\n", revision=self.g.revision)

    async def test_preview_and_revision_restore(self):
        self.g.templates = {"linked": ("Linked", "LINKED")}
        self.g.render_notice = AsyncMock(return_value=([], "Linked", "LINKED", ""))
        self.g.speech = SimpleNamespace(pcm=lambda *_: bytes(160))
        response = await self.client.post(
            "/action/preview",
            headers=self.headers("admin"),
            data=dict(revision=self.g.revision, event="linked", room="xlxprva"),
        )
        self.assertEqual(
            response.status, 200, await response.text() if response.status != 200 else ""
        )
        self.assertTrue((await response.read()).startswith(b"RIFF"))
        self.g.render_notice.assert_awaited_once_with("linked", "XLXPRV A")
        version = "1" * 64
        saved = self.g.state / "config-history"
        saved.mkdir()
        (saved / (version + ".toml")).write_text("setting = true")
        response = await self.client.post(
            "/action/rollback",
            headers=self.headers("admin"),
            data=dict(revision=self.g.revision, version=version),
            allow_redirects=False,
        )
        self.assertEqual(response.status, 303)
        self.g.rpc.assert_awaited_once_with("settings", "setting = true", revision=self.g.revision)

    async def test_notice_reset_backup_import_and_revision_label(self):
        headers = self.headers("admin")
        async def apply(op, raw, **kwargs):
            self.assertEqual(op, "settings")
            doc = tomlkit.parse(raw)
            self.g.templates = notice_templates(doc.unwrap())
            self.g.doc = doc
        self.g.rpc.side_effect = apply
        data = dict(revision=self.g.revision, event="linked", speech="Now linked to {target}.",
                    display="ROOM {room}")
        self.g.doc["notices"] = {"idle": {"display": "WAITING"}}
        async def post(action, fields):
            return await self.client.post("/action/" + action, headers=headers,
                                          data=fields, allow_redirects=False)
        self.assertEqual((await post("notice", data)).status, 303)
        self.assertEqual(self.g.templates["linked"], (data["speech"], data["display"]))
        backup = await self.client.get("/settings/download", headers=headers)
        payload = await backup.read()
        self.assertEqual(tomlkit.parse(payload.decode()).unwrap(), self.g.doc.unwrap())
        self.assertEqual((await self.client.get("/settings/download", headers=self.headers("operator"))).status, 403)
        self.assertEqual((await post("notice", data | {"reset": "speech"})).status, 303)
        self.assertEqual(self.g.templates["linked"], (EVENTS["linked"][0], data["display"]))
        self.assertEqual((await post("notice", data | {"reset": "display"})).status, 303)
        self.assertEqual(self.g.templates["linked"], EVENTS["linked"])
        self.assertEqual(self.g.templates["idle"][1], "WAITING")
        file = FormData()
        file.add_field("revision", self.g.revision)
        file.add_field("file", payload, filename="backup.toml")
        self.assertEqual((await post("import-settings", file)).status, 303)
        self.assertEqual(self.g.templates["linked"][1], "ROOM {room}")
        version = "f" * 64
        folder = self.g.state / "config-history"
        folder.mkdir()
        (folder / (version + ".toml")).write_bytes(payload)
        self.assertEqual((await post("label-version", dict(revision=self.g.revision,
                              version=version, label="Before tuning"))).status, 303)
        page = await (await self.client.get("/page/Settings", headers=headers)).text()
        self.assertRegex(page, r"\d{4}-\d{2}-\d{2} \d\d:\d\d:\d\d UTC Before tuning")

    async def test_audit_is_rotated_and_page_is_removed(self):
        response = await self.client.get("/page/Audit", headers=self.headers("admin"))
        self.assertEqual(response.status, 404)
        path = self.g.state / "admin-audit.jsonl"
        history = History("", audit_path=path)
        for generation in range(2):
            path.write_bytes(bytes([generation]) * (2 * 1024 * 1024))
            await history.audit("operator", "notice applied", "linked")
        self.assertEqual(json.loads(path.read_text())["detail"], "linked")
        self.assertEqual(path.with_suffix(".jsonl.1").read_bytes()[0], 1)

    def test_control_validates_tunes_before_scheduling(self):
        radio = Mock(control_ip="127.0.0.2")
        self.g.radios = {"127.0.0.2": radio}
        for value in (["127.0.0.2", "bogus"], ["127.0.0.3", "XLXPRV A"], [None, "XLXPRV A"]):
            with self.assertRaises(ValueError):
                tune_radio(self.g, "link", value)
        radio.admin_tune.assert_not_called()
        tune_radio(self.g, "link", ["127.0.0.2", "xlxprva"])
        radio.admin_tune.assert_called_once_with("link", "XLXPRV A")

    async def test_shared_control_address_tunes_and_kicks_one_session(self):
        ip = "208.67.222.222"
        primary = Mock(control_ip=ip, session_id="home")
        phone = Mock(control_ip=ip, session_id="phone")
        self.g.radios = {ip: primary, "secondary": phone}
        self.g.remove = Mock(side_effect=self.g.radios.pop)
        self.g.event = Mock()
        with self.assertRaisesRegex(ValueError, "Multiple radio sessions"):
            tune_radio(self.g, "link", [ip, "REF030 C"])
        form = dict(revision=self.g.revision, radio_ip=ip, room="REF030 C", session_id="phone")
        response = await self.client.post(
            "/action/link", headers=self.headers("operator"), data=form, allow_redirects=False
        )
        self.assertEqual(response.status, 303)
        args = self.g.rpc.await_args.args
        self.assertEqual(args, ("link", [ip, "REF030 C", "phone"]))
        tune_radio(self.g, *args)
        phone.admin_tune.assert_called_once_with("link", "REF030 C")
        primary.admin_tune.assert_not_called()
        moderate_session(self.g, "kick", form)
        self.assertEqual(self.g.radios, {ip: primary})
        with self.assertRaisesRegex(ValueError, "ended"):
            moderate_session(self.g, "kick", form)
        with self.assertRaisesRegex(ValueError, "ended"):
            tune_radio(self.g, *args)

    async def test_upload_and_candidate_review(self):
        version = "1" * 64
        self.g.directory.stage = Mock(return_value=version)
        form = FormData()
        form.add_field("revision", self.g.revision)
        form.add_field("file", b'{"reflectors":[]}', filename="hosts.json")
        headers = self.headers("admin")
        response = await self.client.post(
            "/action/upload", data=form, headers=headers, allow_redirects=False
        )
        self.assertEqual(response.status, 303)
        self.g.directory.stage.assert_called_once_with(b'{"reflectors":[]}')
        self.assertIn("/page/Settings?version=" + version, response.headers["Location"])
        self.g.rpc.assert_not_awaited()
        (self.g.directory.path / version).touch()
        self.g.directory.diff = Mock(return_value={"added": ["REF222"]})
        response = await self.client.get("/page/Hosts", headers=headers)
        page = await response.text()
        self.assertIn("Host file last updated", page)
        self.assertNotIn("Check Pi-Star", page)
        self.assertNotIn("Active version", page)
        self.assertNotIn("?version=" + version, page)
        self.g.directory.diff.assert_not_called()
        response = await self.client.get(
            "/page/Hosts", params={"version": version}, headers=headers
        )
        self.assertIn("REF222", await response.text())
        self.g.directory.diff.assert_called_once_with(version)
        response = await self.client.post(
            "/action/activate", headers=headers,
            data=dict(revision=self.g.revision, active_version="v1", version=version),
            allow_redirects=False,
        )
        self.assertEqual(response.status, 303)
        self.g.rpc.assert_awaited_once_with("activate", ["v1", version], revision=self.g.revision)

    async def test_host_search_and_pagination_boundaries(self):
        self.g.directory.hosts = [
            SimpleNamespace(name=f"XRF{n:03}", reflector_type="XRF", ipv4=f"8.8.8.{n}")
            for n in range(1, 53)
        ]
        url = "/page/Reflector%20Hosts"
        headers = self.headers("viewer")
        search = dict(q="xrf", size="25", page="2")
        page = await (await self.client.get(url, params=search, headers=headers)).text()
        self.assertIn(">XRF026<", page)
        self.assertNotIn(">XRF025<", page)
        self.assertNotIn(">XRF051<", page)
        self.assertIn("26–50 of 52", page)
        self.assertIn("q=xrf&amp;size=25&amp;page=3", page)
        self.assertNotIn("row-actions", page)
        last = await self.client.get(url, params=search | {"page": "99"}, headers=headers)
        self.assertIn("51–52 of 52", await last.text())
        empty = await self.client.get(url, params={"q": "<x>"}, headers=headers)
        self.assertIn("No matching hosts.", await empty.text())
        bad = await self.client.get(url, params={"size": "500"}, headers=headers)
        self.assertEqual(bad.status, 400)

    async def test_overview_count_and_live_replay(self):
        self.g.events = [
            dict(id=n, time="2026-12-05T11:00:01.687132+00:00", event=f"activity-{n}")
            for n in range(1, 32)
        ]
        self.g.events[-2]["event"] = "muted"
        self.g.sequence = 31
        headers = self.headers("viewer")
        page = await (await self.client.get("/?size=25", headers=headers)).text()
        self.assertIn('data-limit="25" data-since="31"', page)
        self.assertIn("activity-6<", page)
        self.assertNotIn("activity-5<", page)
        self.assertNotIn("muted", page)
        self.assertNotIn("687132", page)
        async with self.client.get("/events?since=29", headers=headers) as response:
            self.assertEqual(await response.content.readline(), b"id: 31\n")
            line = await response.content.readline()
            self.assertIn(b"activity-31", line)
            self.assertNotIn(b"muted", line)

    async def test_radio_list_distinguishes_enrollment_and_observed_addresses(self):
        self.g.enrollment["192.168.1.10"] = dict(terminal="TEST1 T", operator="TEST1")
        self.g.status()["sessions"].append(dict(
            ip="8.8.8.8", ingress="relay", terminal="TEST2 T", callsign="TEST2",
            session_id="live", state="idle", radio_ip="", internet_ip="8.8.8.8",
        ))
        self.g.doc["rules"] = [dict(match="TEST1", action="mute", reason="test")]
        body = await (await self.client.get("/page/Radios", headers=self.headers("admin"))).text()
        self.assertIn("<td>Unavailable</td><td>8.8.8.8</td>", body)
        self.assertIn("<td>192.168.1.10</td><td>Unavailable</td>", body)
        self.assertEqual(body.count("Ban internet IP"), 1)
        self.assertEqual(body.count("Kick radio"), 1)
        self.assertIn("<td>Inhibited</td>", body)
        self.assertNotIn("Save radio", body)
        self.assertNotIn("Remove enrollment", body)

    async def test_radios_sharing_an_ip_have_distinct_rows_and_endpoints(self):
        sessions = self.g.status()["sessions"]
        for module, media_ip, port in (("T", "8.8.8.8", 40000), ("H", "8.8.4.4", 55348)):
            sessions.append(dict(
                ip="8.8.8.8", ingress="relay", terminal="TEST2 " + module, callsign="TEST2",
                session_id="session-" + module, state="idle", radio_ip="", internet_ip="8.8.8.8",
                media_ip=media_ip, media_port=port,
            ))
        body = await (await self.client.get("/page/Radios", headers=self.headers("admin"))).text()
        self.assertEqual(body.count("Kick radio"), 2)
        for session in sessions:
            self.assertIn(f'<td>{session["terminal"]}</td>', body)
            self.assertIn(f'<td>{session["media_ip"]}:{session["media_port"]}</td>', body)
            self.assertIn(session["session_id"], body)

    async def test_export_escapes_formula_text(self):
        self.g.history.query.return_value = [{"callsign": "  =1+1", "frames": 10}]
        response = await self.client.get("/export?days=1", headers=self.headers("operator"))
        self.assertIn("'  =1+1,10", await response.text())
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        response = await self.client.get("/export", headers=self.headers("viewer"))
        self.assertEqual(response.status, 403)
