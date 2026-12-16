"""Whole conversations against the real Calendar API (in-process)."""

from datetime import datetime

from app.agent.dialogue import CallState, RulePolicy, clinic_now
from app.calendar_api.app import store


def converse(policy, state, *utterances):
    return [policy.respond(state, text) for text in utterances]


def test_full_booking_conversation(tools):
    policy, state = RulePolicy(tools), CallState()
    replies = converse(policy, state,
                       "Hi, I'd like to book a cleaning next Tuesday afternoon.",
                       "The first one please.",
                       "My name is Sarah Johnson.",
                       "0300 123 4567",
                       "Yes, that's right.")
    assert "I have" in replies[0] or "next available" in replies[0]
    assert "full name" in replies[1]
    assert "phone number" in replies[2]
    assert "Let me confirm" in replies[3] and "Sarah Johnson" in replies[3]
    assert "You're all set" in replies[4]
    assert state.confirmation and state.confirmation.startswith("BS-")
    booked = store.appointments(phone="03001234567")
    assert booked and booked[0]["patient_name"] == "Sarah Johnson"
    assert [t["tool"] for t in tools.trace][-1] == "book_appointment"


def test_caller_can_correct_the_day(tools):
    policy, state = RulePolicy(tools), CallState()
    converse(policy, state, "Can I get a check-up on Friday morning?")
    first_day = state.day
    reply = policy.respond(state, "Actually, make it Thursday instead.")
    assert state.day != first_day
    assert state.day.strftime("%A") == "Thursday" or "next available" in reply


def test_slot_taken_between_offer_and_booking(tools):
    policy, state = RulePolicy(tools), CallState()
    converse(policy, state, "I need a filling the day after tomorrow", "the first one", "Ali Raza", "03215550000")
    taken = state.chosen
    store.book("filling", taken, "Someone Else", "03000000000", clinic_now())  # another caller wins the race
    reply = policy.respond(state, "yes")
    assert "just taken" in reply
    assert state.chosen is None and state.offered and taken not in state.offered


def test_calendar_outage_offers_callback(tools, chaos):
    chaos(1.0)
    policy, state = RulePolicy(tools), CallState()
    reply = policy.respond(state, "I'd like a check-up tomorrow")
    assert "trouble reaching our scheduling system" in reply
    retries = [h for t in tools.trace for h in t["http"]]
    assert len(retries) == 2 and all(h["status"] == 503 for h in retries)  # retried before giving up
    chaos(0.0)
    reply = converse(policy, state, "yes please", "my number is 0300 999 8888")[-1]
    assert "call you back" in reply
    assert "callback" in state.outcomes


def test_cancel_flow(tools):
    record = store.book("whitening", _first_free("whitening"), "Zara Ahmed", "03117778888", clinic_now())
    policy, state = RulePolicy(tools), CallState()
    replies = converse(policy, state, "I want to cancel my appointment", "0311 777 8888", "yes")
    assert "whitening" in replies[1]
    assert "has been cancelled" in replies[2]
    assert not [a for a in store.appointments(phone="03117778888") if a["id"] == record["id"]]


def test_information_question_and_goodbye(tools):
    policy, state = RulePolicy(tools), CallState()
    reply = policy.respond(state, "What are your opening hours?")
    assert "Monday to Friday" in reply
    assert "Goodbye" in policy.respond(state, "No, that's all, thanks.")
    assert state.ended


def test_repeated_misunderstanding_transfers_to_human(tools):
    policy, state = RulePolicy(tools), CallState()
    converse(policy, state, "blah", "hmm", "uh")
    assert state.transferred and state.ended


def test_repeat_request(tools):
    policy, state = RulePolicy(tools), CallState(last_reply="Hello there.")
    first = policy.respond(state, "I'd like a check-up tomorrow")
    assert policy.respond(state, "Sorry, can you repeat that?") == f"Of course. {first}"


def _first_free(service: str) -> datetime:
    today = clinic_now().date()
    for offset in range(1, 30):
        slots = store.free_slots(today.fromordinal(today.toordinal() + offset), service, None, clinic_now())
        if slots:
            return slots[0].start
    raise AssertionError("no free slot")
