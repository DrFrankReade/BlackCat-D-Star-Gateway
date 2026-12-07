"""Settings and directory activation must reject malformed input before replacing live state."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

import tomlkit

from terminal.config import Directory, load_config
from terminal.hosts import HostDirectory, HostDirectoryError, MAX_DIRECTORY_BYTES
from terminal.notices import EVENTS, render


SEED = Path(__file__).with_name("gateway.toml")
HOSTS = b'{"reflectors":[{"name":"XRF757","reflector_type":"XRF","ipv4":"192.0.2.1"}]}'


class SettingsTests(unittest.TestCase):
    def config(self, **sections):
        doc = tomlkit.parse(SEED.read_text(encoding="utf-8"))
        doc["speech"]["enabled"] = False
        doc.update(sections)
        return load_config(tomlkit.dumps(doc))

    def test_private_room_and_moderation(self):
        rule = dict(action="mute", reason="test", match="192.0.2.0/24", expires=0)
        radio = dict(ip="192.0.2.4", operator="N0CALL", terminal="N0CALL T", startup="XLXPRV A")
        doc, settings, radios, rules, _, _ = self.config(
            rules=[rule], radios=[radio], private_tx={"XLXPRV A": "172.29.73.2"}
        )
        self.assertFalse(settings["allow_tx"])
        self.assertEqual(doc["private_tx"]["XLXPRV A"], "172.29.73.2")
        self.assertEqual(radios["192.0.2.4"], radio)
        self.assertEqual(str(rules[0][1]), rule["match"])

    def test_invalid_sections_have_validation_errors(self):
        radio = dict(ip="192.0.2.5", operator="N0CALL", terminal="N0CALL T")
        rule = dict(match="N0CALL", action="ban", reason="test")
        for section in (
            {"station": {"allow_tx": 1}},
            {"station": {"cowboy_linking": "false"}},
            {"station": {"public_relay": "true"}},
            {"station": {"max_public_sessions": True}},
            {"station": {"max_public_sessions": 8193}},
            {"station": {"public_idle_seconds": 0}},
            {"station": {"radio_ping_seconds": -1}},
            {"station": {"radio_ping_seconds": True}},
            {"station": {"startup": False}},
            {"station": {"module": 0}},
            {"private_hosts": {"XLXPRV": 42}},
            {"private_tx": {"XLXPRV A": "172.29.73.3"}},
            {"private_hosts": {"XLXPRV": "8.8.8.8"}, "private_tx": {"XLXPRV A": "8.8.8.8"}},
            {"radios": {}},
            {"radios": [radio, radio]},
            {"radios": [dict(radio, terminal=" ")]},
            {"rules": [dict(rule, expires=float("nan"))]},
            {"rules": [dict(rule, expires=-1)]},
            {"rules": [dict(rule, match=False)]},
            {"rules": [dict(rule, reason=False)]},
        ):
            with self.subTest(section=section), self.assertRaises(ValueError):
                self.config(**section)

    def test_template_fields_are_literal_and_bounded(self):
        for text in ("{target.__class__}", "{target:1000000}", "{target!r}", "{0}", "{missing}"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.config(notices={"linked": {"speech": text}})
        templates = self.config(notices={"linked": {"speech": "{{literal}} {target}"}})[4]
        self.assertEqual(templates["linked"][0].format(target="A"), "{literal} A")

    def test_cowboy_link_defaults_and_existing_notice_overrides(self):
        # Older station files stored all then-current notices, including operator edits.
        previous = {k: dict(speech=v[0], display=v[1]) for k, v in EVENTS.items() if k != "cowboy_link"}
        previous["linked"]["speech"] = "Now monitoring {target}."
        doc, settings, _, _, templates, speech = self.config(notices=previous)
        self.assertFalse(settings["cowboy_linking"])
        self.assertEqual(templates["linked"][0], previous["linked"]["speech"])
        self.assertNotIn("cowboy_link", doc["notices"])
        _, text, display, error = render(speech, "cowboy_link", "REF012 A", templates)
        target = " ".join(speech.target_words("REF012 A"))
        self.assertEqual((text, display, error), (
            f"Linked to {target} - Please repeat your last transmission.", "LINKED REF012 A", "",
        ))

        _, settings, _, _, templates, _ = self.config(
            station={"cowboy_linking": True}, notices={"cowboy_link": {"display": "REPEAT {room}"}},
        )
        self.assertTrue(settings["cowboy_linking"])
        self.assertEqual(templates["cowboy_link"], (EVENTS["cowboy_link"][0], "REPEAT {room}"))

    def test_talk_alias_settings(self):
        self.assertEqual(self.config()[1]["talk_aliases"], ["RPTTX", "REFTX"])
        for values, expected in (([], []), ([" rpttx ", "air"], ["RPTTX", "AIR"])):
            self.assertEqual(self.config(station=dict(talk_aliases=values))[1]["talk_aliases"], expected)
        for invalid in ("RPTTX", ["tx", "TX"], [" TALK"], ["CQCQCQ"], ["E"], ["XLXPRVA"],
                        ["XLXPRVAL"], ["N0CALL"], ["A/B"], ["ABCDEFGHI"], ["ß"], [""]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.config(station=dict(talk_aliases=invalid))

    def test_retired_daily_host_check_is_ignored_on_load_and_save(self):
        doc, settings, *_ = self.config(station={"daily_hosts_check": True, "callsign": "N0CALL"})
        self.assertNotIn("daily_hosts_check", settings)
        self.assertNotIn("daily_hosts_check", tomlkit.dumps(doc))
        self.assertEqual(settings["callsign"], "N0CALL")


class DirectoryTests(unittest.TestCase):
    def test_active_timestamp_changes_only_on_version_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = root / "seed.json"
            seed.write_bytes(HOSTS)
            directory = Directory(root, seed)
            os.utime(directory.marker, (1000, 1000))
            directory = Directory(root, seed)
            directory.activate(directory.stage(HOSTS))
            self.assertEqual(directory.marker.stat().st_mtime, 1000)
            updated = directory.stage(HOSTS.replace(b"XRF757", b"XRF758"))
            self.assertEqual(directory.marker.stat().st_mtime, 1000)
            directory.activate(updated)
            self.assertGreater(directory.marker.stat().st_mtime, 1000)

    def test_invalid_stages_keep_the_active_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seed = root / "seed.json"
            seed.write_bytes(HOSTS)
            directory = Directory(root, seed)
            expected = hashlib.sha256(HOSTS).hexdigest()
            for invalid in (b"\xff", b'{"reflectors":[false]}', b"x" * (MAX_DIRECTORY_BYTES + 1)):
                with self.assertRaises(ValueError):
                    directory.stage(invalid)
            self.assertEqual(directory.marker.read_text(), expected)
            self.assertIsNotNone(directory.hosts.find_exact("XRF757"))
            (directory.path / expected).write_bytes(HOSTS.replace(b"XRF757", b"XRF758"))
            with self.assertRaisesRegex(ValueError, "does not match"):
                directory.activate(expected)
            self.assertIsNotNone(directory.hosts.find_exact("XRF757"))

    def test_schema_and_encoding(self):
        path = Path("seed.json")
        indexed = HostDirectory.from_bytes(b"\xef\xbb\xbf" + HOSTS, path)
        self.assertEqual(indexed.require_exact("XRF757").ipv4, "192.0.2.1")
        for invalid in (b"[]", b"{}", b'{"reflectors":[{}]}', HOSTS.replace(b'"XRF757"', b"32")):
            with self.assertRaises(HostDirectoryError):
                HostDirectory.from_bytes(invalid, path)
