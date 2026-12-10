import json
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import serial


BAUD_RATE = 115200
ANEMOMETER = tuple(key for i in range(1, 5) for key in (f"a{i}_v", f"a{i}_ms"))
DHT22 = tuple(key for i in range(1, 5) for key in (f"t{i}", f"h{i}"))
PZEM = ("pz_v", "pz_i", "pz_p", "pz_e", "pz_f", "pz_pf")
DS18B20 = ("ds1", "ds2", "ds3", "ds4")
LEGACY_SENSOR_KEYS = ANEMOMETER + DHT22 + PZEM
SENSOR_KEYS = LEGACY_SENSOR_KEYS + DS18B20
SEGMENT_SIZE = 120


@dataclass
class Reading:
    timestamp: str
    port: str
    millis: int
    sensors: dict[str, float | None]

    @property
    def received(self):
        return datetime.fromisoformat(self.timestamp)


def parse_frame(line, port, received):
    fields = line.strip().split(b",")
    if fields[0] != b"DATA":
        return None
    if len(fields) not in (len(LEGACY_SENSOR_KEYS) + 2, len(SENSOR_KEYS) + 2) or not fields[1].isdigit():
        raise ValueError("Struktur frame DATA keliru")
    millis = int(fields[1])
    if millis > 0xFFFFFFFF:
        raise ValueError("Uptime ESP melebihi 32 bit")
    sensors = dict.fromkeys(SENSOR_KEYS)
    for key, field in zip(SENSOR_KEYS, fields[2:]):
        if field.lower() == b"nan":
            sensors[key] = None
        else:
            value = float(field)
            if not math.isfinite(value):
                raise ValueError("Nilai sensor di luar format DATA")
            sensors[key] = value
    return Reading(received.isoformat(timespec="milliseconds"), port, millis, sensors)


class JsonLog:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.path = None
        self.lines = []

    def append(self, reading):
        received = reading.received
        day = self.directory / received.date().isoformat()
        path = self.path
        lines = self.lines
        if path is None or path.parent != day or len(lines) >= SEGMENT_SIZE:
            day.mkdir(parents=True, exist_ok=True)
            stamp = received.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            path = day / f"{stamp}_{uuid4().hex[:12]}.json"
            lines = []
        line = json.dumps(asdict(reading), allow_nan=False, separators=(",", ":"))
        pending = path.with_suffix(".tmp")
        with pending.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write("[\n  " + ",\n  ".join([*lines, line]) + "\n]\n")
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(3):
            try:
                os.replace(pending, path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.05)
        self.path = path
        self.lines = lines
        self.lines.append(line)

    def dates(self):
        if not self.directory.exists():
            return []
        days = []
        for day in self.directory.iterdir():
            if day.is_dir():
                try:
                    recorded_date = date.fromisoformat(day.name)
                except ValueError:
                    continue
                if recorded_date.isoformat() == day.name:
                    days.append(day.name)
        return sorted(days, reverse=True)

    def newest(self, days=None):
        for day in self.dates() if days is None else days:
            for path in sorted((self.directory / day).glob("*.json"), reverse=True):
                try:
                    with path.open(encoding="utf-8") as stream:
                        batch = [Reading(**item) for item in json.load(stream)]
                    for reading in batch:
                        reading.received.timestamp()
                        reading.sensors.items()
                except (OSError, ValueError, TypeError, AttributeError):
                    yield None
                else:
                    yield from reversed(batch)

    def recent(self, seconds, limit, minimum=0):
        readings = []
        unreadable = 0
        cutoff = None
        for reading in self.newest():
            if reading is None:
                unreadable += 1
                continue
            moment = reading.received.timestamp()
            if cutoff is None:
                cutoff = moment - seconds
            if len(readings) >= limit or (len(readings) >= minimum and moment < cutoff):
                break
            readings.append(reading)
        return readings[::-1], unreadable

    def between(self, start, end):
        # A recorded date can differ from the current Windows date for the same instant.
        first = (start.astimezone(timezone.utc).date() - timedelta(days=1)).isoformat()
        last = (end.astimezone(timezone.utc).date() + timedelta(days=1)).isoformat()
        days = [day for day in self.dates() if first <= day <= last]
        readings = []
        unreadable = 0
        for reading in self.newest(days):
            if reading is None:
                unreadable += 1
            elif start <= reading.received.astimezone() < end:
                readings.append(reading)
        readings.sort(key=lambda reading: reading.received.timestamp(), reverse=True)
        return readings, unreadable


def record_serial(port_name, directory, stop, events, open_serial=serial.Serial):
    log = JsonLog(directory)
    try:
        with open_serial(port_name, BAUD_RATE, timeout=0.2) as connection:
            events.put(("opened", port_name))
            buffer = b""
            discard = False
            while not stop.is_set():
                chunk = connection.read(min(max(connection.in_waiting, 1), 4096))
                if not chunk:
                    continue
                *lines, tail = (buffer + chunk).split(b"\n")
                buffer = tail if len(tail) <= 4096 else b""
                for line in lines:
                    if discard or len(line) > 4096:
                        discard = False
                        continue
                    if line.startswith(b"#ERROR,"):
                        events.put(("device_error", line[7:].decode("utf-8", errors="replace").strip()))
                        continue
                    try:
                        reading = parse_frame(line, port_name, datetime.now().astimezone())
                    except ValueError:
                        events.put(("invalid", None))
                        continue
                    if reading is not None:
                        try:
                            log.append(reading)
                        except OSError as error:
                            events.put(("error", f"Gagal menyimpan frame. {error}"))
                            return
                        events.put(("reading", reading))
                if len(tail) > 4096:
                    discard = True
    except (serial.SerialException, OSError, ValueError) as error:
        events.put(("error", f"Serial {port_name} bermasalah. {error}"))
    finally:
        events.put(("stopped", None))
