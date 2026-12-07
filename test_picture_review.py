"""Exercise RS-MS1 receiver memory bounds and preserve full picture decoding."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

from terminal.notices import display_cycle
from terminal.protocols import NULL_AMBE_FRAME
from terminal.rsms1 import (
    FAST_SYNC_DV_PAYLOAD, RsMs1Receiver, build_text_frame, is_fast_data_payload,
    iter_fast_data_frames, prepare_picture,
)


class SlowDataReceptionTests(unittest.TestCase):
    def setUp(self):
        self.receiver = RsMs1Receiver()
        self.receiver.start_stream(1)

    def feed(self, slots):
        messages = []
        for sequence, slow in slots:
            fast, events = self.receiver.feed(1, sequence, NULL_AMBE_FRAME + slow)
            self.assertFalse(fast)
            messages.extend(event.fields["text"] for event in events if event.kind == "app_text")
        return messages

    def test_fast_data_classifier_distinguishes_serial_payloads_from_voice_sync(self):
        for size in (5, 20):
            first, second = iter_fast_data_frames(bytes(range(size)))
            self.assertTrue(is_fast_data_payload(first))
            self.assertTrue(is_fast_data_payload(second))
        self.assertTrue(is_fast_data_payload(FAST_SYNC_DV_PAYLOAD))
        ordinary_voice = NULL_AMBE_FRAME + FAST_SYNC_DV_PAYLOAD[-3:]
        near_sync = bytes([FAST_SYNC_DV_PAYLOAD[0] ^ 1]) + FAST_SYNC_DV_PAYLOAD[1:]
        for payload in (None, b"", ordinary_voice, near_sync):
            with self.subTest(payload=payload):
                self.assertFalse(is_fast_data_payload(payload))

    def test_twenty_character_display_and_duplicate_suppression(self):
        message = "0123456789ABCDEFGHIJ"
        cycle = display_cycle(message)
        # Losing an even slot leaves its five-character block incomplete.
        self.assertEqual(self.feed((n, s) for n, s in enumerate(cycle) if n != 4), [])
        self.assertEqual(self.feed(enumerate(cycle)), [message])
        self.assertEqual(self.feed(enumerate(cycle)), [])
        self.assertEqual(self.feed(enumerate(display_cycle("NEXT MESSAGE"))), ["NEXT MESSAGE"])

    def test_serial_text_over_voice_slow_data(self):
        frame = build_text_frame("N0CALL", "CQCQCQ", "slow data")
        slots = []
        for index in range(0, len(frame), 5):
            payload = frame[index : index + 5]
            block = bytes([0x30 + len(payload)]) + payload.ljust(5, b"\0")
            for half in (block[:3], block[3:]):
                slots.append(bytes(a ^ b for a, b in zip(half, bytes.fromhex("704f93"))))
        self.assertEqual(self.feed(enumerate(slots, start=1)), ["slow data"])


class PositionReceptionTests(unittest.TestCase):
    def receive_position(self, sentence):
        logger = Mock()
        receiver = RsMs1Receiver(logger)
        receiver.start_stream(1)
        receiver.feed(1, 0, FAST_SYNC_DV_PAYLOAD)
        events = []
        for sequence, payload in enumerate(iter_fast_data_frames(sentence), start=1):
            _, arrived = receiver.feed(1, sequence, payload)
            events.extend(arrived)
        events.extend(receiver.end_stream(1))
        logged = [
            call.args for call in logger.log_event.call_args_list
            if call.args[0] in ("app_gps", "app_warning")
        ]
        self.assertEqual(logged, [(event.kind, event.message) for event in events])
        return events

    def test_nmea_and_gpsa_report_the_same_coordinate_format(self):
        cases = (
            (b"$GPRMC,000000,A,1230.00,S,04515.00,W\r\n", "-12.5000 -45.2500"),
            (b"$GPGGA,000000,1230.00,N,04515.00,E,1,06\n", "12.5000 45.2500"),
            (b"$GPGGA,000000,9000.00,S,18000.00,W\r", "-90.0000 -180.0000"),
            (b"$$CRC0000,TEST:!1230.00N/04515.00W>\r", "12.5000 -45.2500"),
            # Legacy text coordinates are displayed in uppercase when conversion is unavailable.
            (b"$GPRMC,000000,A,12.5,n,45.25,e\r", "12.5N 45.25E"),
        )
        for sentence, expected in cases:
            with self.subTest(sentence=sentence):
                event, = self.receive_position(sentence)
                self.assertEqual(event.kind, "app_gps")
                self.assertEqual(event.message, expected)
                self.assertEqual(event.fields, {"coordinates": expected})

    def test_no_fix_out_of_range_and_truncated_sentences(self):
        for sentence in (
            b"$GPRMC,,V,1230.00,N,04515.00,E\r",
            b"$GPGGA,,1230.00,N,04515.00,E,0\r",
            b"$GPRMC,,A,1260.00,N,04515.00,W\r",
            b"$GPGGA,,1230.00,N,18000.01,E\r",
        ):
            with self.subTest(sentence=sentence):
                self.assertEqual(self.receive_position(sentence), [])
        for sentence in (b"$GPRMC,,V\r", b"$GPGGA,,1230.00,N\r"):
            with self.subTest(sentence=sentence):
                warning, = self.receive_position(sentence)
                self.assertEqual(warning.kind, "app_warning")
                self.assertIn("truncated NMEA coordinates", warning.message)


class PictureReceptionTests(unittest.TestCase):
    def test_metadata_mode_verifies_the_same_tiles_without_allocating_a_canvas(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "picture.png"
            Image.new("RGB", (160, 120), "red").save(path)
            picture = prepare_picture(
                path, "N0CALL", "CQCQCQ", "160x120", 50, "Stretch", 6, "radio"
            )
        for assemble in (True, False):
            with self.subTest(assemble=assemble):
                receiver = RsMs1Receiver(assemble_images=assemble)
                receiver.start_stream(1)
                state = receiver._streams[1]
                for frame in picture.payload.split(b"\r"):
                    if frame.strip(b"\x00"):
                        (final,) = receiver._feed_bytes(state, frame + b"\r")
                self.assertEqual(final.kind, "app_picture")
                self.assertTrue(final.fields["complete"])
                self.assertEqual(final.fields["received"], 80)
                if assemble:
                    self.assertEqual(final.fields["caption"], "radio")
                    self.assertEqual(final.fields["image"].size, (160, 120))
                    self.assertGreater(final.fields["image"].getpixel((40, 40))[0], 240)
                else:
                    self.assertIsNone(final.fields["image"])
                    self.assertIsNone(receiver._pictures[final.fields["picture_id"]].image)
                    self.assertFalse(receiver._captions)

    def test_pending_captions_and_partial_frames_are_bounded(self):
        receiver = RsMs1Receiver()
        receiver.start_stream(41)
        state = receiver._streams[41]
        for number in range(16):
            (event,) = receiver._feed_bytes(
                state, build_text_frame("N0CALL", "CQCQCQ", "hello", picture_number=number)
            )
            self.assertTrue(event.fields["checksum_ok"])
        self.assertEqual(len(receiver._captions), 8)
        (warning,) = receiver._feed_bytes(state, b"$$Msg," + b"x" * 8192 + b"\r")
        self.assertEqual(warning.kind, "app_warning")
        (event,) = receiver._feed_bytes(state, build_text_frame("N0CALL", "CQCQCQ", "recovered"))
        self.assertEqual(event.fields["text"], "recovered")
