"""Rule-based language understanding for the receptionist.

Extracts intent and slots (service, date, part of day, time, name, phone)
from a transcribed utterance. Deterministic, fast and testable; used when no
LLM is configured, and as the safety net when the LLM is unavailable.
"""

import re
from dataclasses import dataclass, field
from datetime import date, time, timedelta

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]
NUMBER_WORDS = {"forty-five": 45, "forty five": 45, "fifteen": 15, "thirty": 30, "zero": 0, "oh": 0, "one": 1,
                "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
                "ten": 10, "eleven": 11, "twelve": 12}
SERVICE_KEYWORDS = {
    "cleaning": ["clean", "hygien", "scale", "polish"],
    "checkup": ["check-up", "checkup", "check up", "exam", "examination", "routine", "consult"],
    "filling": ["filling", "cavity", "cavities"],
    "whitening": ["whiten", "bleach"],
    "emergency": ["emergency", "toothache", "tooth ache", "pain", "broken tooth", "chipped", "swelling"],
}
INFO_TOPICS = {
    "hours": ["hour", "open", "close", "closing", "opening"],
    "address": ["address", "located", "location", "where are you", "directions"],
    "price": ["price", "cost", "how much", "fee", "charge"],
    "insurance": ["insurance", "insured", "coverage"],
    "parking": ["parking", "park"],
}
AFFIRM = re.compile(r"\b(yes|yeah|yep|yup|sure|correct|right|ok|okay|perfect|great|please do|go ahead|"
                    r"sounds good|that works|book it|confirm)\b")
DENY = re.compile(r"\b(no|nope|nah|not really|wrong|incorrect|don't|do not)\b")
GOODBYE = re.compile(r"\b(bye|goodbye|that's all|that is all|nothing else|no thanks|no thank you|that's it)\b")
REPEAT = re.compile(r"\b(repeat|say that again|pardon|come again|sorry\?|what was that|didn't catch)\b")
HUMAN = re.compile(r"\b(human|real person|someone|receptionist|staff|operator|front desk)\b")
ASAP = re.compile(r"\b(as soon as possible|asap|earliest|soonest|first available|next available|any ?time|whenever)\b")
ORDINALS = {"first": 0, "1st": 0, "second": 1, "2nd": 1, "middle": 1, "third": 2, "3rd": 2, "last": -1}


@dataclass
class Parsed:
    text: str
    intents: set[str] = field(default_factory=set)
    service: str | None = None
    day: date | None = None
    part_of_day: str | None = None
    at_time: time | None = None
    ordinal: int | None = None
    asap: bool = False
    name: str | None = None
    phone: str | None = None
    topic: str | None = None


def _normalise(text: str) -> str:
    text = text.lower().replace("’", "'")
    for word, value in NUMBER_WORDS.items():
        text = re.sub(rf"\b{word}\b", str(value), text)
    return text


def parse_service(text: str) -> str | None:
    for service, keywords in SERVICE_KEYWORDS.items():
        if any(keyword in text for keyword in keywords):
            return service
    return None


def _weekday_date(text: str, today: date) -> date | None:
    match = re.search(rf"\b(next|this|coming)?\s*({'|'.join(WEEKDAYS)})\b", text)
    if not match:
        return None
    target = WEEKDAYS.index(match.group(2))
    if match.group(1) == "next":
        next_monday = today + timedelta(days=7 - today.weekday())
        return next_monday + timedelta(days=target)
    ahead = (target - today.weekday()) % 7 or 7
    return today + timedelta(days=ahead)


def _calendar_date(text: str, today: date) -> date | None:
    month_names = "|".join(MONTHS)
    patterns = [
        (rf"\b({month_names})\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", lambda m: (MONTHS.index(m[1]) + 1, int(m[2]))),
        (rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({month_names})\b", lambda m: (MONTHS.index(m[2]) + 1, int(m[1]))),
        (r"\bthe\s+(\d{1,2})(?:st|nd|rd|th)\b", lambda m: (today.month, int(m[1]))),
    ]
    for pattern, extract in patterns:
        match = re.search(pattern, text)
        if match:
            month, day_number = extract(match)
            for year in (today.year, today.year + 1):
                try:
                    candidate = date(year, month, day_number)
                except ValueError:
                    return None
                if candidate >= today:
                    return candidate
                if "the " in match.group(0):  # "the 5th" already passed this month -> next month
                    next_month = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
                    try:
                        return next_month.replace(day=day_number)
                    except ValueError:
                        return None
    return None


def parse_date(text: str, today: date) -> date | None:
    if "day after tomorrow" in text:
        return today + timedelta(days=2)
    if re.search(r"\btomorrow\b", text):
        return today + timedelta(days=1)
    if re.search(r"\btoday\b|\bthis (morning|afternoon|evening)\b", text):
        return today
    if re.search(r"\bnext week\b", text) and not re.search("|".join(WEEKDAYS), text):
        return today + timedelta(days=7 - today.weekday())
    return _weekday_date(text, today) or _calendar_date(text, today)


TIME_PATTERN = re.compile(r"\b(\d{1,2})(?:[:.](\d{2})|\s(30|15|45)\b)?\s*(a\.?m\.?|p\.?m\.?)?(?![\d:])")


def parse_time(text: str) -> time | None:
    """Times need an explicit marker ("2:30", "3 pm", "at 3") so dates are not misread."""
    if re.search(r"\bnoon\b|\bmidday\b", text):
        return time(12)
    half = re.search(r"\bhalf past (\d{1,2})\b", text)
    if half:
        return _to_24h(int(half.group(1)), 30, "")
    for match in TIME_PATTERN.finditer(text):
        hour, minute = int(match.group(1)), int(match.group(2) or match.group(3) or 0)
        if not (match.group(2) or match.group(3) or match.group(4)) or minute >= 60:
            continue
        if text[:match.start()].rstrip().endswith(("the", "of")):
            continue
        return _to_24h(hour, minute, match.group(4) or "")
    at_match = re.search(r"\bat (\d{1,2})\b(?!\s*(?:st|nd|rd|th))", text)
    if at_match:
        return _to_24h(int(at_match.group(1)), 0, "")
    return None


def _to_24h(hour: int, minute: int, marker: str) -> time | None:
    marker = marker.replace(".", "")
    if "pm" in marker and hour < 12:
        hour += 12
    elif "am" in marker and hour == 12:
        hour = 0
    elif not marker and 1 <= hour <= 6:  # clinic context: "at 3" means 3 PM
        hour += 12
    if not 0 <= hour <= 23:
        return None
    return time(hour, minute)


def parse_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    return digits if 7 <= len(digits) <= 15 else None


NAME_PATTERN = re.compile(r"\b(?:my name is|name's|this is|i am|i'm|it's|it is)\s+([a-z][a-z'\-]+(?:\s+[a-z][a-z'\-]+){0,2})")
NOT_NAMES = {"calling", "looking", "trying", "interested", "wondering", "a", "the", "just", "here", "fine", "good"}


def parse_name(text: str, expecting: bool) -> str | None:
    match = NAME_PATTERN.search(text)
    if match and match.group(1).split()[0] not in NOT_NAMES:
        return match.group(1).title()
    if expecting:
        words = re.findall(r"[a-z][a-z'\-]+", text)
        words = [w for w in words if w not in {"yes", "sure", "ok", "okay", "it", "is", "um", "uh", "my", "name"}]
        if 1 <= len(words) <= 3:
            return " ".join(words).title()
    return None


def parse(text: str, today: date, expecting: str | None = None) -> Parsed:
    """Parse one utterance. `expecting` is the slot the agent just asked for."""
    norm = _normalise(text)
    result = Parsed(text=text)
    result.service = parse_service(norm)
    result.day = parse_date(norm, today)
    part = re.search(r"\b(morning|afternoon|evening)\b", norm)
    result.part_of_day = part.group(1) if part else None
    result.at_time = parse_time(norm)
    result.asap = bool(ASAP.search(norm))
    ordinal = re.search(rf"\b({'|'.join(ORDINALS)})\b", norm)
    result.ordinal = ORDINALS[ordinal.group(1)] if ordinal and expecting == "slot" else None

    if expecting == "phone" or re.search(r"\b(number|phone)\b", norm):
        result.phone = parse_phone(norm)
    if expecting == "name" or NAME_PATTERN.search(norm):
        result.name = parse_name(norm, expecting == "name")

    for topic, keywords in INFO_TOPICS.items():
        if any(keyword in norm for keyword in keywords):
            result.topic = topic
            result.intents.add("info")
            break
    if re.search(r"\b(cancel|cancellation)\b", norm):
        result.intents.add("cancel")
    if re.search(r"\b(reschedule|move my|change my appointment)\b", norm):
        result.intents.add("reschedule")
    if re.search(r"\b(book|appointment|schedule|come in|see the dentist|visit|available|availability)\b", norm) \
            or result.service:
        result.intents.add("book")
    if AFFIRM.search(norm):
        result.intents.add("affirm")
    if DENY.search(norm):
        result.intents.add("deny")
    if GOODBYE.search(norm):
        result.intents.add("goodbye")
    if REPEAT.search(norm):
        result.intents.add("repeat")
    if HUMAN.search(norm) and re.search(r"\b(speak|talk|transfer|connect|real)\b", norm):
        result.intents.add("human")
    return result
