"""Persist metadata and reduce application frames outside the UDP event loop."""

import asyncio
import time
import uuid
import sqlite3
import json
from datetime import datetime, timezone
from collections import Counter

import psycopg
from psycopg.rows import dict_row

from .analytics import TOTALS
from .rsms1 import RsMs1Receiver

SCHEMA = """
CREATE TABLE IF NOT EXISTS traffic (
 id uuid PRIMARY KEY, at double precision NOT NULL, ended double precision NOT NULL,
 radio text NOT NULL, callsign text NOT NULL, room text NOT NULL, kind text NOT NULL,
 frames integer DEFAULT 0, voice_bytes integer DEFAULT 0, picture_bytes integer DEFAULT 0,
 pictures integer DEFAULT 0, text_bytes integer DEFAULT 0, texts integer DEFAULT 0);
CREATE INDEX IF NOT EXISTS traffic_time ON traffic(at);
CREATE INDEX IF NOT EXISTS traffic_user ON traffic(callsign,at);
CREATE TABLE IF NOT EXISTS audit (
 id bigserial PRIMARY KEY, at timestamptz DEFAULT now(), actor text, action text, detail text);
CREATE TABLE IF NOT EXISTS daily (
 day integer, callsign text, tx_seconds double precision, linked_seconds numeric,
 submitted_seconds numeric,voice_bytes bigint,picture_bytes bigint,pictures bigint,text_bytes bigint,texts bigint,
 PRIMARY KEY(day,callsign));
"""


def classify(frames):
    receiver = RsMs1Receiver(assemble_images=False)
    receiver.start_stream(1)
    stats = Counter(frames=len(frames))
    seen = set()

    def consume(events):
        for event in events:
            f = event.fields
            if event.kind == "app_picture":
                key = (f["picture_id"], f["tile_x"], f["tile_y"])
                if key not in seen:
                    stats["picture_bytes"] += f["tile_bytes"]
                    stats["pictures"] += int(f["complete"])
                    seen.add(key)
            elif event.kind == "app_text" and f.get("checksum_ok"):
                stats["texts"] += 1
                stats["text_bytes"] += len(f["text"].encode())

    for seq, payload in frames:
        fast, events = receiver.feed(1, seq, payload)
        if not fast:
            stats["voice_bytes"] += 9
        consume(events)
    consume(receiver.end_stream(1))
    return stats


class History:
    def __init__(self, dsn, spool_path=None, *, audit_path=None):
        self.audit_path = audit_path
        self.dsn = dsn
        self.queue = asyncio.Queue(512)
        self.lost = 0
        self.error = ""
        self.spool_path = spool_path
        self.db_seen = time.monotonic()
        self.pending_frames = 0

    async def start(self):
        self.conn = await psycopg.AsyncConnection.connect(
            self.dsn, autocommit=True, row_factory=dict_row
        )
        await self.conn.execute(SCHEMA)
        await asyncio.to_thread(self.spool, "init")
        self.task = asyncio.create_task(self.write())
        self.sender = asyncio.create_task(self.flush())

    def spool(self, op, value=None):
        # Only reduced counters reach the persistent retry queue.
        from contextlib import closing

        with closing(sqlite3.connect(self.spool_path, timeout=5)) as db, db:
            if op == "init":
                db.execute(
                    "CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY,payload TEXT)"
                )
            elif op == "insert":
                if db.execute("SELECT count(*) FROM pending").fetchone()[0] >= 100000:
                    raise OverflowError("Telemetry spool full")
                db.execute(
                    "INSERT INTO pending VALUES (?,?)", (value[0], json.dumps(value))
                )
            elif op == "read":
                return [
                    json.loads(r[0])
                    for r in db.execute(
                        "SELECT payload FROM pending ORDER BY rowid LIMIT 128"
                    )
                ]
            elif op == "delete":
                db.executemany(
                    "DELETE FROM pending WHERE id=?", [(v[0],) for v in value]
                )
            else:
                raise ValueError("Unknown telemetry spool operation")

    def put(self, kind, radio, my, room, start, frames=None, slot_count=0):
        row = (str(uuid.uuid4()), start, time.time(), radio, my, room, kind)
        if self.queue.full() or self.pending_frames + len(frames or ()) > 150000:
            self.lost += 1
        else:
            self.pending_frames += len(frames or ())
            self.queue.put_nowait((row, frames, slot_count))

    async def write(self):
        while True:
            row, frames, slot_count = await self.queue.get()
            try:
                stats = (
                    await asyncio.to_thread(classify, frames)
                    if frames
                    else Counter(frames=slot_count)
                )
            except Exception:
                self.lost += 1
                stats = Counter(frames=len(frames))
            values = row + tuple(
                stats[k]
                for k in (
                    "frames",
                    "voice_bytes",
                    "picture_bytes",
                    "pictures",
                    "text_bytes",
                    "texts",
                )
            )
            try:
                await asyncio.to_thread(self.spool, "insert", values)
            except (OSError, sqlite3.Error, OverflowError) as exc:
                self.lost += 1
                self.error = type(exc).__name__
            self.pending_frames -= len(frames or ())
            self.queue.task_done()

    async def flush(self):
        while True:
            try:
                rows = await asyncio.to_thread(self.spool, "read")
                if self.conn.closed:
                    self.conn = await psycopg.AsyncConnection.connect(
                        self.dsn, autocommit=True, row_factory=dict_row
                    )
                if rows:
                    async with self.conn.cursor() as cur:
                        await cur.executemany(
                            "INSERT INTO traffic VALUES ("
                            + ",".join(["%s"] * 13)
                            + ") ON CONFLICT DO NOTHING",
                            rows,
                        )
                    await asyncio.to_thread(self.spool, "delete", rows)
                else:
                    await self.conn.execute("SELECT 1")
                self.db_seen = time.monotonic()
                self.error = ""
            except (psycopg.Error, sqlite3.Error) as exc:
                self.error = type(exc).__name__
                await asyncio.sleep(2)
            await asyncio.sleep(0.5)

    async def archive(self, days):
        cutoff = (int(time.time() // 86400) - days) * 86400
        # Keep aggregation and deletion in the same transaction.
        async with await psycopg.AsyncConnection.connect(self.dsn) as conn:
            await conn.execute(
                """WITH expired AS (
                    DELETE FROM traffic WHERE ended < %s RETURNING *
                )
                INSERT INTO daily
                SELECT floor(at/86400)::int,callsign,
                sum(CASE WHEN kind IN ('voice','muted','busy','disabled','talk') THEN ended-at ELSE 0 END),
                coalesce((SELECT sum(upper(r)-lower(r)) FROM unnest(
                    range_agg(numrange(at::numeric,greatest(at,ended)::numeric,'[)')) FILTER (WHERE kind='membership')) r),0),
                sum(frames)*0.02,sum(voice_bytes),sum(picture_bytes),sum(pictures),sum(text_bytes),sum(texts)
                FROM expired WHERE kind NOT IN ('upstream_rx','radio_rx') GROUP BY 1,2
                ON CONFLICT(day,callsign) DO UPDATE SET
                tx_seconds=daily.tx_seconds+excluded.tx_seconds,linked_seconds=daily.linked_seconds+excluded.linked_seconds,
                submitted_seconds=daily.submitted_seconds+excluded.submitted_seconds,
                voice_bytes=daily.voice_bytes+excluded.voice_bytes,picture_bytes=daily.picture_bytes+excluded.picture_bytes,
                pictures=daily.pictures+excluded.pictures,text_bytes=daily.text_bytes+excluded.text_bytes,texts=daily.texts+excluded.texts""",
                (cutoff,),
            )
            await conn.execute(
                "DELETE FROM daily WHERE day < %s", (int(time.time() // 86400) - 365,)
            )

    async def query(self, sql, args=()):
        async with await psycopg.AsyncConnection.connect(
            self.dsn, row_factory=dict_row
        ) as conn:
            cursor = await conn.execute(sql, args)
            return await cursor.fetchall() if cursor.description else []

    async def audit(self, actor, action, detail):
        # The admin process serializes requested/applied records under gateway.lock.
        entry = dict(time=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     actor=actor[:256], action=action[:128], detail=detail[:512])
        await asyncio.to_thread(self.append_audit, (json.dumps(entry) + "\n").encode())

    def append_audit(self, line):
        path = self.audit_path
        if path.exists() and path.stat().st_size + len(line) > 2 * 1024 * 1024:
            path.replace(path.with_name(path.name + ".1"))
        with path.open("ab") as log:
            log.write(line)

    async def analytics(self, search, limit):
        # Durations are clipped to the window. Discrete counters belong to the
        # start of each stream since individual frame timestamps are not retained.
        sql = """WITH rows AS (
          SELECT *, greatest(at,%s) AS first, least(ended,%s) AS last,
                 at >= %s AS started_here FROM traffic
          WHERE ended >= %s AND at < %s AND kind NOT IN ('upstream_rx','radio_rx')
        ), totals AS (
          SELECT callsign,
            sum(CASE WHEN kind IN ('voice','muted','busy','disabled','talk')
                     THEN greatest(0,last-first) ELSE 0 END) AS tx_seconds,
            sum(frames) FILTER (WHERE started_here)*0.02 AS submitted_seconds,
            sum(voice_bytes) FILTER (WHERE started_here) AS voice_bytes,
            sum(picture_bytes) FILTER (WHERE started_here) AS picture_bytes,
            sum(pictures) FILTER (WHERE started_here) AS pictures,
            sum(text_bytes) FILTER (WHERE started_here) AS text_bytes,
            sum(texts) FILTER (WHERE started_here) AS texts,
            range_agg(numrange(first::numeric,greatest(first,last)::numeric,'[)'))
              FILTER (WHERE kind='membership') AS ranges
          FROM rows GROUP BY callsign
        ), combined AS (
          SELECT callsign,tx_seconds,submitted_seconds,voice_bytes,picture_bytes,
                 pictures,text_bytes,texts,
                 (SELECT SUM(upper(r)-lower(r)) FROM unnest(ranges) r) AS linked_seconds
          FROM totals
          UNION ALL
          SELECT callsign,tx_seconds,submitted_seconds,voice_bytes,picture_bytes,
                 pictures,text_bytes,texts,linked_seconds
          FROM daily WHERE day >= %s AND day < %s
        ) SELECT callsign,"""
        sql += ",".join(
            f"round(coalesce(sum({field}),0)::numeric)::bigint AS {field}"
            for field in TOTALS
            if field != "callsign"
        )
        sql += " FROM combined GROUP BY callsign"
        args = [
            search.start,
            search.end,
            search.start,
            search.start,
            search.end,
            (search.start + 86399) // 86400,
            search.end // 86400,
        ]
        return await search.window(self, sql, args, "callsign", limit)
