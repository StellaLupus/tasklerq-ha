"""Нативный LLM API Tasklerq для Home Assistant Assist."""

import asyncio
import hashlib
import logging
import sys
import types
import uuid
from typing import Any
from unittest.mock import patch

import aiohttp
import probatio
import pytest
from custom_components.tasklerq import async_unload_entry
from custom_components.tasklerq import llm_api as tasklerq_llm
from custom_components.tasklerq.api import CAPTURE_TIMEOUT_VOICE
from custom_components.tasklerq.const import CONF_TOKEN, CONF_URL, DOMAIN
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import frame, llm
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from .const import (
    BASE_URL,
    HOUSEHOLD_ID,
    ITEM_ID,
    LIST_ID,
    OTHER_HOUSEHOLD_ID,
    OTHER_LIST_ID,
    SNAPSHOT_URL,
    TOKEN,
    household_payload,
    item_payload,
    list_payload,
    snapshot_payload,
)

SECOND_BASE_URL = "http://tasklerq-two.test"
CAPTURE_URL = f"{BASE_URL}/api/v1/capture"
UNDO_LAST_URL = f"{BASE_URL}/api/v1/captures/undo-last"
CAPTURE_ID = "019a1b2c-e5f6-7a7b-8c8d-92a3b4c5d6e7"
SECRET_PHRASE = "секретная задача купить молоко завтра"


@pytest.fixture(autouse=True)
def _stub_conversation_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменить trace-хук conversation без зависимости hassil."""
    if "homeassistant.components.conversation" in sys.modules:
        return
    stub = types.ModuleType("homeassistant.components.conversation")

    class _ConversationTraceEventType:
        TOOL_CALL = "tool_call"

    def _async_conversation_trace_append(*args: Any, **kwargs: Any) -> None:
        return None

    stub.ConversationTraceEventType = _ConversationTraceEventType  # type: ignore[attr-defined]
    stub.async_conversation_trace_append = _async_conversation_trace_append  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.components.conversation", stub)


def _llm_context(context_id: str | None = "ctx-1") -> llm.LLMContext:
    """Создать LLMContext для тестов."""
    return llm.LLMContext(
        platform="test_agent",
        context=Context(id=context_id) if context_id is not None else None,
        language="ru",
        assistant="conversation",
        device_id=None,
    )


def _capture_payload(
    *,
    status: str = "applied",
    capture_id: str = CAPTURE_ID,
    speech: str = "Добавил задачу: купить молоко.",
    items: list[dict[str, Any]] | None = None,
    draft_id: str | None = None,
    fallback: bool = False,
) -> dict[str, Any]:
    """Ответ POST /api/v1/capture."""
    return {
        "capture_id": capture_id,
        "status": status,
        "fallback": fallback,
        "speech": speech,
        "items": (
            [
                {
                    "id": ITEM_ID,
                    "title": "купить молоко",
                    "list_id": LIST_ID,
                    "kind": "shopping",
                    "due_date": "2026-11-04",
                    "due_at": None,
                }
            ]
            if items is None
            else items
        ),
        "draft_id": draft_id,
        "expires_at": None,
        "clarifications": [],
    }


def _error_payload(message: str = "error") -> dict[str, Any]:
    """Конверт ошибки API."""
    return {"error": {"code": "error", "message": message, "details": {}}}


def _calls(aioclient_mock: Any, method: str, path: str) -> list[Any]:
    """Запросы указанного метода и пути."""
    return [
        call
        for call in aioclient_mock.mock_calls
        if call[0].lower() == method.lower() and call[1].path == path
    ]


async def _setup_entry(
    hass: HomeAssistant,
    aioclient_mock: Any,
    *,
    entry_id: str = "tasklerq_llm_test",
    base_url: str = BASE_URL,
    household_id: str = HOUSEHOLD_ID,
    lists: list[dict[str, Any]] | None = None,
    items: list[dict[str, Any]] | None = None,
) -> MockConfigEntry:
    """Добавить и загрузить запись Tasklerq."""
    aioclient_mock.get(
        f"{base_url}/api/v1/household",
        json=household_payload(household_id=household_id),
    )
    aioclient_mock.get(
        f"{base_url}/api/v1/snapshot",
        json=snapshot_payload(
            lists=[list_payload()] if lists is None else lists,
            items=[] if items is None else items,
            calendar_events=[],
        ),
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_URL: base_url, CONF_TOKEN: TOKEN},
        unique_id=household_id,
        title="Семья",
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


class _FakeLoop:
    """Управляемые часы для проверки бюджета повторов 409."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        """Текущее время бюджета."""
        return self.now


async def test_merged_api_calls_tools_without_report_usage(
    hass: HomeAssistant,
    aioclient_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """MergedAPI (assist + tasklerq) вызывает инструменты без report_usage."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CAPTURE_URL, json=_capture_payload())
    aioclient_mock.post(
        UNDO_LAST_URL,
        json={
            "capture_id": CAPTURE_ID,
            "status": "undone",
            "removed": 1,
            "speech": "Отменил последнее добавление.",
        },
    )
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    ctx = _llm_context("ctx-merged")
    with (
        caplog.at_level(logging.ERROR, logger="homeassistant.components.llm"),
        patch.object(frame, "report_usage") as report_usage_mock,
    ):
        api_instance = await llm.async_get_api(
            hass, [llm.LLM_API_ASSIST, "tasklerq"], ctx
        )
        tool_names = {tool.name for tool in api_instance.tools}
        assert "tasklerq__tasklerq_add" in tool_names
        assert "tasklerq__tasklerq_undo" in tool_names

        for tool in api_instance.tools:
            if tool.name in {"tasklerq__tasklerq_add", "tasklerq__tasklerq_undo"}:
                assert tool.integration == DOMAIN
                schema = probatio.to_openapi(
                    tool.parameters,
                    custom_serializer=api_instance.custom_serializer,
                )
                assert schema["type"] == "object"

        add_result = await api_instance.async_call_tool(
            llm.ToolInput(
                tool_name="tasklerq__tasklerq_add",
                tool_args={"text": "купить молоко завтра"},
            )
        )
        assert isinstance(add_result, llm.ToolResult)
        assert add_result.data["status"] == "applied"
        assert add_result.data["speech"] == "Добавил задачу: купить молоко."

        undo_result = await api_instance.async_call_tool(
            llm.ToolInput(
                tool_name="tasklerq__tasklerq_undo",
                tool_args={},
            )
        )
        assert isinstance(undo_result, llm.ToolResult)
        assert undo_result.data == {
            "count": 1,
            "speech": "Отменил последнее добавление.",
            "capture_id": CAPTURE_ID,
        }

        report_usage_mock.assert_not_called()

    llm_errors = [
        record
        for record in caplog.records
        if record.name == "homeassistant.components.llm"
        and record.levelno >= logging.ERROR
    ]
    assert llm_errors == []


async def test_api_prompt_contains_required_instructions(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """api_prompt описывает дословную передачу, запрет todo-добавления и speech."""
    await _setup_entry(hass, aioclient_mock)
    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())
    prompt = api_instance.api_prompt

    assert "tasklerq__" not in prompt
    assert "tasklerq_add" in prompt
    assert "tasklerq_undo" in prompt
    assert "speech" in prompt
    assert "todo" in prompt.lower()
    assert "дословно" in prompt.lower()
    assert "дат" in prompt.lower()


async def test_tasklerq_add_trims_text_uses_voice_and_refreshes(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """tasklerq_add обрезает текст, шлёт ha_voice/auto и обновляет координатор."""
    assert CAPTURE_TIMEOUT_VOICE >= 8.0
    entry = await _setup_entry(hass, aioclient_mock, items=[])
    aioclient_mock.clear_requests()
    aioclient_mock.post(CAPTURE_URL, json=_capture_payload())
    aioclient_mock.get(
        SNAPSHOT_URL,
        json=snapshot_payload(
            items=[item_payload(ITEM_ID, title="купить молоко")],
            calendar_events=[],
        ),
    )

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-add"))
    result = await api_instance.async_call_tool(
        llm.ToolInput(
            tool_name="tasklerq_add",
            tool_args={"text": "  купить молоко завтра \n"},
        )
    )

    assert isinstance(result, llm.ToolResult)
    assert result.data == {
        "status": "applied",
        "speech": "Добавил задачу: купить молоко.",
        "items": _capture_payload()["items"],
        "draft_id": None,
        "capture_id": CAPTURE_ID,
        "fallback": False,
    }
    calls = _calls(aioclient_mock, "POST", "/api/v1/capture")
    assert len(calls) == 1
    body = calls[0][2]
    headers = calls[0][3]
    assert body["text"] == "купить молоко завтра"
    assert body["source"] == "ha_voice"
    assert body["mode"] == "auto"
    assert body["idempotency_key"] == headers["Idempotency-Key"]
    assert ITEM_ID in entry.runtime_data.coordinator.data.items


async def test_tasklerq_add_rejected_returns_result_without_refresh(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """status=rejected возвращает ToolResult и speech без обновления snapshot."""
    await _setup_entry(hass, aioclient_mock, items=[])
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        CAPTURE_URL,
        json=_capture_payload(
            status="rejected",
            speech="Не смог добавить задачу.",  # noqa: RUF001
            items=[],
        ),
    )
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    api_instance = await llm.async_get_api(
        hass, "tasklerq", _llm_context("ctx-rejected")
    )
    result = await api_instance.async_call_tool(
        llm.ToolInput(
            tool_name="tasklerq_add",
            tool_args={"text": "непонятная фраза"},
        )
    )

    assert isinstance(result, llm.ToolResult)
    assert result.data["status"] == "rejected"
    assert result.data["speech"] == "Не смог добавить задачу."  # noqa: RUF001
    assert result.data["items"] == []
    assert not _calls(aioclient_mock, "GET", "/api/v1/snapshot")


@pytest.mark.parametrize("bad_args", [{"text": ""}, {"text": "   \t\n  "}, {}])
async def test_tasklerq_add_empty_text_raises_russian_error(
    hass: HomeAssistant, aioclient_mock: Any, bad_args: dict[str, Any]
) -> None:
    """Пустой или пробельный text даёт русскую ошибку без HTTP-запроса."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())

    with pytest.raises(HomeAssistantError, match="непустой текст"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args=bad_args)
        )

    assert not _calls(aioclient_mock, "POST", "/api/v1/capture")


async def test_tasklerq_undo_success_and_zero_removed(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """tasklerq_undo вызывает undo-last, обновляет координатор, допускает removed=0."""
    entry = await _setup_entry(
        hass,
        aioclient_mock,
        items=[item_payload(ITEM_ID, title="купить молоко")],
    )
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        UNDO_LAST_URL,
        json={
            "capture_id": CAPTURE_ID,
            "status": "undone",
            "removed": 2,
            "speech": "Отменил 2 элемента.",
        },
    )
    aioclient_mock.get(
        SNAPSHOT_URL,
        json=snapshot_payload(items=[], deleted_item_ids=[ITEM_ID], calendar_events=[]),
    )

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())
    result = await api_instance.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
    )
    assert isinstance(result, llm.ToolResult)
    assert result.data == {
        "count": 2,
        "speech": "Отменил 2 элемента.",
        "capture_id": CAPTURE_ID,
    }
    assert entry.runtime_data.coordinator.data.items == {}

    aioclient_mock.clear_requests()
    aioclient_mock.post(
        UNDO_LAST_URL,
        json={
            "capture_id": None,
            "status": "undone",
            "removed": 0,
            "speech": "Нечего отменять.",
        },
    )
    aioclient_mock.get(
        SNAPSHOT_URL, json=snapshot_payload(items=[], calendar_events=[])
    )

    zero_result = await api_instance.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
    )
    assert isinstance(zero_result, llm.ToolResult)
    assert zero_result.data == {
        "count": 0,
        "speech": "Нечего отменять.",
        "capture_id": None,
    }


async def test_tasklerq_add_parallel_singleflight_and_copy(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """Параллельные дубликаты (включая пробелы по краям) делают ровно 1 HTTP-запрос."""
    assert await async_setup_component(hass, "llm", {})
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _side_effect(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        entered.set()
        await release.wait()
        return AiohttpClientMockResponse(method, url, json=_capture_payload())

    aioclient_mock.post(CAPTURE_URL, side_effect=_side_effect)
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    api_instance = await llm.async_get_api(
        hass, [llm.LLM_API_ASSIST, "tasklerq"], _llm_context("ctx-parallel")
    )

    first = asyncio.create_task(
        api_instance.async_call_tool(
            llm.ToolInput(
                tool_name="tasklerq__tasklerq_add",
                tool_args={"text": "купить молоко"},
            )
        )
    )
    await entered.wait()
    second = asyncio.create_task(
        api_instance.async_call_tool(
            llm.ToolInput(
                tool_name="tasklerq__tasklerq_add",
                tool_args={"text": "  купить молоко  "},
            )
        )
    )
    await asyncio.sleep(0)
    release.set()

    res1, res2 = await asyncio.gather(first, second)
    assert res1.data == res2.data
    assert res1.data is not res2.data
    assert len(_calls(aioclient_mock, "POST", "/api/v1/capture")) == 1


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_tasklerq_add_singleflight_survives_waiter_cancellation(
    hass: HomeAssistant, aioclient_mock: Any, cancel_first: bool
) -> None:
    """Отмена одного из параллельных waiters не отменяет общий HTTP-запрос."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _side_effect(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        entered.set()
        await release.wait()
        return AiohttpClientMockResponse(method, url, json=_capture_payload())

    aioclient_mock.post(CAPTURE_URL, side_effect=_side_effect)
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-cancel"))
    first = asyncio.create_task(
        api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    )
    await entered.wait()
    second = asyncio.create_task(
        api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    )
    await asyncio.sleep(0)

    to_cancel, survivor = (first, second) if cancel_first else (second, first)
    to_cancel.cancel()
    with pytest.raises(asyncio.CancelledError):
        await to_cancel

    release.set()
    result = await survivor
    assert result.data["status"] == "applied"
    assert len(_calls(aioclient_mock, "POST", "/api/v1/capture")) == 1


async def test_tasklerq_add_idempotency_key_rules(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """Одинаковый context.id и текст дают прежний ключ; смена/None — новый."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CAPTURE_URL, json=_capture_payload())
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    phrase = "Купить  Молоко"
    expected_key = (
        "ha-llm:" + hashlib.sha256(f"ctx-1\0{phrase}".encode()).hexdigest()[:32]
    )

    api1 = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-1"))
    await api1.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": f" {phrase} "})
    )
    await api1.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": phrase})
    )

    api2 = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-2"))
    await api2.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": phrase})
    )

    api_none = await llm.async_get_api(hass, "tasklerq", _llm_context(None))
    await api_none.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": phrase})
    )
    await api_none.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": phrase})
    )

    calls = _calls(aioclient_mock, "POST", "/api/v1/capture")
    keys = [call[2]["idempotency_key"] for call in calls]
    assert keys[0] == expected_key
    assert keys[1] == expected_key
    assert keys[2].startswith("ha-llm:")
    assert keys[2] != expected_key
    uuid.UUID(keys[3])
    uuid.UUID(keys[4])
    assert keys[3] != keys[4]


async def test_tasklerq_add_409_retries_within_bounds_and_succeeds(
    hass: HomeAssistant, aioclient_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """409 повторяется после паузы 1..=2 сек и при 200 возвращает ToolResult."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    fake_loop = _FakeLoop()

    async def _fake_sleep(delay: float) -> None:
        fake_loop.sleeps.append(delay)
        fake_loop.now += delay

    monkeypatch.setattr(tasklerq_llm, "_monotonic_time", fake_loop.time)
    monkeypatch.setattr(tasklerq_llm.asyncio, "sleep", _fake_sleep)

    attempts = 0

    async def _side_effect(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return AiohttpClientMockResponse(
                method,
                url,
                status=409,
                json=_error_payload("Busy"),
                headers={"Retry-After": "0"},
            )
        if attempts == 2:
            return AiohttpClientMockResponse(
                method,
                url,
                status=409,
                json=_error_payload("Busy"),
                headers={"Retry-After": "5"},
            )
        return AiohttpClientMockResponse(method, url, json=_capture_payload())

    aioclient_mock.post(CAPTURE_URL, side_effect=_side_effect)
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-409"))
    result = await api_instance.async_call_tool(
        llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
    )

    assert result.data["status"] == "applied"
    assert attempts == 3
    assert fake_loop.sleeps == [1.0, 2.0]


async def test_tasklerq_add_409_exhausts_max_retries(
    hass: HomeAssistant, aioclient_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """После 2 повторов 409 поднимается русская HomeAssistantError."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    fake_loop = _FakeLoop()

    async def _fake_sleep(delay: float) -> None:
        fake_loop.sleeps.append(delay)
        fake_loop.now += delay

    monkeypatch.setattr(tasklerq_llm, "_monotonic_time", fake_loop.time)
    monkeypatch.setattr(tasklerq_llm.asyncio, "sleep", _fake_sleep)

    aioclient_mock.post(
        CAPTURE_URL,
        status=409,
        json=_error_payload("Busy"),
        headers={"Retry-After": "1"},
    )

    api_instance = await llm.async_get_api(
        hass, "tasklerq", _llm_context("ctx-409-max")
    )
    with pytest.raises(HomeAssistantError, match="уже обрабатывает"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )

    assert len(_calls(aioclient_mock, "POST", "/api/v1/capture")) == 3
    assert fake_loop.sleeps == [1.0, 1.0]


async def test_tasklerq_add_409_exhausts_budget_including_first_request_time(
    hass: HomeAssistant, aioclient_mock: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Бюджет 8 секунд включает время первого HTTP-запроса."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    fake_loop = _FakeLoop()

    async def _fake_sleep(delay: float) -> None:
        fake_loop.sleeps.append(delay)
        fake_loop.now += delay

    monkeypatch.setattr(tasklerq_llm, "_monotonic_time", fake_loop.time)
    monkeypatch.setattr(tasklerq_llm.asyncio, "sleep", _fake_sleep)

    async def _side_effect(
        method: str, url: Any, data: Any
    ) -> AiohttpClientMockResponse:
        fake_loop.now += 7.5
        return AiohttpClientMockResponse(
            method,
            url,
            status=409,
            json=_error_payload("Busy"),
            headers={"Retry-After": "1"},
        )

    aioclient_mock.post(CAPTURE_URL, side_effect=_side_effect)

    api_instance = await llm.async_get_api(
        hass, "tasklerq", _llm_context("ctx-409-budget")
    )
    with pytest.raises(HomeAssistantError, match="уже обрабатывает"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )

    assert len(_calls(aioclient_mock, "POST", "/api/v1/capture")) == 1
    assert fake_loop.sleeps == []


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (401, None, "авторизация"),
        (422, None, "отклонил"),
        (429, {"Retry-After": "5"}, "5 сек"),
        (503, None, "разбор недоступен"),
        (500, None, "недоступен"),
    ],
)
async def test_tasklerq_add_http_errors_and_reauth(
    hass: HomeAssistant,
    aioclient_mock: Any,
    status: int,
    headers: dict[str, str] | None,
    expected: str,
) -> None:
    """Ошибки tasklerq_add дают русскую ошибку; 401 запускает reauth."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        CAPTURE_URL,
        status=status,
        json=_error_payload("API error"),
        headers=headers,
    )

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())
    with pytest.raises(HomeAssistantError, match=expected):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    await hass.async_block_till_done()

    if status == 401:
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert any(flow["context"]["source"] == SOURCE_REAUTH for flow in flows)


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (401, None, "авторизация"),
        (422, None, "отклонил"),
        (429, {"Retry-After": "5"}, "5 сек"),
        (503, None, "недоступен"),
        (500, None, "недоступен"),
    ],
)
async def test_tasklerq_undo_http_errors_and_reauth(
    hass: HomeAssistant,
    aioclient_mock: Any,
    status: int,
    headers: dict[str, str] | None,
    expected: str,
) -> None:
    """Ошибки tasklerq_undo дают русскую ошибку; 401 запускает reauth."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        UNDO_LAST_URL,
        status=status,
        json=_error_payload("API error"),
        headers=headers,
    )

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())
    with pytest.raises(HomeAssistantError, match=expected):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
        )
    await hass.async_block_till_done()

    if status == 401:
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert any(flow["context"]["source"] == SOURCE_REAUTH for flow in flows)


@pytest.mark.parametrize(
    "exc",
    [aiohttp.ClientConnectionError(), TimeoutError()],
)
async def test_tasklerq_tools_network_and_timeout_errors(
    hass: HomeAssistant, aioclient_mock: Any, exc: Exception
) -> None:
    """Сетевые ошибки и таймауты в обоих инструментах дают русскую ошибку."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CAPTURE_URL, exc=exc)
    aioclient_mock.post(UNDO_LAST_URL, exc=exc)

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())
    with pytest.raises(HomeAssistantError, match="недоступен"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    with pytest.raises(HomeAssistantError, match="недоступен"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
        )


async def test_tasklerq_tools_require_single_loaded_entry(
    hass: HomeAssistant, aioclient_mock: Any
) -> None:
    """Отсутствие или несколько загруженных записей дают русскую ошибку."""
    tasklerq_llm.async_setup_llm_api(hass)
    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context())

    with pytest.raises(HomeAssistantError, match="не настроен"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    with pytest.raises(HomeAssistantError, match="не настроен"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
        )

    await _setup_entry(hass, aioclient_mock, lists=[list_payload(LIST_ID)])
    await _setup_entry(
        hass,
        aioclient_mock,
        entry_id="tasklerq_llm_second",
        base_url=SECOND_BASE_URL,
        household_id=OTHER_HOUSEHOLD_ID,
        lists=[list_payload(OTHER_LIST_ID, is_default=False)],
    )

    with pytest.raises(HomeAssistantError, match="несколько подключений") as add_err:
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": "купить хлеб"})
        )
    assert "list_id" not in str(add_err.value)

    with pytest.raises(HomeAssistantError, match="несколько подключений") as undo_err:
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_undo", tool_args={})
        )
    assert "list_id" not in str(undo_err.value)


async def test_llm_api_lifecycle(
    hass: HomeAssistant,
    aioclient_mock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Жизненный цикл регистрации и снятия LLM API при загрузке/выгрузке записей."""
    first = await _setup_entry(
        hass, aioclient_mock, entry_id="tasklerq_first", household_id=HOUSEHOLD_ID
    )
    assert any(api.id == DOMAIN for api in llm.async_get_apis(hass))

    second = await _setup_entry(
        hass,
        aioclient_mock,
        entry_id="tasklerq_second",
        base_url=SECOND_BASE_URL,
        household_id=OTHER_HOUSEHOLD_ID,
    )
    assert any(api.id == DOMAIN for api in llm.async_get_apis(hass))

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert any(api.id == DOMAIN for api in llm.async_get_apis(hass))

    async def _fail_unload(*args: Any, **kwargs: Any) -> bool:
        return False

    with monkeypatch.context() as mp:
        mp.setattr(hass.config_entries, "async_unload_platforms", _fail_unload)
        assert not await async_unload_entry(hass, second)
        assert any(api.id == DOMAIN for api in llm.async_get_apis(hass))

    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    assert not any(api.id == DOMAIN for api in llm.async_get_apis(hass))

    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    assert any(api.id == DOMAIN for api in llm.async_get_apis(hass))


async def test_llm_logs_do_not_leak_token_or_task_text(
    hass: HomeAssistant,
    aioclient_mock: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Логи компонента не содержат ни токен, ни текст задачи."""
    await _setup_entry(hass, aioclient_mock)
    aioclient_mock.clear_requests()
    aioclient_mock.post(CAPTURE_URL, json=_capture_payload())
    aioclient_mock.get(SNAPSHOT_URL, json=snapshot_payload(calendar_events=[]))

    api_instance = await llm.async_get_api(hass, "tasklerq", _llm_context("ctx-logs"))
    with caplog.at_level(logging.DEBUG, logger="custom_components.tasklerq"):
        await api_instance.async_call_tool(
            llm.ToolInput(tool_name="tasklerq_add", tool_args={"text": SECRET_PHRASE})
        )

    assert TOKEN not in caplog.text
    assert SECRET_PHRASE not in caplog.text
