from datetime import date, time

import pytest

from app.agent.nlu import parse

MONDAY = date(2026, 12, 14)


@pytest.mark.parametrize("text, expected", [
    ("tomorrow", date(2026, 12, 15)),
    ("this Tuesday", date(2026, 12, 15)),
    ("next Tuesday", date(2026, 12, 22)),
    ("on Friday please", date(2026, 12, 18)),
    ("December 18th", date(2026, 12, 18)),
    ("the 3rd of January", date(2027, 1, 3)),
    ("the 20th", date(2026, 12, 20)),
    ("the day after tomorrow", date(2026, 12, 16)),
])
def test_dates(text, expected):
    assert parse(text, MONDAY).day == expected


@pytest.mark.parametrize("text, expected", [
    ("2:30 PM", time(14, 30)),
    ("at 3", time(15, 0)),
    ("10 am works", time(10, 0)),
    ("half past two", time(14, 30)),
    ("two thirty", time(14, 30)),
    ("noon", time(12, 0)),
])
def test_times(text, expected):
    assert parse(text, MONDAY, expecting="slot").at_time == expected


def test_date_numbers_are_not_read_as_times():
    parsed = parse("December 22nd", MONDAY)
    assert parsed.at_time is None


def test_booking_request_extracts_everything():
    parsed = parse("Hi, I'd like to book a cleaning next Tuesday afternoon.", MONDAY)
    assert "book" in parsed.intents
    assert parsed.service == "cleaning"
    assert parsed.day == date(2026, 12, 22)
    assert parsed.part_of_day == "afternoon"


def test_phone_and_name():
    assert parse("It's 0300 123 4567", MONDAY, expecting="phone").phone == "03001234567"
    assert parse("five five five, one two three, four five six seven", MONDAY, expecting="phone").phone == "5551234567"
    assert parse("My name is Sarah Johnson.", MONDAY).name == "Sarah Johnson"
    assert parse("Sarah Johnson", MONDAY, expecting="name").name == "Sarah Johnson"


def test_intents():
    assert "cancel" in parse("I need to cancel my appointment", MONDAY).intents
    assert "affirm" in parse("Yes, please book it", MONDAY).intents
    assert "human" in parse("Can I speak to a real person?", MONDAY).intents
    assert parse("What are your opening hours?", MONDAY).topic == "hours"
