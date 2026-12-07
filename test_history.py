"""Persistence and overload behavior of the station's telemetry worker."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from terminal.history import History


class HistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_persists_counters_and_reopens_queue(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "queue.sqlite"
            history = History("", path)
            history.spool("init")
            worker = asyncio.create_task(history.write())
            try:
                history.put("submitted", "127.0.0.1", "N0CALL", "XLXPRV A", 2, [(0, bytes(12))])
                history.put("radio_rx", "127.0.0.2", "N0CALL", "XLXPRV A", 2, slot_count=8)
                await asyncio.wait_for(history.queue.join(), 2)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual((history.pending_frames, history.lost), (0, 0))
            restarted = History("", path)
            rows = restarted.spool("read")
            self.assertEqual(
                [(row[6], row[7]) for row in rows], [("submitted", 1), ("radio_rx", 8)]
            )
            self.assertEqual(rows[0][8], 9)
            with self.assertRaises(ValueError):
                restarted.spool("remove", rows)
            restarted.spool("delete", rows[:1])
            self.assertEqual(restarted.spool("read"), rows[1:])

    def test_frame_budget_rejects_before_enqueue(self):
        history = History("")
        history.pending_frames = 150000
        history.put("submitted", "127.0.0.1", "N0CALL", "XLXPRV A", 2, [(0, bytes(12))])
        self.assertTrue(history.queue.empty())
        self.assertEqual((history.pending_frames, history.lost), (150000, 1))
