"""Rule-based dialogue policy: slot filling + tool calls + recovery.

The policy is deterministic: given the call state and the caller's words it
updates slots, calls tools through the shared ToolExecutor and returns what
the receptionist says next. Corrections ("actually, make it Wednesday") are
applied at any point, and calendar failures turn into a callback offer.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from app.agent.calendar_client import CalendarUnavailableError, SlotTakenError
from app.agent.nlu import Parsed, parse
from app.agent.tools import (
    CLINIC_INFO, ToolExecutor, say_date, say_list, say_phone, say_time,
)
from app.config import settings

SERVICE_NAMES = {"checkup": "check-up", "cleaning": "cleaning", "filling": "filling",
                 "whitening": "whitening appointment", "emergency": "emergency visit"}
MAX_MISSES = 3
OFFER_COUNT = 3


@dataclass
class CallState:
    goal: str | None = None            # book | cancel | callback
    awaiting: str | None = None        # what the agent just asked for
    service: str | None = None
    day: date | None = None
    part_of_day: str | None = None
    wanted_time: object = None         # datetime.time
    asap: bool = False
    offered: list[datetime] = field(default_factory=list)
    chosen: datetime | None = None
    name: str | None = None
    phone: str | None = None
    found: list[dict] = field(default_factory=list)
    cancel_target: dict | None = None
    confirmation: str | None = None
    misses: int = 0
    last_reply: str = ""
    ended: bool = False
    transferred: bool = False
    outcomes: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {
            "goal": self.goal, "awaiting": self.awaiting, "service": self.service,
            "date": self.day.isoformat() if self.day else None, "part_of_day": self.part_of_day,
            "chosen": self.chosen.isoformat(timespec="minutes") if self.chosen else None,
            "name": self.name, "phone": self.phone, "confirmation": self.confirmation,
            "outcomes": self.outcomes,
        }


def clinic_now() -> datetime:
    return datetime.now(settings.timezone).replace(tzinfo=None, second=0, microsecond=0)


def greeting() -> str:
    return (f"Thank you for calling {settings.clinic_name}. This is {settings.agent_name}, "
            "the virtual receptionist. How can I help you today?")


def goodbye_line() -> str:
    return f"Thank you for calling {settings.clinic_name}. Have a wonderful day. Goodbye!"


SERVICE_QUESTION = ("Sure. What would you like to come in for? We offer check-ups, "
                    "cleanings, fillings, whitening and emergency visits.")
NAME_QUESTION = "Great. May I have your full name, please?"
TRANSFER_LINE = "Of course. Please hold while I connect you to a member of our front desk team."


def common_phrases() -> list[str]:
    """Lines spoken in most calls; pre-synthesised at startup."""
    return [greeting(), NAME_QUESTION, SERVICE_QUESTION, goodbye_line(), TRANSFER_LINE,
            "Sure, what else can I help you with?"]


class RulePolicy:
    name = "rules"

    def __init__(self, tools: ToolExecutor) -> None:
        self.tools = tools

    def respond(self, state: CallState, text: str) -> str:
        reply = self._respond(state, text)
        state.last_reply = reply
        return reply

    # ------------------------------------------------------------- routing

    def _respond(self, state: CallState, text: str) -> str:
        today = clinic_now().date()
        if not text.strip():
            return self._miss(state, "Sorry, I didn't catch that.")
        p = parse(text, today, expecting=state.awaiting)

        if "repeat" in p.intents and state.last_reply:
            return f"Of course. {state.last_reply}"
        if "human" in p.intents:
            return self._transfer(state, "caller asked for a person")
        if "goodbye" in p.intents and state.awaiting in (None, "anything_else"):
            return self._goodbye(state)
        if state.awaiting == "anything_else" and p.intents in ({"deny"}, {"deny", "goodbye"}):
            return self._goodbye(state)
        if state.awaiting == "anything_else" and p.intents == {"affirm"}:
            return self._ask(state, None, "Sure, what else can I help you with?")

        info = self._answer_info(p)
        if "cancel" in p.intents or "reschedule" in p.intents:
            self._start(state, "cancel")
        elif state.goal is None and "book" in p.intents:
            self._start(state, "book")
        self._apply_slots(state, p)

        if state.goal is None:
            if info:
                state.awaiting = "anything_else"
                return f"{info} Is there anything else I can help you with?"
            return self._miss(state, "I can book or cancel appointments, or answer questions about the clinic.")
        handler = {"book": self._advance_booking, "cancel": self._advance_cancel,
                   "callback": self._advance_callback}[state.goal]
        reply = handler(state, p)
        return f"{info} {reply}" if info else reply

    def _start(self, state: CallState, goal: str) -> None:
        state.goal, state.awaiting, state.misses = goal, None, 0

    def _apply_slots(self, state: CallState, p: Parsed) -> None:
        """Apply new or corrected details; changing the request invalidates earlier offers."""
        changed = False
        for attr in ("service", "day", "part_of_day"):
            value = getattr(p, attr)
            if value and value != getattr(state, attr):
                setattr(state, attr, value)
                changed = True
        if p.asap:
            state.asap, changed = True, True
        if p.at_time and state.awaiting != "slot":
            state.wanted_time, changed = p.at_time, True
        if changed and state.goal == "book":
            state.offered, state.chosen = [], None
            if state.awaiting == "confirm":
                state.awaiting = None
        if p.name and state.awaiting in ("name", "confirm", None):
            state.name = p.name
        if p.phone:
            state.phone = p.phone

    def _answer_info(self, p: Parsed) -> str:
        if not p.topic:
            return ""
        return self.tools.run("clinic_info", {"topic": p.topic})["answer"] if p.topic in CLINIC_INFO else ""

    # ------------------------------------------------------------- booking

    def _advance_booking(self, state: CallState, p: Parsed) -> str:
        if state.awaiting == "confirm":
            if "deny" in p.intents:
                state.awaiting = None
                return "No problem. What would you like to change: the day, the time, or your details?"
            if "affirm" in p.intents:
                return self._book(state)
        if state.awaiting == "slot" and state.offered and not state.chosen:
            state.chosen = self._pick_offered(state, p)
        if not state.service:
            return self._ask(state, "service", SERVICE_QUESTION)
        if not state.day and not state.asap:
            return self._ask(state, "day", f"Of course. What day would you like to come in for your "
                                           f"{SERVICE_NAMES[state.service]}?")
        if not state.chosen:
            if state.offered:
                return self._miss(state, f"Which time works best for you: {self._offer_text(state.offered)}?")
            reply = self._search_and_offer(state)
            if reply:
                return reply
        if not state.name:
            return self._ask(state, "name", NAME_QUESTION)
        if not state.phone:
            first = state.name.split()[0]
            return self._ask(state, "phone", f"Thanks, {first}. What's the best phone number to reach you?")
        today = clinic_now().date()
        return self._ask(state, "confirm", (
            f"Let me confirm: a {SERVICE_NAMES[state.service]} on {say_date(state.chosen.date(), today)} at "
            f"{say_time(state.chosen)}, for {state.name}, phone number {say_phone(state.phone)}. "
            "Shall I book that for you?"))

    def _pick_offered(self, state: CallState, p: Parsed) -> datetime | None:
        if p.at_time:
            for slot in state.offered:
                if (slot.hour, slot.minute) == (p.at_time.hour, p.at_time.minute):
                    return slot
            state.wanted_time, state.offered = p.at_time, []  # not offered: search for it
            return None
        if p.ordinal is not None:
            return state.offered[p.ordinal]
        if "affirm" in p.intents and len(state.offered) == 1:
            return state.offered[0]
        return None

    def _search_and_offer(self, state: CallState) -> str | None:
        """Look up slots; return an offer to speak, or None if the wanted time was free and chosen."""
        today = clinic_now().date()
        prefix = ""
        requested = state.day
        try:
            slots, day = [], state.day
            if day and not state.asap:
                slots = self.tools.run("check_availability", {
                    "date": day.isoformat(), "service": state.service, "part_of_day": state.part_of_day})["slots"]
            if not slots:
                after = (day + timedelta(days=1)) if day and not state.asap else None
                args = {"service": state.service, "part_of_day": state.part_of_day}
                if after:
                    args["after"] = after.isoformat()
                days = self.tools.run("find_next_available", args)["days"]
                if not days:
                    state.goal = None
                    return self._ask(state, "anything_else", "I'm sorry, I couldn't find any openings in the "
                                                             "next few weeks. Is there anything else I can do?")
                if day and not state.asap:
                    when = f" in the {state.part_of_day}" if state.part_of_day else ""
                    prefix = f"I'm sorry, there's nothing available on {say_date(day, today)}{when}. "
                day, slots = date.fromisoformat(days[0]["date"]), days[0]["slots"]
        except CalendarUnavailableError:
            return self._calendar_down(state)

        starts = [datetime.fromisoformat(s["start"]) for s in slots]
        state.day, state.asap = day, False
        if state.wanted_time:
            exact = [s for s in starts if (s.hour, s.minute) == (state.wanted_time.hour, state.wanted_time.minute)]
            if exact:
                state.chosen, state.wanted_time = exact[0], None
                return None
            wanted = datetime.combine(day, state.wanted_time)
            starts = sorted(starts, key=lambda s: abs(s - wanted))[:OFFER_COUNT]
            prefix += f"{say_time(wanted)} is already taken. "
            state.wanted_time = None
        state.offered = sorted(self._spread(starts))
        offer = self._offer_text(state.offered)
        if prefix.startswith("I'm sorry, there's nothing") or (not prefix and state.day != requested):
            sentence = f"The next available times are on {say_date(day, today)}: {offer}."
        else:
            sentence = f"On {say_date(day, today)} I have {offer}."
        return self._ask(state, "slot", f"{prefix}{sentence} Which works best for you?")

    @staticmethod
    def _spread(starts: list[datetime]) -> list[datetime]:
        if len(starts) <= OFFER_COUNT:
            return starts
        return [starts[0], starts[len(starts) // 2], starts[-1]]

    @staticmethod
    def _offer_text(offered: list[datetime]) -> str:
        return say_list([say_time(s) for s in offered])

    def _book(self, state: CallState) -> str:
        today = clinic_now().date()
        try:
            record = self.tools.run("book_appointment", {
                "service": state.service, "start": state.chosen.isoformat(timespec="minutes"),
                "patient_name": state.name, "phone": state.phone})
        except SlotTakenError:
            state.chosen, state.offered = None, []
            offer = self._search_and_offer(state) or ""
            return f"Oh, I'm sorry, that time was just taken by another patient. {offer}"
        except CalendarUnavailableError:
            return self._calendar_down(state)
        state.confirmation = record["confirmation"]
        state.outcomes.append("booked")
        spoken_code = " ".join(record["confirmation"].replace("-", ""))
        reply = (f"You're all set! Your {SERVICE_NAMES[state.service]} is booked for "
                 f"{say_date(state.chosen.date(), today)} at {say_time(state.chosen)}. Your confirmation number "
                 f"is {spoken_code}. Is there anything else I can help you with?")
        state.goal = None
        state.awaiting = "anything_else"
        return reply

    # ------------------------------------------------------------- cancelling

    def _advance_cancel(self, state: CallState, p: Parsed) -> str:
        today = clinic_now().date()
        if not state.phone:
            return self._ask(state, "phone", "Sure, I can help with that. What phone number is the appointment under?")
        if state.awaiting == "cancel_confirm" and state.cancel_target:
            if "affirm" in p.intents:
                return self._cancel(state)
            if "deny" in p.intents:
                state.goal, state.cancel_target = None, None
                return self._ask(state, "anything_else", "Okay, I've kept your appointment as it is. "
                                                         "Is there anything else I can help you with?")
        if not state.found:
            try:
                state.found = self.tools.run("find_appointments", {"phone": state.phone})["appointments"]
            except CalendarUnavailableError:
                return self._calendar_down(state)
            if not state.found:
                state.goal = None
                return self._ask(state, "anything_else", f"I couldn't find any upcoming appointments under "
                                                         f"{say_phone(state.phone)}. Is there anything else I can help with?")
        if len(state.found) == 1:
            state.cancel_target = state.found[0]
        elif state.awaiting == "cancel_pick":
            state.cancel_target = self._match_appointment(state.found, p)
        if not state.cancel_target:
            options = [self._describe(a, today) for a in state.found[:3]]
            return self._ask(state, "cancel_pick", f"I found {len(state.found)} appointments: "
                                                   f"{say_list(options)}. Which one would you like to cancel?")
        return self._ask(state, "cancel_confirm", f"I found your {self._describe(state.cancel_target, today)}. "
                                                  "Would you like me to cancel it?")

    @staticmethod
    def _describe(appt: dict, today: date) -> str:
        start = datetime.fromisoformat(appt["start"])
        return f"{SERVICE_NAMES[appt['service']]} on {say_date(start.date(), today)} at {say_time(start)}"

    @staticmethod
    def _match_appointment(found: list[dict], p: Parsed) -> dict | None:
        for appt in found:
            start = datetime.fromisoformat(appt["start"])
            if (p.day and start.date() == p.day) or (p.service and appt["service"] == p.service):
                return appt
        if p.ordinal is not None and p.ordinal < len(found):
            return found[p.ordinal]
        return None

    def _cancel(self, state: CallState) -> str:
        today = clinic_now().date()
        target = state.cancel_target
        try:
            self.tools.run("cancel_appointment", {"appointment_id": target["id"]})
        except CalendarUnavailableError:
            return self._calendar_down(state)
        state.outcomes.append("cancelled")
        state.goal, state.cancel_target, state.found = None, None, []
        return self._ask(state, "anything_else", f"Done. Your {self._describe(target, today)} has been cancelled. "
                                                 "Is there anything else I can help you with?")

    # ------------------------------------------------------------- recovery

    def _calendar_down(self, state: CallState) -> str:
        state.goal = "callback"
        return self._ask(state, "callback_confirm", (
            "I'm sorry, I'm having trouble reaching our scheduling system right now. "
            "Would you like our front desk to call you back to finish this?"))

    def _advance_callback(self, state: CallState, p: Parsed) -> str:
        if state.awaiting == "callback_confirm":
            if "deny" in p.intents:
                state.goal = None
                return self._ask(state, "anything_else", "Okay. Please try again in a few minutes. "
                                                         "Is there anything else I can help with?")
            if "affirm" not in p.intents:
                return self._miss(state, "Would you like a call back from our front desk? Yes or no?")
        if not state.phone:
            return self._ask(state, "phone", "Sure. What's the best number to call you back on?")
        state.outcomes.append("callback")
        state.goal = None
        return self._ask(state, "anything_else", f"Thank you. Our front desk will call you back at "
                                                 f"{say_phone(state.phone)} within the hour. Anything else?")

    def _transfer(self, state: CallState, reason: str) -> str:
        self.tools.run("transfer_to_human", {"reason": reason})
        state.transferred, state.ended = True, True
        state.outcomes.append("transferred")
        return TRANSFER_LINE

    def _goodbye(self, state: CallState) -> str:
        state.ended = True
        if not state.outcomes:
            state.outcomes.append("no-action")
        return goodbye_line()

    def _ask(self, state: CallState, awaiting: str, text: str) -> str:
        state.awaiting, state.misses = awaiting, 0
        return text

    def _miss(self, state: CallState, text: str) -> str:
        state.misses += 1
        if state.misses >= MAX_MISSES:
            return self._transfer(state, "agent could not understand the caller")
        follow_up = {
            "service": "What type of appointment do you need?",
            "day": "Which day would suit you?",
            "name": "Could you tell me your full name?",
            "phone": "Could you say your phone number again, digit by digit?",
            "confirm": "Should I go ahead and book it? Yes or no?",
        }.get(state.awaiting or "", "How can I help you today?")
        return text if text.endswith("?") else f"{text} {follow_up}"
