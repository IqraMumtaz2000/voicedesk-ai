"""Clinic Calendar API: a standalone REST service the voice agent talks to over HTTP.

It behaves like an external scheduling provider: API-key auth, JSON errors,
409 on double booking, an iCalendar feed, and a chaos switch to simulate
outages and slow responses so the agent's error handling can be tested.
"""

import random
import time as time_module
from datetime import date, datetime, timedelta

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.calendar_api.store import PART_OF_DAY, SERVICES, CalendarStore, SlotUnavailableError
from app.config import settings

store = CalendarStore(settings.storage_dir / "calendar.db")
calendar_app = FastAPI(title="Clinic Calendar API", version="1.0.0")

_chaos = {"failure_rate": 0.0, "latency_ms": 0}
MAX_DAYS_AHEAD = 90


def clinic_now() -> datetime:
    return datetime.now(settings.timezone).replace(tzinfo=None, second=0, microsecond=0)


def require_api_key(x_api_key: str = Header(default="")) -> None:
    if x_api_key != settings.calendar_api_key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key.")


def apply_chaos() -> None:
    if _chaos["latency_ms"]:
        time_module.sleep(_chaos["latency_ms"] / 1000)
    if random.random() < _chaos["failure_rate"]:
        raise HTTPException(status_code=503, detail="Calendar service temporarily unavailable.")


def _validate_service(service: str) -> str:
    if service not in SERVICES:
        raise HTTPException(status_code=422, detail=f"Unknown service. Use one of: {', '.join(SERVICES)}")
    return service


def _validate_day(day: date) -> date:
    today = clinic_now().date()
    if day < today or day > today + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(status_code=422, detail=f"Date must be between today and {MAX_DAYS_AHEAD} days ahead.")
    return day


guarded = [Depends(require_api_key), Depends(apply_chaos)]


def seed() -> None:
    """Called by the main app's lifespan (mounted sub-apps do not run startup events)."""
    store.seed_if_empty(clinic_now().date())


@calendar_app.get("/v1/services", dependencies=guarded)
def list_services():
    return [{"id": key, **value} for key, value in SERVICES.items()]


@calendar_app.get("/v1/availability", dependencies=guarded)
def availability(day: date = Query(alias="date"), service: str = "checkup",
                 part_of_day: str | None = Query(default=None, pattern="^(morning|afternoon|evening)$")):
    _validate_service(service)
    _validate_day(day)
    slots = store.free_slots(day, service, part_of_day, clinic_now())
    return {"date": day.isoformat(), "service": service, "part_of_day": part_of_day,
            "slots": [s.as_dict() for s in slots]}


@calendar_app.get("/v1/availability/next", dependencies=guarded)
def next_available(service: str = "checkup", after: date | None = None,
                   part_of_day: str | None = Query(default=None, pattern="^(morning|afternoon|evening)$"),
                   days: int = Query(default=3, ge=1, le=7)):
    """Return the next `days` dates that have at least one free slot."""
    _validate_service(service)
    now = clinic_now()
    cursor = max(after or now.date(), now.date())
    found = []
    for _ in range(MAX_DAYS_AHEAD):
        slots = store.free_slots(cursor, service, part_of_day, now)
        if slots:
            found.append({"date": cursor.isoformat(), "slots": [s.as_dict() for s in slots]})
            if len(found) >= days:
                break
        cursor += timedelta(days=1)
    return {"service": service, "part_of_day": part_of_day, "days": found}


class BookingRequest(BaseModel):
    service: str
    start: datetime
    patient_name: str = Field(min_length=2, max_length=80)
    phone: str = Field(pattern=r"^\+?\d{7,15}$")


@calendar_app.post("/v1/appointments", status_code=201, dependencies=guarded)
def create_appointment(request: BookingRequest):
    _validate_service(request.service)
    start = request.start.replace(tzinfo=None, second=0, microsecond=0)
    _validate_day(start.date())
    try:
        return store.book(request.service, start, request.patient_name.strip(), request.phone, clinic_now())
    except SlotUnavailableError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@calendar_app.get("/v1/appointments", dependencies=[Depends(require_api_key)])
def list_appointments(phone: str | None = None, date_from: date | None = None, date_to: date | None = None):
    return store.appointments(
        phone=phone,
        date_from=date_from.isoformat() if date_from else None,
        date_to=(date_to + timedelta(days=1)).isoformat() if date_to else None,
    )


@calendar_app.delete("/v1/appointments/{appointment_id}", dependencies=guarded)
def cancel_appointment(appointment_id: str):
    cancelled = store.cancel(appointment_id)
    if cancelled is None:
        raise HTTPException(status_code=404, detail="Appointment not found or already cancelled.")
    return cancelled


class ChaosSettings(BaseModel):
    failure_rate: float = Field(ge=0, le=1)
    latency_ms: int = Field(ge=0, le=10000)


@calendar_app.get("/v1/admin/chaos", dependencies=[Depends(require_api_key)])
def get_chaos():
    return _chaos


@calendar_app.put("/v1/admin/chaos", dependencies=[Depends(require_api_key)])
def set_chaos(new_settings: ChaosSettings):
    _chaos.update(new_settings.model_dump())
    return _chaos


def _ics_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")


@calendar_app.get("/v1/feed.ics")
def ical_feed(key: str = ""):
    """iCalendar feed (subscribe from Outlook / Apple Calendar). Patient names are not exposed."""
    if key != settings.calendar_api_key:
        raise HTTPException(status_code=401, detail="Invalid key.")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:-//{_ics_escape(settings.clinic_name)}//Calendar//EN"]
    for appt in store.appointments(date_from=clinic_now().date().isoformat()):
        start, end = (datetime.fromisoformat(appt[k]).strftime("%Y%m%dT%H%M%S") for k in ("start", "end"))
        lines += ["BEGIN:VEVENT", f"UID:{appt['id']}", f"DTSTART:{start}", f"DTEND:{end}",
                  f"SUMMARY:{_ics_escape(SERVICES[appt['service']]['name'])} ({appt['confirmation']})",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return Response("\r\n".join(lines), media_type="text/calendar")


__all__ = ["calendar_app", "store", "clinic_now", "seed", "PART_OF_DAY"]
