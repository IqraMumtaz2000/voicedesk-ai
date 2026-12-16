"""HTTP client for the Clinic Calendar API.

Network calls fail in production, so every call has a timeout, retries with
exponential backoff for transient errors (timeouts, 5xx), and maps failures
to typed exceptions the dialogue can react to.
"""

import logging
import time
from datetime import date, datetime

import httpx

from app.config import settings

logger = logging.getLogger(__name__)
BACKOFF_BASE_S = 0.4


class CalendarError(Exception):
    """Base class for calendar failures."""


class CalendarUnavailableError(CalendarError):
    """The calendar could not be reached after retries (timeout, 5xx, network)."""


class SlotTakenError(CalendarError):
    """The slot was booked by someone else between offering and booking (409)."""


class CalendarRequestError(CalendarError):
    """The request was invalid (4xx other than 409)."""


class CalendarClient:
    def __init__(self, http: httpx.Client | None = None, retries: int | None = None) -> None:
        self._http = http or httpx.Client(
            base_url=settings.calendar_api_url,
            timeout=settings.calendar_timeout_s,
        )
        self._headers = {"X-API-Key": settings.calendar_api_key}
        self._retries = settings.calendar_retries if retries is None else retries
        self.calls: list[dict] = []  # per-request trace, read by the call log

    def _request(self, method: str, path: str, **kwargs) -> dict | list:
        attempts = self._retries + 1
        for attempt in range(1, attempts + 1):
            started = time.perf_counter()
            try:
                response = self._http.request(method, path, headers=self._headers, **kwargs)
            except httpx.HTTPError as error:
                self._trace(method, path, None, f"network error: {type(error).__name__}", started, attempt)
            else:
                status = response.status_code
                detail = "ok" if status < 400 else _detail(response)
                self._trace(method, path, status, detail, started, attempt)
                if status < 400:
                    return response.json()
                if status == 409:
                    raise SlotTakenError(detail)
                if status < 500:
                    raise CalendarRequestError(detail)
            if attempt < attempts:
                time.sleep(BACKOFF_BASE_S * 2 ** (attempt - 1))
        logger.warning("Calendar API unavailable after %s attempts: %s %s", attempts, method, path)
        raise CalendarUnavailableError("The calendar service is not responding.")

    def _trace(self, method: str, path: str, status: int | None, outcome: str, started: float, attempt: int) -> None:
        self.calls.append({
            "request": f"{method} {path}",
            "status": status,
            "outcome": outcome,
            "attempt": attempt,
            "ms": int((time.perf_counter() - started) * 1000),
        })

    # ------------------------------------------------------------- endpoints

    def availability(self, day: date, service: str, part_of_day: str | None = None) -> list[dict]:
        params = {"date": day.isoformat(), "service": service}
        if part_of_day:
            params["part_of_day"] = part_of_day
        return self._request("GET", "/v1/availability", params=params)["slots"]

    def next_available(self, service: str, after: date | None = None, part_of_day: str | None = None) -> list[dict]:
        params = {"service": service, "days": 3}
        if after:
            params["after"] = after.isoformat()
        if part_of_day:
            params["part_of_day"] = part_of_day
        return self._request("GET", "/v1/availability/next", params=params)["days"]

    def book(self, service: str, start: datetime, patient_name: str, phone: str) -> dict:
        payload = {"service": service, "start": start.isoformat(timespec="minutes"),
                   "patient_name": patient_name, "phone": phone}
        return self._request("POST", "/v1/appointments", json=payload)

    def find(self, phone: str) -> list[dict]:
        return self._request("GET", "/v1/appointments", params={"phone": phone})

    def cancel(self, appointment_id: str) -> dict:
        return self._request("DELETE", f"/v1/appointments/{appointment_id}")

    def list_range(self, date_from: date, date_to: date) -> list[dict]:
        return self._request("GET", "/v1/appointments",
                             params={"date_from": date_from.isoformat(), "date_to": date_to.isoformat()})

    def set_chaos(self, failure_rate: float, latency_ms: int) -> dict:
        return self._request("PUT", "/v1/admin/chaos", json={"failure_rate": failure_rate, "latency_ms": latency_ms})


def _detail(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail", "error")
    except ValueError:
        return f"HTTP {response.status_code}"
    return detail if isinstance(detail, str) else str(detail)
