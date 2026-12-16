"""Calendar storage and scheduling rules (SQLite, standard library only).

Times are naive local clinic time in ISO-8601 ("2026-12-22T14:30").
"""

import random
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path

SLOT_MINUTES = 30
SERVICES: dict[str, dict] = {
    "checkup": {"name": "Dental check-up", "minutes": 30, "price": 40},
    "cleaning": {"name": "Teeth cleaning", "minutes": 60, "price": 75},
    "filling": {"name": "Filling", "minutes": 60, "price": 120},
    "whitening": {"name": "Teeth whitening", "minutes": 90, "price": 250},
    "emergency": {"name": "Emergency visit", "minutes": 30, "price": 90},
}
# weekday() -> list of (open, close) ranges; Sunday closed.
OPENING_HOURS: dict[int, list[tuple[time, time]]] = {
    **{day: [(time(9), time(12)), (time(13), time(17))] for day in range(5)},
    5: [(time(9), time(13))],
}
PART_OF_DAY = {"morning": (time(0), time(12)), "afternoon": (time(12), time(17)), "evening": (time(16), time(23))}
SEED_PATIENTS = ["Ali Khan", "Maria Lopez", "John Carter", "Fatima Noor", "Wei Chen", "Emma Brown", "Omar Siddiqui"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS appointments (
    id TEXT PRIMARY KEY,
    confirmation TEXT UNIQUE NOT NULL,
    service TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    patient_name TEXT NOT NULL,
    phone TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'booked',
    source TEXT NOT NULL DEFAULT 'phone-agent',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_appointments_start ON appointments(start);
CREATE INDEX IF NOT EXISTS idx_appointments_phone ON appointments(phone);
"""


class SlotUnavailableError(ValueError):
    """The requested time is outside opening hours or already booked."""


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime

    def as_dict(self) -> dict:
        return {"start": self.start.isoformat(timespec="minutes"), "end": self.end.isoformat(timespec="minutes")}


class CalendarStore:
    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    # ----------------------------------------------------------- queries

    def _booked_ranges(self, day: date) -> list[tuple[datetime, datetime]]:
        rows = self._db.execute(
            "SELECT start, end FROM appointments WHERE status='booked' AND substr(start,1,10)=?",
            (day.isoformat(),),
        ).fetchall()
        return [(datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])) for r in rows]

    def free_slots(self, day: date, service: str, part_of_day: str | None, now: datetime) -> list[Slot]:
        duration = timedelta(minutes=SERVICES[service]["minutes"])
        booked = self._booked_ranges(day)
        window = PART_OF_DAY.get(part_of_day or "", (time(0), time(23, 59)))
        slots = []
        for opens, closes in OPENING_HOURS.get(day.weekday(), []):
            cursor = datetime.combine(day, opens)
            while cursor + duration <= datetime.combine(day, closes):
                end = cursor + duration
                overlaps = any(cursor < b_end and end > b_start for b_start, b_end in booked)
                in_window = window[0] <= cursor.time() < window[1]
                if not overlaps and in_window and cursor > now:
                    slots.append(Slot(cursor, end))
                cursor += timedelta(minutes=SLOT_MINUTES)
        return slots

    def appointments(self, phone: str | None = None, date_from: str | None = None,
                     date_to: str | None = None, include_cancelled: bool = False) -> list[dict]:
        query, params = "SELECT * FROM appointments WHERE 1=1", []
        if not include_cancelled:
            query += " AND status='booked'"
        if phone:
            query += " AND phone=?"
            params.append(phone)
        if date_from:
            query += " AND start>=?"
            params.append(date_from)
        if date_to:
            query += " AND start<?"
            params.append(date_to)
        return [dict(r) for r in self._db.execute(query + " ORDER BY start", params).fetchall()]

    # ----------------------------------------------------------- commands

    def book(self, service: str, start: datetime, patient_name: str, phone: str,
             now: datetime, source: str = "phone-agent") -> dict:
        end = start + timedelta(minutes=SERVICES[service]["minutes"])
        with self._lock:  # check + insert atomically: two callers cannot take one slot
            free = {s.start for s in self.free_slots(start.date(), service, None, now)}
            if start not in free:
                raise SlotUnavailableError("That time is no longer available.")
            record = {
                "id": str(uuid.uuid4()),
                "confirmation": self._new_confirmation(),
                "service": service,
                "start": start.isoformat(timespec="minutes"),
                "end": end.isoformat(timespec="minutes"),
                "patient_name": patient_name,
                "phone": phone,
                "status": "booked",
                "source": source,
                "created_at": now.isoformat(timespec="seconds"),
            }
            self._db.execute(
                "INSERT INTO appointments VALUES (:id,:confirmation,:service,:start,:end,:patient_name,"
                ":phone,:status,:source,:created_at)",
                record,
            )
            self._db.commit()
        return record

    def _new_confirmation(self) -> str:
        """Short, speakable, unique code (called with the lock held)."""
        while True:
            code = f"BS-{random.randint(10000, 99999)}"
            if not self._db.execute("SELECT 1 FROM appointments WHERE confirmation=?", (code,)).fetchone():
                return code

    def cancel(self, appointment_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM appointments WHERE id=? AND status='booked'",
                                   (appointment_id,)).fetchone()
            if row is None:
                return None
            self._db.execute("UPDATE appointments SET status='cancelled' WHERE id=?", (appointment_id,))
            self._db.commit()
        return {**dict(row), "status": "cancelled"}

    def seed_if_empty(self, today: date, days: int = 21, seed: int = 7) -> None:
        """Fill the next weeks with realistic existing bookings so availability looks real."""
        if self._db.execute("SELECT COUNT(*) FROM appointments").fetchone()[0]:
            return
        rng = random.Random(seed)
        start_of_day = datetime.combine(today, time(0))
        for offset in range(days):
            day = today + timedelta(days=offset)
            for slot in self.free_slots(day, "checkup", None, start_of_day):
                if rng.random() < 0.35:
                    service = rng.choice(["checkup", "cleaning", "filling"])
                    try:
                        self.book(service, slot.start, rng.choice(SEED_PATIENTS),
                                  f"0300{rng.randint(1000000, 9999999)}", start_of_day, source="front-desk")
                    except SlotUnavailableError:
                        continue
