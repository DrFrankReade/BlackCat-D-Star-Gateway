"""Bounded reads of the session log and retained callsign totals."""

import json
import math
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode
from .admin_lists import page_size

SESSIONS = {
    "started": "Started",
    "callsign": "Callsign",
    "room": "Reflector",
    "kind": "Activity",
    "duration": "Duration (s)",
    "frames": "Frames",
    "voice_bytes": "Voice (B)",
    "picture_bytes": "Picture (B)",
    "text_bytes": "Text (B)",
}
TOTALS = {
    "callsign": "Callsign",
    "tx_seconds": "TX attempts (s)",
    "submitted_seconds": "Submitted (s)",
    "linked_seconds": "Linked (s)",
    "voice_bytes": "Voice (B)",
    "picture_bytes": "Picture (B)",
    "pictures": "Pictures",
    "text_bytes": "Text (B)",
    "texts": "Texts",
}
BATCH = 50
VIEWS = {
    "local": "Local activity", "reflector": "Reflector traffic",
    "exceptions": "Exceptions", "sessions": "All records", "totals": "Callsign totals",
}
EXCEPTIONS = ("muted", "disabled", "busy")
VIEW_KINDS = {
    "local": ("voice", "talk", "link", "shortcut", "unlink", *EXCEPTIONS),
    "reflector": ("upstream_rx",),
    "exceptions": EXCEPTIONS,
}
ACTIVITY = {
    "voice": "Local transmission", "talk": "Talk request", "link": "Link request",
    "shortcut": "Shortcut link", "unlink": "Unlink request", "muted": "Transmit inhibited",
    "disabled": "Transmit disabled", "busy": "Busy", "upstream_rx": "Reflector transmission",
    "radio_rx": "Radio delivery", "submitted": "Submitted media", "membership": "Linked interval",
    "info": "Information request", "echo": "Echo", "unmapped": "Unmapped request",
}
COMPACT = {k: SESSIONS[k] for k in ("started", "callsign", "room", "kind", "duration")}


@dataclass(frozen=True)
class Search:
    start: int
    end: int
    view: str
    sort: str
    direction: str
    filters: dict
    after: tuple | None
    text: str = ""
    size: int = 10
    number: int = 0  # Set only for numbered reads; exports and scrolling use cursors.

    @classmethod
    def parse(cls, query):
        end = int(query.get("end", int(time.time()) + 1))
        # Support existing bookmarks and CSV requests that used a days parameter.
        span = int(query["days"]) * 86400 if "days" in query else 3600
        start = int(query.get("start", end - span))
        if not (0 <= start < end <= 253402300799 and end - start <= 366 * 86400):
            raise ValueError("Choose a time period of up to 366 days.")
        legacy_totals = "days" in query and query.get("sort") in TOTALS
        default_view = "sessions" if "days" in query else "local"
        view = query.get("view", "totals" if legacy_totals else default_view)
        if view not in VIEWS:
            raise ValueError("Unknown analytics view")
        columns = TOTALS if view == "totals" else SESSIONS if view == "sessions" else COMPACT
        sort = query.get("sort", "tx_seconds" if view == "totals" else "started")
        direction = query.get("direction", "desc")
        if sort not in columns or direction not in ("asc", "desc"):
            raise ValueError("Unknown sort order")
        filters = {}
        if view != "totals":
            for key in ("callsign", "room", "kind"):
                value = query.get(key, "").strip()
                if len(value) > 128:
                    raise ValueError("Filter value is too long")
                if value:
                    filters[key] = value.lower() if key == "kind" else value.upper()
        after = parse_cursor(query["after"], view, sort) if "after" in query else None
        text = query.get("q", "").strip()
        if len(text) > 128:
            raise ValueError("Search is limited to 128 characters")
        scroll = query.get("size") == "scroll" or ("after" in query and "size" not in query)
        return cls(start, end, view, sort, direction, filters, after, text,
                   0 if scroll else page_size(query))

    @property
    def columns(self):
        if self.view == "totals":
            return TOTALS
        return SESSIONS if self.view == "sessions" else COMPACT

    def params(self):
        return dict(
            start=self.start,
            end=self.end,
            view=self.view,
            sort=self.sort,
            direction=self.direction,
            size=self.size or "scroll",
            **({"q": self.text} if self.text else {}),
            **self.filters,
        )

    def page_url(self, **changes):
        return "/page/Analytics?" + urlencode(self.params() | changes)

    async def rows(self, history, limit=BATCH + 1):
        if self.view == "totals":
            return await history.analytics(self, limit)
        conditions = ["at >= %s", "at < %s"]
        args = [self.start, self.end]
        if self.view in VIEW_KINDS:
            conditions.append("kind = ANY(%s)")
            args.append(list(VIEW_KINDS[self.view]))
        for key, value in self.filters.items():
            conditions.append(key + " = %s")
            args.append(value)
        sql = """SELECT id,at AS started,callsign,room,kind,
                 round(greatest(0,ended-at)::numeric)::bigint AS duration,
                 frames,voice_bytes,picture_bytes,text_bytes FROM traffic WHERE """
        sql += " AND ".join(conditions)
        return await self.window(history, sql, args, "id", limit)

    async def window(self, history, sql, args, tie, limit):
        # Both identifiers and direction come exclusively from the validated schema.
        order = self.direction.upper()
        columns = "*, count(*) OVER() AS match_count" if self.number else "*"
        rows_sql = f"SELECT {columns} FROM (" + sql + ") records"
        conditions = []
        if self.text:
            term = self.text.lower()
            parts = ["strpos(lower(callsign), %s) > 0"]
            args.append(term)
            if self.view != "totals":
                parts.extend(["strpos(lower(room), %s) > 0", "strpos(kind, %s) > 0", "kind = ANY(%s)"])
                args.extend([term, term, [k for k, label in ACTIVITY.items() if term in label.lower()]])
            conditions.append("(" + " OR ".join(parts) + ")")
        if self.after is not None:
            comparison = ">" if self.direction == "asc" else "<"
            conditions.append(f"({self.sort},{tie}) {comparison} (%s,%s)")
            args.extend(self.after)
        if conditions:
            rows_sql += " WHERE " + " AND ".join(conditions)
        rows_sql += f" ORDER BY {self.sort} {order}, {tie} {order} LIMIT %s"
        args.append(limit)
        if self.number > 1:
            rows_sql += " OFFSET %s"
            args.append((self.number - 1) * limit)
        return await history.query(rows_sql, tuple(args))

    def cursor(self, row):
        tie = "callsign" if self.view == "totals" else "id"
        return json.dumps([row[self.sort], str(row[tie])], separators=(",", ":"))


def parse_cursor(encoded, view, sort):
    try:
        if len(encoded) > 600:
            raise ValueError
        pair = json.loads(encoded)
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError
        value, tie = pair
        if not isinstance(tie, str) or len(tie) > 128:
            raise ValueError
        if view != "totals":
            tie = uuid.UUID(tie)
        if sort in {"callsign", "kind", "room"}:
            if not isinstance(value, str) or len(value) > 128:
                raise ValueError
        elif sort == "started":
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError
        elif type(value) is not int or not -(2**63) <= value < 2**63:
            raise ValueError
        return value, tie
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Invalid page cursor") from exc
