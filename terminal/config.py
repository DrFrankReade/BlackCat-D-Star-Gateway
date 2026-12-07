"""Validated station settings and content-addressed host directory versions."""

import hashlib
import ipaddress
import math
import os
import re
import string
import tempfile
from pathlib import Path

import tomlkit

from speech import Speech, TARGET
from .hosts import HostDirectory, MAX_DIRECTORY_BYTES, read_directory_bytes
from .notices import EVENTS, NOTICE_VARIABLES, display_cycle

DEFAULTS = dict(
    callsign="",
    module="B",
    allow_tx=False,
    cowboy_linking=False,
    public_relay=False,
    max_public_sessions=1024,
    public_idle_seconds=300,
    radio_ping_seconds=14,
    startup="",
    shortcut="",
    talk_aliases=["RPTTX", "REFTX"],
    handshake=15,
    dplus_silence=30,
    peer_silence=60,
    retry_budget=300,
    stream_gap=1.5,
    tx_limit=180,
    empty_grace=10,
    lease_hours=12,
    max_rooms=64,
    detail_days=30,
    audit_days=90,
)
BOUNDS = {
    "handshake": (1, 120),
    "dplus_silence": (5, 300),
    "peer_silence": (5, 300),
    "retry_budget": (1, 3600),
    "stream_gap": (0.2, 10),
    "tx_limit": (1, 300),
    "empty_grace": (0, 60),
    "lease_hours": (0.1, 168),
    "max_rooms": (1, 256),
    "detail_days": (1, 3650),
    "audit_days": (1, 3650),
}


def atomic(path, data):
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


PRIVATE_NETWORKS = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)
OPERATOR = re.compile(r"[A-Z0-9/]{1,7}")
TERMINAL = re.compile(r"[A-Z0-9/ ]{1,8}")


def table(data, name):
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a TOML table")
    return value


def records(data, name):
    rows = data.get(name, [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{name} must be an array of TOML tables")
    return rows


def validate_target(value):
    if not isinstance(value, str) or (value and not TARGET.fullmatch(value)):
        raise ValueError("Use a six-character reflector and module, e.g. XRF757 B")


def talk_aliases(values):
    if not isinstance(values, list) or len(values) > 12:
        raise ValueError("Use a list of up to 12 TALK aliases")
    aliases = []
    for value in values:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]{1,8}", value.strip()):
            raise ValueError("Each TALK alias must contain 1–8 ASCII letters")
        word = value.strip().upper()
        reflector = TARGET.fullmatch(word[:6] + " " + word[6:7])
        if (word in ("TALK", "HOTSPOT", "CQCQCQ", "L", "U", "I", "E") or word in aliases
                or (reflector and (len(word) == 7 or word.endswith("L")))):
            raise ValueError(f"Duplicate or reserved TALK alias: {word}")
        aliases.append(word)
    return aliases


def station_settings(data):
    settings = DEFAULTS | table(data, "station")
    call, module = settings["callsign"], settings["module"]
    if not isinstance(call, str) or (call and not OPERATOR.fullmatch(call)):
        raise ValueError("Invalid gateway callsign")
    if not isinstance(module, str) or not re.fullmatch("[A-Z]", module):
        raise ValueError("Invalid gateway callsign or module")
    for key in ("allow_tx", "cowboy_linking", "public_relay"):
        if type(settings[key]) is not bool:
            raise ValueError(f"{key} must be true or false")
    for key, maximum in (("max_public_sessions", 8192), ("public_idle_seconds", 86400)):
        if type(settings[key]) is not int or not 1 <= settings[key] <= maximum:
            raise ValueError(f"{key} must be an integer between 1 and {maximum}")
    for key, (lo, hi) in BOUNDS.items():
        if type(settings[key]) not in (int, float) or not lo <= settings[key] <= hi:
            raise ValueError(f"{key} must be between {lo} and {hi}")
    validate_target(settings["startup"])
    interval = settings["radio_ping_seconds"]
    if type(interval) is not int or not 0 <= interval <= 3600:
        raise ValueError("radio_ping_seconds must be a whole number from 0 to 3600")
    validate_target(settings["shortcut"])
    settings["talk_aliases"] = talk_aliases(settings["talk_aliases"])
    return settings


def ipv4(value):
    if not isinstance(value, str):
        raise ValueError("IPv4 address must be in dotted-decimal notation")
    return ipaddress.IPv4Address(value)


def validate_private_endpoints(data):
    hosts = table(data, "private_hosts")
    for name, address in hosts.items():
        addr = ipv4(address)
        if not TARGET.fullmatch(name + " A") or addr.is_unspecified or addr.is_multicast:
            raise ValueError("Invalid local reflector override")
    for room, address in table(data, "private_tx").items():
        if not TARGET.fullmatch(room) or address != hosts.get(room[:6]):
            raise ValueError("Private TX needs an exact room and matching private host address")
        addr = ipv4(address)
        if not any(addr in net for net in PRIVATE_NETWORKS):
            raise ValueError("Private TX requires an RFC 1918 address")


def radio_enrollments(data):
    radios = {}
    for row in records(data, "radios"):
        if row.get("ingress", "lan") not in ("lan", "relay"):
            raise ValueError("Radio ingress must be lan or relay")
        ip = str(ipv4(row.get("ip")))
        terminal, operator = row.get("terminal"), row.get("operator")
        if (
            not isinstance(terminal, str)
            or not terminal.strip()
            or not TERMINAL.fullmatch(terminal)
        ):
            raise ValueError("Invalid radio terminal callsign")
        if not isinstance(operator, str) or not OPERATOR.fullmatch(operator):
            raise ValueError("Invalid radio operator callsign")
        if ip in radios:
            raise ValueError("Duplicate radio IP")
        validate_target(row.get("startup", ""))
        radios[ip] = row
    return radios


def moderation_rules(data):
    rules = []
    for r in records(data, "rules"):
        reason = r.get("reason")
        if (
            r.get("action") not in ("ban", "mute", "block")
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ValueError("Moderation requires an action and reason")
        if not isinstance(r.get("match"), str):
            raise ValueError("Moderation requires a callsign, IP address or CIDR")
        key = r["match"].strip().upper()
        if r["action"] == "block":
            network = None
            if not key.startswith("REFLECTOR:") or not TARGET.fullmatch(key[10:] + " A"):
                raise ValueError("Reflector blocks require REFLECTOR: followed by a reflector name")
        else:
            try:
                network = ipaddress.ip_network(key, strict=True)
            except ValueError:
                network = None
                if not TERMINAL.fullmatch(key):
                    raise ValueError("Use a callsign, IP address or CIDR")
        expiry = r.get("expires", 0)
        if type(expiry) not in (float, int) or not math.isfinite(expiry) or expiry < 0:
            raise ValueError("Rule expiry must be a finite, nonnegative timestamp")
        rules.append((key, network, r["action"], float(expiry)))
    return rules


def plain_template(text, fields):
    """Allow literal braces and named placeholders, without Python object access or format specs."""
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("Template must be text up to 4096 characters")
    for _, field, spec, conversion in string.Formatter().parse(text):
        if field is not None and (field not in fields or spec or conversion):
            raise ValueError(f"Use plain placeholders for {', '.join(fields)}")
    return text


def notice_templates(data):
    notices = table(data, "notices")
    templates = {}
    for key, (spoken, screen) in EVENTS.items():
        override = table(notices, key)
        spoken = plain_template(override.get("speech", spoken), NOTICE_VARIABLES["speech"])
        screen = plain_template(override.get("display", screen), NOTICE_VARIABLES["display"])
        display_cycle(screen.format(room="XRF999 Z"))
        templates[key] = spoken, screen
    return templates


def station_speech(data):
    for text in table(data, "messages").values():
        plain_template(text, ("target", "reason"))
    try:
        return Speech(data)
    except OSError:
        # A missing codec must not prevent registration or status on the display.
        data["speech"]["enabled"] = False
        return Speech(data)


def load_config(raw):
    """Validate all sections before constructing a replacement runtime configuration."""
    doc = tomlkit.parse(raw)
    # Older generated configurations include a retired host-download setting.
    station = doc.get("station")
    if isinstance(station, dict):
        station.pop("daily_hosts_check", None)
    data = doc.unwrap()
    settings = station_settings(data)
    validate_private_endpoints(data)
    radios = radio_enrollments(data)
    rules = moderation_rules(data)
    templates = notice_templates(data)
    try:
        speech = station_speech(data)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid speech configuration: {exc}") from exc
    return doc, settings, radios, rules, templates, speech


class Directory:
    def __init__(self, state, seed, reader=False):
        self.path = state / "hosts"
        self.path.mkdir(exist_ok=True)
        self.marker = self.path / "active"
        # The active marker's timestamp records when this version became active.
        if reader or self.marker.exists():
            self.version = self.marker.read_text().strip()
            self.hosts = self.candidate(self.version)
        else:
            self.activate(self.stage(read_directory_bytes(Path(seed))))

    def stage(self, data):
        if len(data) > MAX_DIRECTORY_BYTES:
            raise ValueError("Directory is too large")
        version = hashlib.sha256(data).hexdigest()
        path = self.path / version
        HostDirectory.from_bytes(data, path)
        atomic(path, data)
        return version

    def candidate(self, version):
        if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version):
            raise ValueError("Invalid directory version")
        path = self.path / version
        data = read_directory_bytes(path)
        if hashlib.sha256(data).hexdigest() != version:
            raise ValueError("Stored directory does not match its version")
        return HostDirectory.from_bytes(data, path)

    def activate(self, version):
        hosts = self.candidate(version)
        if version != getattr(self, "version", None):
            atomic(self.marker, version.encode())
        self.hosts, self.version = hosts, version

    def diff(self, version):
        def index(hosts):
            return {e.name: (e.reflector_type, e.ipv4) for e in hosts}

        old, new = index(self.hosts), index(self.candidate(version))
        return dict(
            added=sorted(new.keys() - old.keys()),
            removed=sorted(old.keys() - new.keys()),
            changed=sorted(k for k in old.keys() & new.keys() if old[k] != new[k]),
            quarantined=sorted(k for k, (_, ip) in new.items() if not public(ip)),
        )


def public(ip):
    addr = ipaddress.IPv4Address(ip)
    return addr.is_global and not addr.is_multicast and not addr.is_reserved
