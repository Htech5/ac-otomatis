import csv
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from data_logger import LOG_HEADERS, export_range, write_csv
from logger_data import BAUD_RATE, SEGMENT_SIZE, JsonLog, Reading, parse_frame, record_serial


LEGACY_FRAME = (
    b"DATA,3000,0.5,0,0.65,1.0,1.1,4.0,2.0,10.0,"
    b"25.5,60,nan,nan,24.2,62.5,23.4,68,231.1,0.513,108.9,0.250,50.0,0.92"
)
FRAME = LEGACY_FRAME + b",21.35,nan,22.45,23.55"
NOW = datetime(2026, 12, 8, 19, 30, tzinfo=timezone(timedelta(hours=7)))


class LoggerDataTest(unittest.TestCase):
    def test_firmware_frame_mapping_and_invalid_input(self):
        reading = parse_frame(FRAME, "COM12", NOW)
        self.assertEqual(reading.timestamp, "2026-12-08T19:30:00.000+07:00")
        self.assertEqual(reading.millis, 3000)
        self.assertEqual(reading.sensors["a4_ms"], 10)
        self.assertIsNone(reading.sensors["t2"])
        self.assertEqual(reading.sensors["h3"], 62.5)
        self.assertEqual(reading.sensors["pz_pf"], 0.92)
        self.assertEqual(reading.sensors["ds1"], 21.35)
        self.assertIsNone(reading.sensors["ds2"])
        self.assertEqual(reading.sensors["ds4"], 23.55)
        legacy = parse_frame(LEGACY_FRAME, "COM12", NOW)
        self.assertEqual(legacy.sensors["pz_pf"], 0.92)
        self.assertIsNone(legacy.sensors["ds1"])
        self.assertIsNone(parse_frame(b"#HEADER,millis", "COM12", NOW))
        for invalid in (FRAME[:-5], FRAME.replace(b"25.5", b"inf"), FRAME.replace(b"3000", b"4294967296")):
            with self.assertRaises(ValueError):
                parse_frame(invalid, "COM12", NOW)

    def test_csv_keeps_each_reading_in_one_row_and_supports_old_json(self):
        reading = parse_frame(FRAME, "COM12", NOW)
        old_reading = Reading((NOW - timedelta(seconds=1)).isoformat(), "COM7", 2000, {"a1_v": 0.125})
        with TemporaryDirectory() as folder:
            path = Path(folder) / "data.csv"
            write_csv(path, [reading, old_reading])
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                latest, oldest = reader
                self.assertEqual(tuple(reader.fieldnames), LOG_HEADERS)
            self.assertEqual(len(latest), 29)
            self.assertEqual(latest["Timestamp"], reading.timestamp)
            self.assertEqual(latest["Anemometer Atas 1 (V)"], "0.5")
            self.assertEqual(latest["Anemometer Atas 2 (V)"], "0.65")
            self.assertEqual(latest["Anemometer Bawah 1 (m/s)"], "4.0")
            self.assertEqual(latest["Anemometer Bawah 2 (m/s)"], "10.0")
            self.assertEqual(latest["DHT22 Atas 1 (°C)"], "25.5")
            self.assertEqual(latest["DHT22 Atas 2 (°C)"], "")
            self.assertEqual(latest["DHT22 Bawah 1 (%RH)"], "62.5")
            self.assertEqual(latest["DHT22 Bawah 2 (%RH)"], "68.0")
            self.assertEqual(latest["DS1 (°C)"], "21.35")
            self.assertEqual(latest["DS2 (°C)"], "")
            self.assertEqual(latest["PZEM faktor daya (PF)"], "0.92")
            self.assertEqual(oldest["COM"], "COM7")
            self.assertEqual(oldest["Anemometer Atas 1 (V)"], "0.125")
            self.assertEqual(oldest["DS1 (°C)"], "")
            with patch.object(Path, "replace", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    write_csv(path, [old_reading])
            self.assertEqual(list(Path(folder).iterdir()), [path])
            self.assertIn(reading.timestamp, path.read_text(encoding="utf-8-sig"))

    def test_json_rotation_restart_and_replace_failure(self):
        with TemporaryDirectory() as folder:
            log = JsonLog(folder)
            for i in range(SEGMENT_SIZE + 1):
                log.append(parse_frame(FRAME, "COM12", NOW + timedelta(seconds=i)))
            paths = sorted(Path(folder).rglob("*.json"))
            self.assertEqual(len(paths), 2)
            self.assertEqual(len(json.loads(paths[0].read_text())), SEGMENT_SIZE)
            self.assertIsNone(json.loads(paths[0].read_text())[0]["sensors"]["t2"])
            later = parse_frame(FRAME, "COM13", NOW + timedelta(seconds=SEGMENT_SIZE + 1))
            with patch("logger_data.os.replace", side_effect=PermissionError("locked")):
                with self.assertRaises(PermissionError):
                    log.append(later)
            self.assertEqual(len(json.loads(paths[1].read_text())), 1)
            log.append(later)
            restarted = JsonLog(folder)
            self.assertEqual(restarted.recent(1, 10)[0][-1], later)
            self.assertEqual(len(restarted.recent(1, 10)[0]), 2)
            self.assertEqual(len(restarted.recent(3600, 500)[0]), SEGMENT_SIZE + 2)

    def test_restart_includes_old_sessions_and_export_uses_inclusive_end(self):
        start, end = export_range("2026-12-07", "18:20", "2026-12-08", "19:30:05")
        with TemporaryDirectory() as folder:
            moments = [start - timedelta(milliseconds=1), start,
                       end - timedelta(milliseconds=1), end]
            readings = [parse_frame(FRAME, "COM12", moment) for moment in moments]
            for reading in readings:
                JsonLog(folder).append(reading)
            reopened = JsonLog(folder)
            self.assertEqual(reopened.dates(), ["2026-12-08", "2026-12-07"])
            self.assertEqual(reopened.recent(3600, 10, minimum=3)[0], readings[1:])
            self.assertEqual(list(reopened.newest()), readings[::-1])
            self.assertEqual(reopened.between(start, end), (readings[1:3][::-1], 0))
        same_start, same_end = export_range("2026-12-08", "19:30", "2026-12-08", "19:30")
        self.assertEqual(same_end - same_start, timedelta(minutes=1))
        with self.assertRaises(ValueError):
            export_range("2026-12-08", "19:30", "2026-12-07", "19:30")

    def test_serial_reader_assembles_fragments_and_saves_before_event(self):
        stop = Event()
        events = Queue()
        chunks = [b"#HEADER,millis\r\n" + FRAME[:48], FRAME[48:] + b"\r\nDATA,invalid\n",
                  b"X" * 4096, b"X\n#ERROR,OLED tidak terdeteksi\r\n" + FRAME + b"\r\n"]

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            @property
            def in_waiting(self):
                return len(chunks[0]) if chunks else 0

            def read(self, size):
                if not chunks:
                    stop.set()
                    return b""
                data = chunks[0][:size]
                chunks[0] = chunks[0][size:]
                if not chunks[0]:
                    chunks.pop(0)
                return data

        def open_connection(port, baud, timeout):
            self.assertEqual((port, baud, timeout), ("COM12", BAUD_RATE, 0.2))
            return Connection()

        with TemporaryDirectory() as folder:
            record_serial("COM12", folder, stop, events, open_connection)
            messages = [events.get_nowait() for _ in range(events.qsize())]
            self.assertEqual([kind for kind, _ in messages], ["opened", "reading", "invalid", "device_error", "reading", "stopped"])
            self.assertEqual(JsonLog(folder).recent(3600, 5)[0], [messages[1][1], messages[4][1]])


if __name__ == "__main__":
    unittest.main()
