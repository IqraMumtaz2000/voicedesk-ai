"""Agent tools: one implementation shared by the rule engine and the LLM.

Each tool has a JSON schema (for LLM function calling) and an executor that
calls the Calendar API. Every execution is recorded in a trace so the UI and
call log can show exactly which tools ran, with which arguments and results.
"""

import time
from dataclasses import dataclass, field
from datetime import date, datetime

from app.agent.calendar_client import CalendarClient, CalendarError
from app.config import settings

SERVICE_IDS = ["checkup", "cleaning", "filling", "whitening", "emergency"]
CLINIC_INFO = {
    "hours": "We're open Monday to Friday from 9 AM to 5 PM, with a lunch break from 12 to 1, "
             "and on Saturdays from 9 AM to 1 PM. We're closed on Sundays.",
    "address": "We're at 24 Garden Road, Suite 3, right next to the City Pharmacy.",
    "price": "A check-up is 40 dollars, a cleaning is 75, fillings start at 120, and whitening is 250.",
    "insurance": "We accept most major dental insurance plans. Please bring your insurance card to your visit.",
    "parking": "Free parking is available behind the building.",
}

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "check_availability",
        "description": "List free appointment slots for a service on a date (optionally morning/afternoon).",
        "parameters": {"type": "object", "properties": {
            "date": {"type": "string", "description": "YYYY-MM-DD"},
            "service": {"type": "string", "enum": SERVICE_IDS},
            "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening"]},
        }, "required": ["date", "service"]}}},
    {"type": "function", "function": {
        "name": "find_next_available",
        "description": "Find the next days with free slots for a service.",
        "parameters": {"type": "object", "properties": {
            "service": {"type": "string", "enum": SERVICE_IDS},
            "after": {"type": "string", "description": "YYYY-MM-DD"},
            "part_of_day": {"type": "string", "enum": ["morning", "afternoon", "evening"]},
        }, "required": ["service"]}}},
    {"type": "function", "function": {
        "name": "book_appointment",
        "description": "Book a slot. Only call after the caller confirmed service, time, name and phone.",
        "parameters": {"type": "object", "properties": {
            "service": {"type": "string", "enum": SERVICE_IDS},
            "start": {"type": "string", "description": "YYYY-MM-DDTHH:MM local time"},
            "patient_name": {"type": "string"},
            "phone": {"type": "string", "description": "digits only"},
        }, "required": ["service", "start", "patient_name", "phone"]}}},
    {"type": "function", "function": {
        "name": "find_appointments",
        "description": "Find upcoming appointments by the caller's phone number.",
        "parameters": {"type": "object", "properties": {"phone": {"type": "string"}}, "required": ["phone"]}}},
    {"type": "function", "function": {
        "name": "cancel_appointment",
        "description": "Cancel an appointment by id after the caller confirmed.",
        "parameters": {"type": "object", "properties": {"appointment_id": {"type": "string"}},
                       "required": ["appointment_id"]}}},
    {"type": "function", "function": {
        "name": "clinic_info",
        "description": "Answer questions about opening hours, address, prices, insurance or parking.",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string", "enum": list(CLINIC_INFO)}}, "required": ["topic"]}}},
    {"type": "function", "function": {
        "name": "transfer_to_human",
        "description": "Transfer the call to front-desk staff when the caller asks or the agent cannot help.",
        "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}}},
]


@dataclass
class ToolExecutor:
    client: CalendarClient = field(default_factory=CalendarClient)
    trace: list[dict] = field(default_factory=list)

    def run(self, name: str, args: dict) -> dict:
        """Execute a tool by name. Calendar errors are re-raised for the policy to handle."""
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return self._record(name, args, {"error": f"Unknown tool {name}"}, time.perf_counter(), 0)
        started = time.perf_counter()
        http_before = len(self.client.calls)
        try:
            result = handler(**args)
        except CalendarError as error:
            self._record(name, args, {"error": type(error).__name__, "detail": str(error)}, started, http_before)
            raise
        return self._record(name, args, result, started, http_before)

    def _record(self, name: str, args: dict, result: dict, started: float, http_before: int) -> dict:
        self.trace.append({
            "tool": name,
            "args": args,
            "result": result,
            "ms": int((time.perf_counter() - started) * 1000),
            "http": self.client.calls[http_before:],
        })
        return result

    # --------------------------------------------------------------- tools

    def _tool_check_availability(self, date: str, service: str, part_of_day: str | None = None) -> dict:
        slots = self.client.availability(_to_date(date), service, part_of_day)
        return {"date": date, "service": service, "part_of_day": part_of_day, "slots": slots}

    def _tool_find_next_available(self, service: str, after: str | None = None,
                                  part_of_day: str | None = None) -> dict:
        days = self.client.next_available(service, _to_date(after) if after else None, part_of_day)
        return {"service": service, "days": days}

    def _tool_book_appointment(self, service: str, start: str, patient_name: str, phone: str) -> dict:
        return self.client.book(service, datetime.fromisoformat(start), patient_name, phone)

    def _tool_find_appointments(self, phone: str) -> dict:
        return {"appointments": self.client.find(phone)}

    def _tool_cancel_appointment(self, appointment_id: str) -> dict:
        return self.client.cancel(appointment_id)

    def _tool_clinic_info(self, topic: str) -> dict:
        return {"topic": topic, "answer": CLINIC_INFO.get(topic, CLINIC_INFO["hours"])}

    def _tool_transfer_to_human(self, reason: str) -> dict:
        return {"transferred": True, "reason": reason, "queue": f"{settings.clinic_name} front desk"}


def _to_date(value: str) -> date:
    return date.fromisoformat(value[:10])


# ------------------------------------------------------------ speech helpers


def say_date(day: date, today: date) -> str:
    if day == today:
        return "today"
    suffix = "th" if 11 <= day.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day.day % 10, "th")
    label = f"{day:%A}, {day:%B} {day.day}{suffix}"
    return f"tomorrow, {label}" if (day - today).days == 1 else label


def say_time(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    minutes = f":{moment.minute:02d}" if moment.minute else ""
    return f"{hour}{minutes} {'AM' if moment.hour < 12 else 'PM'}"


def say_list(items: list[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} or {items[-1]}"


PHONE_GROUPS = {11: (4, 3, 4), 10: (3, 3, 4), 7: (3, 4)}


def say_phone(phone: str) -> str:
    """Digits spoken one by one, in natural groups: '0 3 0 0, 5 5 5, 1 2 3 4'."""
    sizes = PHONE_GROUPS.get(len(phone)) or tuple([3] * (len(phone) // 3) + ([len(phone) % 3] if len(phone) % 3 else []))
    groups, start = [], 0
    for size in sizes:
        groups.append(" ".join(phone[start:start + size]))
        start += size
    return ", ".join(groups)
