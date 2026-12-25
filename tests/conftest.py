"""Lightweight Home Assistant 2026.12.3 stubs for local pytest execution."""

from __future__ import annotations

import sys
import types
from collections.abc import AsyncGenerator, AsyncIterable, Callable, Mapping
from dataclasses import dataclass
from enum import IntFlag, StrEnum
from typing import Any


def _install_ha_stubs() -> None:
    if "homeassistant" in sys.modules:
        return

    ha = types.ModuleType("homeassistant")
    sys.modules["homeassistant"] = ha

    # --- homeassistant.const ---
    const = types.ModuleType("homeassistant.const")
    const.CONF_API_KEY = "api_key"
    const.CONF_URL = "url"
    const.MATCH_ALL = "*"

    class Platform(StrEnum):
        CONVERSATION = "conversation"

    const.Platform = Platform
    sys.modules["homeassistant.const"] = const

    # --- homeassistant.core ---
    core = types.ModuleType("homeassistant.core")

    class HomeAssistant:
        def __init__(self) -> None:
            self.config_entries = FakeConfigEntriesManager()
            self.issues: dict[tuple[str, str], dict[str, Any]] = {}

    def callback(func: Callable[..., Any]) -> Callable[..., Any]:
        return func

    core.HomeAssistant = HomeAssistant
    core.callback = callback
    sys.modules["homeassistant.core"] = core

    # --- homeassistant.config_entries ---
    ce = types.ModuleType("homeassistant.config_entries")

    class AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class ConfigEntry:
        def __init__(
            self,
            *,
            entry_id: str = "entry_1",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
            title: str = "Hermes Assist",
            unique_id: str | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.data = dict(data or {})
            self.options = dict(options or {})
            self.title = title
            self.unique_id = unique_id
            self.runtime_data: Any = None
            self.reauth_started = False

        def __class_getitem__(cls, _item: Any) -> type[ConfigEntry]:
            return cls

        def async_start_reauth(self, hass: Any, *_args: Any, **_kwargs: Any) -> None:
            self.reauth_started = True

    class FakeConfigEntriesManager:
        def __init__(self) -> None:
            self.forwarded: list[tuple[str, list[Any]]] = []
            self.unloaded: list[tuple[str, list[Any]]] = []

        async def async_forward_entry_setups(
            self, entry: ConfigEntry, platforms: list[Any]
        ) -> None:
            self.forwarded.append((entry.entry_id, list(platforms)))

        async def async_unload_platforms(
            self, entry: ConfigEntry, platforms: list[Any]
        ) -> bool:
            self.unloaded.append((entry.entry_id, list(platforms)))
            return True

    class ConfigFlow:
        def __init_subclass__(cls, *, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls.DOMAIN = domain

        def __init__(self) -> None:
            self.hass: HomeAssistant = HomeAssistant()
            self._unique_id: str | None = None
            self._configured_unique_ids: set[str] = set()
            self._reauth_entry: ConfigEntry | None = None
            self._reconfigure_entry: ConfigEntry | None = None

        async def async_set_unique_id(self, unique_id: str | None) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self) -> None:
            if self._unique_id and self._unique_id in self._configured_unique_ids:
                raise AbortFlow("already_configured")

        def _get_reauth_entry(self) -> ConfigEntry:
            assert self._reauth_entry is not None
            return self._reauth_entry

        def _get_reconfigure_entry(self) -> ConfigEntry:
            assert self._reconfigure_entry is not None
            return self._reconfigure_entry

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_create_entry(
            self, *, title: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            return {
                "type": "create_entry",
                "title": title,
                "data": data,
                "unique_id": self._unique_id,
            }

        def async_update_reload_and_abort(
            self,
            entry: ConfigEntry,
            *,
            unique_id: str | None = None,
            title: str | None = None,
            data: Mapping[str, Any] | None = None,
        ) -> dict[str, Any]:
            if unique_id is not None:
                entry.unique_id = unique_id
            if title is not None:
                entry.title = title
            if data is not None:
                entry.data = dict(data)
            return {
                "type": "abort",
                "reason": "updated_and_reloaded",
                "entry": entry,
            }

        def add_suggested_values_to_schema(
            self, data_schema: Any, suggested_values: Mapping[str, Any]
        ) -> Any:
            return data_schema

    class OptionsFlow:
        def __init__(self) -> None:
            self.config_entry: ConfigEntry = ConfigEntry()

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(self, *, data: dict[str, Any]) -> dict[str, Any]:
            return {"type": "create_entry", "data": data}

    class OptionsFlowWithReload(OptionsFlow):
        automatic_reload = True

    ce.AbortFlow = AbortFlow
    ce.ConfigEntry = ConfigEntry
    ce.ConfigFlow = ConfigFlow
    ce.ConfigFlowResult = dict[str, Any]
    ce.OptionsFlow = OptionsFlow
    ce.OptionsFlowWithReload = OptionsFlowWithReload
    sys.modules["homeassistant.config_entries"] = ce

    # --- homeassistant.helpers ---
    helpers = types.ModuleType("homeassistant.helpers")
    sys.modules["homeassistant.helpers"] = helpers

    # aiohttp_client
    aiohttp_client = types.ModuleType("homeassistant.helpers.aiohttp_client")
    aiohttp_client.async_get_clientsession = lambda hass: getattr(hass, "_http_session", None)
    sys.modules["homeassistant.helpers.aiohttp_client"] = aiohttp_client

    # entity_platform
    ep = types.ModuleType("homeassistant.helpers.entity_platform")
    ep.AddConfigEntryEntitiesCallback = Callable[[list[Any]], None]
    sys.modules["homeassistant.helpers.entity_platform"] = ep

    # issue_registry
    ir = types.ModuleType("homeassistant.helpers.issue_registry")

    class IssueSeverity(StrEnum):
        WARNING = "warning"
        ERROR = "error"
        CRITICAL = "critical"

    def async_create_issue(
        hass: HomeAssistant,
        domain: str,
        issue_id: str,
        **kwargs: Any,
    ) -> None:
        hass.issues[(domain, issue_id)] = kwargs

    def async_delete_issue(
        hass: HomeAssistant, domain: str, issue_id: str
    ) -> None:
        hass.issues.pop((domain, issue_id), None)

    ir.IssueSeverity = IssueSeverity
    ir.async_create_issue = async_create_issue
    ir.async_delete_issue = async_delete_issue
    sys.modules["homeassistant.helpers.issue_registry"] = ir

    # intent
    intent_mod = types.ModuleType("homeassistant.helpers.intent")

    class IntentResponse:
        def __init__(self, language: str = "ja") -> None:
            self.language = language
            self.speech: dict[str, dict[str, str]] = {}

        def async_set_speech(self, speech: str) -> None:
            self.speech = {"plain": {"speech": speech}}

    intent_mod.IntentResponse = IntentResponse
    sys.modules["homeassistant.helpers.intent"] = intent_mod

    # selector
    selector = types.ModuleType("homeassistant.helpers.selector")

    class TextSelectorType(StrEnum):
        TEXT = "text"
        PASSWORD = "password"
        URL = "url"

    class NumberSelectorMode(StrEnum):
        BOX = "box"
        SLIDER = "slider"

    @dataclass
    class TextSelectorConfig:
        type: TextSelectorType = TextSelectorType.TEXT
        multiline: bool = False

    class TextSelector:
        def __init__(self, config: TextSelectorConfig | None = None) -> None:
            self.config = config or TextSelectorConfig()

        def __call__(self, value: Any) -> Any:
            return value

    @dataclass
    class NumberSelectorConfig:
        min: float | None = None
        max: float | None = None
        step: float | None = None
        mode: NumberSelectorMode = NumberSelectorMode.BOX
        unit_of_measurement: str | None = None

    class NumberSelector:
        def __init__(self, config: NumberSelectorConfig | None = None) -> None:
            self.config = config or NumberSelectorConfig()

        def __call__(self, value: Any) -> Any:
            return value

    selector.TextSelectorType = TextSelectorType
    selector.TextSelectorConfig = TextSelectorConfig
    selector.TextSelector = TextSelector
    selector.NumberSelectorMode = NumberSelectorMode
    selector.NumberSelectorConfig = NumberSelectorConfig
    selector.NumberSelector = NumberSelector
    sys.modules["homeassistant.helpers.selector"] = selector

    helpers.aiohttp_client = aiohttp_client
    helpers.entity_platform = ep
    helpers.issue_registry = ir
    helpers.intent = intent_mod
    helpers.selector = selector

    # --- homeassistant.components.conversation ---
    components = types.ModuleType("homeassistant.components")
    sys.modules["homeassistant.components"] = components

    conv = types.ModuleType("homeassistant.components.conversation")

    class ConversationEntityFeature(IntFlag):
        CONTROL = 1

    @dataclass
    class ConversationInput:
        text: str
        language: str = "ja"
        conversation_id: str | None = "conv_1"
        device_id: str | None = None
        satellite_id: str | None = None
        agent_id: str = "conversation.hermes_assist"
        extra_system_prompt: str | None = None

    @dataclass
    class ConversationResult:
        response: IntentResponse
        conversation_id: str | None = None
        continue_conversation: bool = False

    @dataclass(frozen=True)
    class UserContent:
        content: str
        role: str = "user"

    @dataclass(frozen=True)
    class AssistantContent:
        agent_id: str
        content: str | None = None
        role: str = "assistant"

    class ChatLog:
        """Mirrors HA 2026.12.3 ChatLog role-splitting & continue_conversation rules."""

        def __init__(self, conversation_id: str = "conv_1") -> None:
            self.conversation_id = conversation_id
            self.content: list[Any] = [UserContent(content="")]
            self.recorded_deltas: list[dict[str, Any]] = []

        @property
        def continue_conversation(self) -> bool:
            if not self.content:
                return False
            last = self.content[-1]
            return (
                getattr(last, "role", None) == "assistant"
                and last.content is not None
                and last.content.strip().endswith(("?", ";", "？", "؟"))
            )

        def async_add_assistant_content_without_tools(
            self, content: AssistantContent
        ) -> None:
            self.content.append(content)

        async def async_add_delta_content_stream(
            self,
            agent_id: str,
            stream: AsyncIterable[dict[str, Any]],
        ) -> AsyncGenerator[AssistantContent]:
            current_content: str | None = None
            async for delta in stream:
                self.recorded_deltas.append(dict(delta))
                if "role" not in delta:
                    if delta.get("content") is not None:
                        current_content = (current_content or "") + delta["content"]
                    continue
                if current_content is not None:
                    msg = AssistantContent(agent_id=agent_id, content=current_content)
                    self.content.append(msg)
                    yield msg
                    current_content = None
                if delta["role"] == "assistant":
                    current_content = delta.get("content")
                else:
                    raise ValueError(f"Unexpected role: {delta['role']}")

            if current_content is not None:
                msg = AssistantContent(agent_id=agent_id, content=current_content)
                self.content.append(msg)
                yield msg

    def async_get_result_from_chat_log(
        user_input: ConversationInput, chat_log: ChatLog
    ) -> ConversationResult:
        last = chat_log.content[-1]
        if not isinstance(last, AssistantContent):
            raise RuntimeError("Last content in chat log is not AssistantContent")
        resp = IntentResponse(language=user_input.language)
        resp.async_set_speech(last.content or "")
        return ConversationResult(
            response=resp,
            conversation_id=chat_log.conversation_id,
            continue_conversation=chat_log.continue_conversation,
        )

    class ConversationEntity:
        _attr_supported_features = ConversationEntityFeature(0)
        _attr_supports_streaming = False
        entity_id: str = "conversation.hermes_assist"
        hass: HomeAssistant = HomeAssistant()

        @property
        def supports_streaming(self) -> bool:
            return self._attr_supports_streaming

        @property
        def supported_features(self) -> ConversationEntityFeature:
            return self._attr_supported_features

    conv.ConversationEntity = ConversationEntity
    conv.ConversationEntityFeature = ConversationEntityFeature
    conv.ConversationInput = ConversationInput
    conv.ConversationResult = ConversationResult
    conv.AssistantContent = AssistantContent
    conv.AssistantContentDeltaDict = dict[str, Any]
    conv.ChatLog = ChatLog
    conv.async_get_result_from_chat_log = async_get_result_from_chat_log

    components.conversation = conv
    sys.modules["homeassistant.components.conversation"] = conv


_install_ha_stubs()
