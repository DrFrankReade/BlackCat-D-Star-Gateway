"""Load and query the bundled D-Star reflector host directory."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from typing import Iterable, Iterator, Mapping

from .protocols import (
    Protocol,
    ReflectorTarget,
    parse_target,
)


HOSTS_FILENAME = "DStar_Hosts.json"
MAX_DIRECTORY_BYTES = 4_000_000
_DIRECTORY_NAME_RE = re.compile(r"^[A-Z0-9]{1,8}$")


class HostDirectoryError(ValueError):
    """The host directory exists but does not have the expected schema."""


class HostNotFoundError(LookupError):
    """An exact reflector name is absent from the loaded directory."""


def read_directory_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        data = handle.read(MAX_DIRECTORY_BYTES + 1)
    if len(data) > MAX_DIRECTORY_BYTES:
        raise HostDirectoryError("Directory is too large")
    return data


@dataclass(frozen=True, slots=True)
class HostEntry:
    name: str
    reflector_type: str
    ipv4: str

    @classmethod
    def from_record(cls, record: object) -> HostEntry:
        if not isinstance(record, dict):
            raise HostDirectoryError("expected an object")
        try:
            fields = (record["name"], record["reflector_type"], record["ipv4"])
        except KeyError as exc:
            raise HostDirectoryError(f"missing {exc.args[0]!r}") from exc
        if not all(isinstance(value, str) for value in fields):
            raise HostDirectoryError("name, reflector_type, and ipv4 must be strings")
        return cls(*fields)

    def __post_init__(self) -> None:
        name = self.name.strip().upper()
        reflector_type = self.reflector_type.strip().upper()
        if not _DIRECTORY_NAME_RE.fullmatch(name):
            raise HostDirectoryError(f"invalid directory name {self.name!r}")
        if reflector_type not in {"REF", "XRF", "DCS"}:
            raise HostDirectoryError(f"invalid reflector type {self.reflector_type!r}")
        # Entries named XLXnnn intentionally carry reflector_type DCS.  Other
        # non-prefixed REF records in the upstream directory are D-Plus
        # gateways and remain indexable, though parse_target() will not offer
        # them as reflector choices in this listener.
        if name.startswith("REF") and reflector_type != "REF":
            raise HostDirectoryError(f"{name} must have reflector type REF")
        if name.startswith("XRF") and reflector_type != "XRF":
            raise HostDirectoryError(f"{name} must have reflector type XRF")
        if name.startswith(("DCS", "XLX")) and reflector_type != "DCS":
            raise HostDirectoryError(f"{name} must have reflector type DCS")
        try:
            address = str(ipaddress.IPv4Address(self.ipv4.strip()))
        except ipaddress.AddressValueError as exc:
            raise HostDirectoryError(f"{name} has invalid IPv4 address {self.ipv4!r}") from exc

        object.__setattr__(self, "name", name)
        object.__setattr__(self, "reflector_type", reflector_type)
        object.__setattr__(self, "ipv4", address)

    @property
    def protocol(self) -> Protocol:
        return {
            "REF": Protocol.DPLUS,
            "XRF": Protocol.DEXTRA,
            "DCS": Protocol.DCS,
        }[self.reflector_type]

    def target(self, module: str = "C") -> ReflectorTarget:
        return parse_target(self.name, module)


@dataclass(frozen=True, slots=True)
class ResolvedHost:
    target: ReflectorTarget
    host: str
    port: int
    source: Path

    @property
    def endpoint(self) -> tuple[str, int]:
        return self.host, self.port


class HostDirectory:
    """An immutable, exact-name index over ``DStar_Hosts.json``."""

    def __init__(self, entries: Iterable[HostEntry], source: Path) -> None:
        ordered = tuple(entries)
        by_name: dict[str, HostEntry] = {}
        for entry in ordered:
            if entry.name in by_name:
                raise HostDirectoryError(f"duplicate reflector entry {entry.name}")
            by_name[entry.name] = entry
        if not ordered:
            raise HostDirectoryError("host directory contains no reflector entries")
        self._entries = ordered
        self._by_name: Mapping[str, HostEntry] = by_name
        self.source = source.resolve()

    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "HostDirectory":
        source = (
            Path(path).expanduser().resolve()
            if path is not None
            else discover_hosts_path()
        )
        try:
            return cls.from_bytes(read_directory_bytes(source), source)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise HostDirectoryError(f"unable to read host directory {source}: {exc}") from exc

    @classmethod
    def from_bytes(cls, data: bytes, source: Path) -> HostDirectory:
        if len(data) > MAX_DIRECTORY_BYTES:
            raise HostDirectoryError("Directory is too large")
        try:
            document = json.loads(data.decode("utf-8-sig"))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise HostDirectoryError("Directory must contain valid UTF-8 JSON") from exc

        if not isinstance(document, dict):
            raise HostDirectoryError("host directory root must be a JSON object")
        records = document.get("reflectors")
        if not isinstance(records, list):
            raise HostDirectoryError("host directory must contain a 'reflectors' array")

        entries: list[HostEntry] = []
        for index, record in enumerate(records):
            try:
                entries.append(HostEntry.from_record(record))
            except HostDirectoryError as exc:
                raise HostDirectoryError(f"reflectors[{index}]: {exc}") from exc
        return cls(entries, source)

    def __len__(self) -> int:
        return len(self._entries)

    def __iter__(self) -> Iterator[HostEntry]:
        return iter(self._entries)

    @property
    def entries(self) -> tuple[HostEntry, ...]:
        return self._entries

    def find_exact(self, name: str | ReflectorTarget) -> HostEntry | None:
        """Find one complete six-character name, case-insensitively.

        Whitespace surrounding a string is ignored, but embedded modules,
        prefixes, and longer values do not match.
        """

        if isinstance(name, ReflectorTarget):
            key = name.name
        elif isinstance(name, str):
            key = name.strip().upper()
        else:
            raise TypeError("reflector name must be text or ReflectorTarget")
        return self._by_name.get(key)

    def require_exact(self, name: str | ReflectorTarget) -> HostEntry:
        entry = self.find_exact(name)
        if entry is None:
            raise HostNotFoundError(f"reflector {name!s} is not in {self.source}")
        return entry

    def resolve_target(
        self, target: str | ReflectorTarget, module: str | None = None
    ) -> ResolvedHost:
        selected = parse_target(target, module)
        entry = self.require_exact(selected)
        return ResolvedHost(selected, entry.ipv4, selected.port, self.source)


def host_path_candidates() -> tuple[Path, ...]:
    """Prefer the local directory and fall back to the private reflector example."""

    if getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
    else:
        base = Path(__file__).resolve().parent.parent
    return (base / HOSTS_FILENAME, base / "DStar_Hosts.example.json")


def discover_hosts_path() -> Path:
    """Locate the bundled host directory or raise ``FileNotFoundError``."""

    candidates = host_path_candidates()
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    searched = "\n  ".join(str(item.resolve(strict=False)) for item in candidates)
    raise FileNotFoundError(f"{HOSTS_FILENAME} was not found; searched:\n  {searched}")


@lru_cache(maxsize=1)
def load_default_host_directory() -> HostDirectory:
    """Load and cache the discovered directory for normal application use."""

    return HostDirectory.load()


def find_exact_host(
    name: str | ReflectorTarget,
    path: str | os.PathLike[str] | None = None,
) -> HostEntry | None:
    directory = HostDirectory.load(path) if path is not None else load_default_host_directory()
    return directory.find_exact(name)


__all__ = [
    "HOSTS_FILENAME",
    "HostDirectory",
    "HostDirectoryError",
    "HostEntry",
    "HostNotFoundError",
    "ResolvedHost",
    "discover_hosts_path",
    "find_exact_host",
    "host_path_candidates",
    "load_default_host_directory",
]
