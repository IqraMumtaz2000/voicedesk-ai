"""LLM policy: the model decides what to say and which tools to call.

Uses OpenAI-compatible function calling with the same ToolExecutor as the
rule engine. Tool errors are returned to the model as tool results so it can
recover (offer other times, offer a call back) instead of crashing.
"""

import json
import logging

from openai import AuthenticationError, OpenAI, PermissionDeniedError

from app.agent.calendar_client import CalendarError
from app.agent.dialogue import CallState, clinic_now
from app.agent.tools import CLINIC_INFO, TOOL_SCHEMAS, ToolExecutor
from app.config import settings

logger = logging.getLogger(__name__)
MAX_TOOL_ROUNDS = 5
END_MARKER = "[END]"

_client: OpenAI | None = None
_disabled_reason = ""


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=settings.openai_api_key, base_url=settings.openai_base_url or None,
                         timeout=20, max_retries=1)
    return _client


def verify() -> None:
    """Check the key once at startup so the right engine is chosen."""
    global _disabled_reason
    if not settings.openai_api_key:
        _disabled_reason = "no API key"
        return
    try:
        _get_client().models.list()
    except (AuthenticationError, PermissionDeniedError):
        _disabled_reason = "API key rejected"
        logger.error("LLM provider rejected the API key; using the rule engine.")
    except Exception as error:  # endpoint may not support listing models; keep LLM enabled
        logger.warning("Could not verify LLM credentials: %s", error)


def is_available() -> bool:
    return bool(settings.openai_api_key) and not _disabled_reason


def status() -> str:
    return f"LLM tool calling ({settings.llm_model})" if is_available() else f"Rule engine ({_disabled_reason})"


def _system_prompt() -> str:
    now = clinic_now()
    facts = " ".join(CLINIC_INFO.values())
    return f"""You are {settings.agent_name}, the phone receptionist for {settings.clinic_name}.
Today is {now:%A, %B %d, %Y} and the time is {now:%H:%M}. Clinic facts: {facts}
Your words are spoken aloud: reply in 1-3 short sentences, no lists, no markdown. Say times like "2:30 PM".
Always use tools for availability and bookings; never invent free times.
Before book_appointment, read back service, date, time, name and phone and get a clear yes.
After booking, give the confirmation number. If a tool returns an error, apologise briefly and offer
another time or a call back from the front desk. If the caller asks for a person, call transfer_to_human.
When the caller has nothing else, say goodbye and end your message with {END_MARKER}."""


class LLMPolicy:
    name = "llm"

    def __init__(self, tools: ToolExecutor) -> None:
        self.tools = tools
        self.messages: list[dict] = [{"role": "system", "content": _system_prompt()}]

    def respond(self, state: CallState, text: str) -> str:
        if state.last_reply and len(self.messages) == 1:
            self.messages.append({"role": "assistant", "content": state.last_reply})
        self.messages.append({"role": "user", "content": text or "(silence)"})
        try:
            reply = self._run()
        except Exception as error:  # provider outage mid-call: hand over to a person
            logger.error("LLM call failed mid-call: %s", error)
            reply = "I'm sorry, I'm having a technical problem. Let me connect you to our front desk. " + END_MARKER
            state.transferred = True
        if END_MARKER in reply:
            state.ended = True
            reply = reply.replace(END_MARKER, "").strip()
        state.last_reply = reply
        return reply

    def _run(self) -> str:
        for _ in range(MAX_TOOL_ROUNDS):
            response = _get_client().chat.completions.create(
                model=settings.llm_model, temperature=0.3, messages=self.messages, tools=TOOL_SCHEMAS)
            message = response.choices[0].message
            if not message.tool_calls:
                content = (message.content or "").strip()
                self.messages.append({"role": "assistant", "content": content})
                return content
            self.messages.append(message.model_dump(exclude_none=True))
            for call in message.tool_calls:
                self.messages.append({"role": "tool", "tool_call_id": call.id,
                                      "content": json.dumps(self._execute(call.function.name,
                                                                          call.function.arguments))})
        return "Sorry, that took longer than expected. Could you say that again?"

    def _execute(self, name: str, raw_args: str) -> dict:
        try:
            args = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            return {"error": "invalid arguments"}
        try:
            return self.tools.run(name, args)
        except CalendarError as error:
            return {"error": type(error).__name__, "detail": str(error)}
        except (TypeError, ValueError) as error:
            return {"error": "bad arguments", "detail": str(error)}
