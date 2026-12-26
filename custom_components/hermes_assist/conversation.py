"""Conversation platform for Hermes Assist."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator
from typing import Any, Literal, override

from homeassistant.components import conversation
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HermesAssistConfigEntry, SessionState
from .api import (
    ControlRequestEvent,
    FillerEvent,
    HermesAuthError,
    HermesConnectionError,
    HermesError,
    HermesRateLimitError,
    HermesSessionNotFoundError,
    HermesTimeoutError,
    HermesUpstreamAuthError,
    JobDelegatedEvent,
    StreamResult,
    TextDeltaEvent,
)
from .const import (
    CONF_IDLE_TIMEOUT_MINUTES,
    CONF_PROMPT,
    CONF_SESSION_KEY,
    CONF_TIMEOUT,
    DEFAULT_IDLE_TIMEOUT_MINUTES,
    DEFAULT_NAME,
    DEFAULT_PROMPT,
    DEFAULT_SESSION_KEY,
    DEFAULT_TIMEOUT,
    DOMAIN,
    ISSUE_RATE_LIMIT,
    ISSUE_UPSTREAM_AUTH,
    MSG_AUTH_ERROR,
    MSG_CANNOT_CONNECT,
    MSG_EMPTY_RESPONSE,
    MSG_GENERIC_ERROR,
    MSG_RATE_LIMIT,
    MSG_RESET_DONE,
    MSG_STREAM_INTERRUPTED,
    MSG_TIMEOUT,
    MSG_UPSTREAM_AUTH_ERROR,
    RESET_PHRASES,
)
from .ha_control import collect_ha_context
from .text_processing import SentenceStreamProcessor, normalize_reset_input

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: HermesAssistConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Hermes Assist conversation entity."""
    async_add_entities([HermesAssistConversationEntity(config_entry)])


class HermesAssistConversationEntity(conversation.ConversationEntity):
    """Hermes Agent conversation entity with Japanese sentence streaming."""

    _attr_supported_features = conversation.ConversationEntityFeature(0)
    _attr_supports_streaming = True

    def __init__(self, entry: HermesAssistConfigEntry) -> None:
        """Initialize the conversation entity."""
        self._entry = entry
        self._attr_unique_id = entry.entry_id
        self._attr_name = DEFAULT_NAME

    @property
    @override
    def supported_languages(self) -> Literal["*"]:
        """Return supported languages."""
        return MATCH_ALL

    def _option(self, key: str, default: Any) -> Any:
        return self._entry.options.get(key, default)

    def _get_session(self, device_id: str | None) -> tuple[str, SessionState]:
        raw_key = str(self._option(CONF_SESSION_KEY, DEFAULT_SESSION_KEY)).strip()
        base_key = raw_key or DEFAULT_SESSION_KEY
        bucket = f"{base_key}:{device_id or 'default'}"
        sessions = self._entry.runtime_data.sessions
        state = sessions.get(bucket)
        if state is None:
            state = SessionState()
            sessions[bucket] = state
        return bucket, state

    def _reset_session(self, state: SessionState) -> None:
        state.generation += 1
        state.last_activity = 0.0
        state.turn_count = 0
        state.sent_chat_log_index = 0

    def _create_issue(self, issue_id: str, severity: ir.IssueSeverity) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self._entry.entry_id,
            is_fixable=False,
            severity=severity,
            translation_key=issue_id,
        )

    def _clear_upstream_issues(self) -> None:
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_UPSTREAM_AUTH)
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_RATE_LIMIT)

    def _record_usage(self, result: StreamResult) -> None:
        usage = self._entry.runtime_data.usage
        usage.total_requests += 1
        usage.last_input_tokens = result.input_tokens
        usage.last_output_tokens = result.output_tokens
        usage.total_input_tokens += result.input_tokens
        usage.total_output_tokens += result.output_tokens
        _LOGGER.debug(
            "Hermes response completed (id=%s, in=%d, out=%d, total_in=%d)",
            result.response_id,
            result.input_tokens,
            result.output_tokens,
            usage.total_input_tokens,
        )

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Process a user utterance through Hermes Agent."""
        text = user_input.text.strip()
        if not text:
            chat_log.async_add_assistant_content_without_tools(
                conversation.AssistantContent(agent_id=self.entity_id, content=MSG_EMPTY_RESPONSE)
            )
            return conversation.async_get_result_from_chat_log(user_input, chat_log)

        bucket, state = self._get_session(user_input.device_id)

        if normalize_reset_input(text) in RESET_PHRASES:
            async with state.lock:
                self._reset_session(state)
            chat_log.async_add_assistant_content_without_tools(
                conversation.AssistantContent(agent_id=self.entity_id, content=MSG_RESET_DONE)
            )
            return conversation.async_get_result_from_chat_log(user_input, chat_log)

        async with state.lock:
            idle_minutes = int(
                self._option(CONF_IDLE_TIMEOUT_MINUTES, DEFAULT_IDLE_TIMEOUT_MINUTES)
            )
            now = time.monotonic()
            if (
                idle_minutes > 0
                and state.last_activity > 0
                and (now - state.last_activity) >= idle_minutes * 60
            ):
                _LOGGER.debug("Idle timeout reached for %s; starting new session", bucket)
                self._reset_session(state)

            prompt = str(self._option(CONF_PROMPT, DEFAULT_PROMPT))
            timeout = int(self._option(CONF_TIMEOUT, DEFAULT_TIMEOUT))
            result_meta = StreamResult()
            succeeded = False

            async def _delta_stream() -> AsyncGenerator[dict[str, Any]]:
                nonlocal succeeded
                emitted_any = False
                need_assistant_role = True
                emitted_in_current_msg = False
                last_chunk = ""

                def _make_delta(chunk: str) -> dict[str, Any]:
                    nonlocal emitted_any, need_assistant_role, emitted_in_current_msg, last_chunk
                    emitted_any = True
                    if need_assistant_role:
                        need_assistant_role = False
                        emitted_in_current_msg = True
                        last_chunk = chunk
                        return {"role": "assistant", "content": chunk}
                    sep = (
                        " "
                        if last_chunk and chunk and last_chunk[-1].isascii() and chunk[0].isascii()
                        else ""
                    )
                    emitted_in_current_msg = True
                    last_chunk = chunk
                    return {"content": f"{sep}{chunk}"}

                for attempt in range(2):
                    conv_id = f"{bucket}:g{state.generation}"
                    processor = SentenceStreamProcessor()
                    client = self._entry.runtime_data.client
                    try:
                        if hasattr(client, "async_stream_events"):
                            ha_context = collect_ha_context(
                                self.hass,
                                device_id=user_input.device_id,
                                satellite_id=getattr(user_input, "satellite_id", None),
                                chat_log=chat_log,
                                already_sent_turns=state.sent_chat_log_index,
                            )
                            async for ev in client.async_stream_events(
                                text=text,
                                conversation=conv_id,
                                instructions=prompt,
                                timeout=timeout,
                                result_out=result_meta,
                                ha_context=ha_context,
                            ):
                                if isinstance(ev, TextDeltaEvent):
                                    for sentence in processor.feed(ev.delta):
                                        yield _make_delta(sentence)
                                elif isinstance(ev, FillerEvent):
                                    for sentence in processor.flush():
                                        yield _make_delta(sentence)
                                    yield _make_delta(ev.text)
                                    # Official HA 2026.12.3 external tool_calls delta to flush TTS
                                    yield {
                                        "tool_calls": [
                                            llm.ToolInput(
                                                id=ev.call_id,
                                                tool_name=ev.tool_name,
                                                tool_args={},
                                                external=True,
                                            )
                                        ]
                                    }
                                    tool_result_delta: dict[str, Any] = {
                                        "role": "tool_result",
                                        "agent_id": self.entity_id,
                                        "tool_call_id": ev.call_id,
                                        "tool_name": ev.tool_name,
                                    }
                                    tool_res_cls = getattr(llm, "ToolResult", None)
                                    if callable(tool_res_cls):
                                        tool_result_delta["result"] = tool_res_cls(
                                            data={"status": "completed"}
                                        )
                                    else:
                                        tool_result_delta["tool_result"] = {"status": "completed"}
                                    yield tool_result_delta
                                    processor = SentenceStreamProcessor()
                                    need_assistant_role = True
                                    emitted_in_current_msg = False
                                    last_chunk = ""
                                elif isinstance(ev, ControlRequestEvent):
                                    executor = self._entry.runtime_data.control_executor
                                    ctrl_results = await executor.async_execute(
                                        self.hass,
                                        request_id=ev.request_id,
                                        actions=ev.actions,
                                    )
                                    await client.async_submit_control_results(
                                        request_id=ev.request_id,
                                        results=ctrl_results,
                                    )
                                elif isinstance(ev, JobDelegatedEvent):
                                    watcher = self._entry.runtime_data.job_watcher
                                    if watcher is not None:
                                        watcher.notify_job_delegated()
                        else:
                            async for raw_delta in client.async_stream_response(
                                text=text,
                                conversation=conv_id,
                                instructions=prompt,
                                timeout=timeout,
                                result_out=result_meta,
                            ):
                                for sentence in processor.feed(raw_delta):
                                    yield _make_delta(sentence)

                        for sentence in processor.flush():
                            yield _make_delta(sentence)
                        if not emitted_in_current_msg:
                            yield _make_delta(MSG_EMPTY_RESPONSE)
                        succeeded = True
                        return
                    except asyncio.CancelledError:
                        raise
                    except HermesSessionNotFoundError:
                        if attempt == 0 and not emitted_any:
                            _LOGGER.warning(
                                "Hermes session %s not found; retrying with fresh session",
                                conv_id,
                            )
                            self._reset_session(state)
                            continue
                        yield _make_delta(
                            MSG_STREAM_INTERRUPTED if emitted_any else MSG_GENERIC_ERROR
                        )
                        return
                    except HermesAuthError:
                        _LOGGER.error("Hermes gateway authentication failed; starting reauth flow")
                        self._entry.async_start_reauth(self.hass)
                        yield _make_delta(MSG_STREAM_INTERRUPTED if emitted_any else MSG_AUTH_ERROR)
                        return
                    except HermesUpstreamAuthError as err:
                        _LOGGER.error("Hermes upstream LLM auth failed: %s", err)
                        self._create_issue(ISSUE_UPSTREAM_AUTH, ir.IssueSeverity.ERROR)
                        yield _make_delta(
                            MSG_STREAM_INTERRUPTED if emitted_any else MSG_UPSTREAM_AUTH_ERROR
                        )
                        return
                    except HermesRateLimitError as err:
                        _LOGGER.warning("Hermes upstream rate limit reached: %s", err)
                        self._create_issue(ISSUE_RATE_LIMIT, ir.IssueSeverity.WARNING)
                        yield _make_delta(MSG_STREAM_INTERRUPTED if emitted_any else MSG_RATE_LIMIT)
                        return
                    except HermesTimeoutError:
                        _LOGGER.warning("Hermes request timed out after %ss", timeout)
                        yield _make_delta(MSG_STREAM_INTERRUPTED if emitted_any else MSG_TIMEOUT)
                        return
                    except HermesConnectionError as err:
                        _LOGGER.warning("Failed to connect to Hermes: %s", err)
                        yield _make_delta(
                            MSG_STREAM_INTERRUPTED if emitted_any else MSG_CANNOT_CONNECT
                        )
                        return
                    except (HermesError, Exception) as err:
                        _LOGGER.warning(
                            "Hermes request failed (%s): %s",
                            type(err).__name__,
                            err,
                        )
                        yield _make_delta(
                            MSG_STREAM_INTERRUPTED if emitted_any else MSG_GENERIC_ERROR
                        )
                        return

            async for _ in chat_log.async_add_delta_content_stream(self.entity_id, _delta_stream()):
                pass

            if succeeded:
                state.last_activity = time.monotonic()
                state.turn_count += 1
                state.sent_chat_log_index = len(getattr(chat_log, "content", []))
                self._record_usage(result_meta)
                self._clear_upstream_issues()

        return conversation.async_get_result_from_chat_log(user_input, chat_log)
