"""Isolated storage, no LLM, and the Calendar API served in-process."""

import os
import shutil
import tempfile
from pathlib import Path

_TEST_STORAGE = Path(tempfile.mkdtemp(prefix="voicedesk-test-", dir=os.environ.get("TEST_TMP_DIR")))
os.environ["STORAGE_DIR"] = str(_TEST_STORAGE)
os.environ["OPENAI_API_KEY"] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.agent.calendar_client import CalendarClient  # noqa: E402
from app.agent.tools import ToolExecutor  # noqa: E402
from app.calendar_api import app as calendar_module  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def seeded_calendar():
    calendar_module.seed()
    yield
    shutil.rmtree(_TEST_STORAGE, ignore_errors=True)


@pytest.fixture
def calendar_http():
    return TestClient(calendar_module.calendar_app)


@pytest.fixture
def tools(calendar_http):
    return ToolExecutor(client=CalendarClient(http=calendar_http, retries=1))


@pytest.fixture
def chaos(calendar_http):
    def set_chaos(failure_rate: float) -> None:
        calendar_http.put("/v1/admin/chaos", json={"failure_rate": failure_rate, "latency_ms": 0},
                          headers={"X-API-Key": "local-dev-calendar-key"})
    yield set_chaos
    set_chaos(0.0)
