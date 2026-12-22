"""Нативный LLM API Tasklerq для Home Assistant Assist."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import uuid
from collections.abc import Callable
from typing import Any

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import llm
from homeassistant.util.hass_dict import HassKey

from .api import TasklerqApiError, TasklerqConflictError
from .const import DOMAIN
from .services import (
    capture_error,
    capture_response,
    select_runtime,
    undo_capture_error,
)

_LOGGER = logging.getLogger(__name__)

LLM_API_ID = DOMAIN
LLM_API_NAME = "Tasklerq"
LLM_TOOL_ADD = "tasklerq_add"
LLM_TOOL_UNDO = "tasklerq_undo"

LLM_CONFLICT_RETRY_BUDGET = 8.0
LLM_MAX_CONFLICT_RETRIES = 2

_LLM_API_UNREGISTER_KEY: HassKey[Callable[[], None]] = HassKey(
    f"{DOMAIN}_llm_api_unregister"
)

LLM_API_PROMPT = (
    "Для просьб добавить, записать, запланировать или напомнить о задаче, деле, "  # noqa: RUF001
    "покупке или событии вызывай инструмент tasklerq_add и передавай исходную "
    "фразу пользователя дословно, без переформулирования и без самостоятельного "
    "расчёта относительных дат в календарные числа.\n"
    "Не используй инструменты добавления в списки todo: сущности todo.* и "  # noqa: RUF001
    "calendar.tasklerq предназначены только для чтения и отметки выполнения.\n"
    "Чтобы отменить только что добавленное, вызывай инструмент tasklerq_undo.\n"
    "В ответе пользователю опирайся на поле speech из результата инструмента."  # noqa: RUF001
)


def _monotonic_time() -> float:
    """Текущее монотонное время цикла событий."""
    return asyncio.get_running_loop().time()


def _consume_task_exception(task: asyncio.Task[llm.ToolResult]) -> None:
    """Забрать исключение завершённой задачи, если все ожидающие были отменены."""
    if not task.cancelled():
        task.exception()


def _build_idempotency_key(llm_context: llm.LLMContext, cleaned_text: str) -> str:
    """Построить ключ идемпотентности для вызова tasklerq_add."""
    if llm_context.context and llm_context.context.id:
        digest = hashlib.sha256(
            f"{llm_context.context.id}\0{cleaned_text}".encode()
        ).hexdigest()[:32]
        return f"ha-llm:{digest}"
    return str(uuid.uuid4())


class TasklerqAddTool(llm.Tool):
    """Инструмент добавления задач, покупок и событий через Tasklerq Capture API."""

    name = LLM_TOOL_ADD
    integration = DOMAIN
    description = (
        "Добавить задачу, покупку, напоминание или событие в Tasklerq. "
        "Передавайте исходную фразу пользователя дословно."
    )
    annotations = llm.ToolAnnotations(
        read_only=False,
        destructive=False,
        idempotent=True,
        open_world=False,
    )
    parameters = probatio.Schema(
        {
            probatio.Required(
                "text",
                description=(
                    "Исходная фраза пользователя дословно, без переформулирования "
                    "и без расчёта дат."
                ),
            ): cv.string,
        }
    )

    def __init__(
        self,
        *,
        in_flight: dict[str, asyncio.Task[llm.ToolResult]] | None = None,
    ) -> None:
        """Сохранить таблицу singleflight для экземпляра API."""
        self._in_flight: dict[str, asyncio.Task[llm.ToolResult]] = (
            in_flight if in_flight is not None else {}
        )

    async def _async_execute_capture(
        self,
        hass: HomeAssistant,
        cleaned_text: str,
        idempotency_key: str,
    ) -> llm.ToolResult:
        """Выполнить capture, повторить 409 в пределах бюджета и обновить данные."""
        entry, client, coordinator = select_runtime(
            hass, list_id=None, allow_list_id=False
        )
        started = _monotonic_time()
        conflict_retries = 0

        while True:
            try:
                result = await client.async_capture(
                    text=cleaned_text,
                    source="ha_voice",
                    mode="auto",
                    idempotency_key=idempotency_key,
                    retry_conflict=False,
                )
            except TasklerqConflictError as err:
                if conflict_retries >= LLM_MAX_CONFLICT_RETRIES:
                    raise capture_error(hass, entry, err, cleaned_text) from err
                raw_delay = err.retry_after if err.retry_after is not None else 1
                delay = float(min(max(raw_delay, 1), 2))
                remaining = LLM_CONFLICT_RETRY_BUDGET - (_monotonic_time() - started)
                if delay > remaining:
                    raise capture_error(hass, entry, err, cleaned_text) from err
                conflict_retries += 1
                _LOGGER.debug(
                    "Tasklerq LLM capture returned 409; retrying (%d/%d) after %.1fs",
                    conflict_retries,
                    LLM_MAX_CONFLICT_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            except TasklerqApiError as err:
                raise capture_error(hass, entry, err, cleaned_text) from err
            break

        if result.status == "applied":
            await coordinator.async_refresh()
        return llm.ToolResult(data=capture_response(result))

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Добавить текст в Tasklerq, защищая от параллельных дублей."""
        try:
            validated: dict[str, Any] = self.parameters(tool_input.tool_args)
        except probatio.Invalid as err:
            raise HomeAssistantError(
                "Передайте непустой текст задачи для добавления в Tasklerq.",
                translation_domain=DOMAIN,
                translation_key="llm_empty_text",
            ) from err

        cleaned = str(validated["text"]).strip()
        if not cleaned:
            raise HomeAssistantError(
                "Передайте непустой текст задачи для добавления в Tasklerq.",
                translation_domain=DOMAIN,
                translation_key="llm_empty_text",
            )

        idempotency_key = _build_idempotency_key(llm_context, cleaned)
        task = self._in_flight.get(idempotency_key)
        if task is None:

            async def _leader() -> llm.ToolResult:
                try:
                    return await self._async_execute_capture(
                        hass, cleaned, idempotency_key
                    )
                finally:
                    self._in_flight.pop(idempotency_key, None)

            task = asyncio.create_task(_leader())
            task.add_done_callback(_consume_task_exception)
            self._in_flight[idempotency_key] = task

        result = await asyncio.shield(task)
        return llm.ToolResult(data=copy.deepcopy(result.data), error=result.error)


class TasklerqUndoTool(llm.Tool):
    """Инструмент отмены последнего голосового добавления в Tasklerq."""

    name = LLM_TOOL_UNDO
    integration = DOMAIN
    description = "Отменить последнее голосовое добавление в Tasklerq."
    annotations = llm.ToolAnnotations(
        read_only=False,
        destructive=True,
        idempotent=False,
        open_world=False,
    )
    parameters = probatio.Schema({})

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Отменить последний голосовой capture и обновить координатор."""
        entry, client, coordinator = select_runtime(
            hass, list_id=None, allow_list_id=False
        )
        try:
            result = await client.async_undo_last_capture()
        except TasklerqApiError as err:
            raise undo_capture_error(hass, entry, err) from err

        await coordinator.async_refresh()
        return llm.ToolResult(
            data={
                "count": result.removed,
                "speech": result.speech,
                "capture_id": result.capture_id,
            }
        )


class TasklerqLlmApi(llm.API):
    """LLM API Tasklerq для голосового ассистента Home Assistant."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Инициализировать LLM API для домена tasklerq."""
        super().__init__(hass=hass, id=LLM_API_ID, name=LLM_API_NAME)

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Вернуть экземпляр API для инструментов tasklerq_add и tasklerq_undo."""
        in_flight: dict[str, asyncio.Task[llm.ToolResult]] = {}
        return llm.APIInstance(
            api=self,
            api_prompt=LLM_API_PROMPT,
            llm_context=llm_context,
            tools=[
                TasklerqAddTool(in_flight=in_flight),
                TasklerqUndoTool(),
            ],
            custom_serializer=llm.selector_serializer,
        )


def async_setup_llm_api(hass: HomeAssistant) -> None:
    """Идемпотентно зарегистрировать LLM API Tasklerq."""
    if _LLM_API_UNREGISTER_KEY in hass.data:
        return
    hass.data[_LLM_API_UNREGISTER_KEY] = llm.async_register_api(
        hass, TasklerqLlmApi(hass)
    )
    _LOGGER.debug("Registered LLM API %s", LLM_API_ID)


def async_unload_llm_api(hass: HomeAssistant) -> None:
    """Снять регистрацию LLM API Tasklerq."""
    unregister = hass.data.pop(_LLM_API_UNREGISTER_KEY, None)
    if unregister is not None:
        unregister()
        _LOGGER.debug("Unregistered LLM API %s", LLM_API_ID)
