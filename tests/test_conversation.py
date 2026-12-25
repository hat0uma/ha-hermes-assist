"""Unit tests for HermesAssistConversationEntity."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.hermes_assist import HermesAssistRuntimeData
from custom_components.hermes_assist.api import (
    HermesAuthError,
    HermesConnectionError,
    HermesRateLimitError,
    HermesSessionNotFoundError,
    HermesTimeoutError,
    HermesUpstreamAuthError,
    StreamResult,
)
from custom_components.hermes_assist.const import (
    CONF_IDLE_TIMEOUT_MINUTES,
    CONF_SESSION_KEY,
    DOMAIN,
    ISSUE_RATE_LIMIT,
    ISSUE_UPSTREAM_AUTH,
    MSG_AUTH_ERROR,
    MSG_CANNOT_CONNECT,
    MSG_EMPTY_RESPONSE,
    MSG_RATE_LIMIT,
    MSG_RESET_DONE,
    MSG_STREAM_INTERRUPTED,
    MSG_TIMEOUT,
    MSG_UPSTREAM_AUTH_ERROR,
)
from custom_components.hermes_assist.conversation import HermesAssistConversationEntity


class FakeHermesClient:
    """Programmable fake HermesAPIClient."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def async_stream_response(
        self,
        *,
        text: str,
        conversation: str,
        instructions: str,
        timeout: int,
        result_out: StreamResult | None = None,
    ) -> AsyncGenerator[str]:
        self.calls.append(
            {
                "text": text,
                "conversation": conversation,
                "instructions": instructions,
                "timeout": timeout,
            }
        )
        async for chunk in self._handler(
            text=text,
            conversation=conversation,
            result_out=result_out,
            call_index=len(self.calls) - 1,
        ):
            yield chunk


def _make_entity(
    handler: Any, *, options: dict[str, Any] | None = None
) -> tuple[HermesAssistConversationEntity, ConfigEntry, FakeHermesClient]:
    client = FakeHermesClient(handler)
    entry = ConfigEntry(
        entry_id="test_entry",
        data={"url": "http://192.0.2.50:8642", "api_key": "secret"},
        options=options or {},
    )
    entry.runtime_data = HermesAssistRuntimeData(client=client)  # type: ignore[arg-type]
    entity = HermesAssistConversationEntity(entry)
    entity.hass = HomeAssistant()
    entity.entity_id = "conversation.hermes_assist"
    return entity, entry, client


@pytest.mark.asyncio
async def test_entity_capabilities_and_streaming_role_rule() -> None:
    async def handler(*, result_out: StreamResult | None, **_kw: Any) -> AsyncGenerator[str]:
        yield "明日は晴れです。"
        yield "傘はいりますか？"
        if result_out is not None:
            result_out.response_id = "resp_1"
            result_out.input_tokens = 1000
            result_out.output_tokens = 40
            result_out.total_tokens = 1040

    entity, entry, _ = _make_entity(handler)
    assert entity.supported_languages == "*"
    assert entity.supports_streaming is True
    assert entity.supported_features == conversation.ConversationEntityFeature(0)

    chat_log = conversation.ChatLog("c1")
    result = await entity._async_handle_message(
        conversation.ConversationInput(text="天気は？", device_id="sat_living"),
        chat_log,
    )

    assert chat_log.recorded_deltas == [
        {"role": "assistant", "content": "明日は晴れです。"},
        {"content": "傘はいりますか？"},
    ]
    assert result.response.speech["plain"]["speech"] == "明日は晴れです。傘はいりますか？"
    assert result.continue_conversation is True
    assert entry.runtime_data.usage.total_requests == 1
    assert entry.runtime_data.usage.total_input_tokens == 1000


@pytest.mark.asyncio
async def test_english_sentences_join_with_space() -> None:
    async def handler(**_kw: Any) -> AsyncGenerator[str]:
        yield "Hello world. How are you?"

    entity, _, _ = _make_entity(handler)
    chat_log = conversation.ChatLog("c1")
    result = await entity._async_handle_message(
        conversation.ConversationInput(text="hi"), chat_log
    )
    assert result.response.speech["plain"]["speech"] == "Hello world. How are you?"


@pytest.mark.asyncio
async def test_reset_phrase_exact_match_and_no_false_positive() -> None:
    async def handler(**_kw: Any) -> AsyncGenerator[str]:
        yield "了解しました。"

    entity, _, client = _make_entity(handler)

    # Normal utterance containing "最初から" must NOT trigger reset
    res1 = await entity._async_handle_message(
        conversation.ConversationInput(
            text="最初からやり直す方法は？", device_id="sat1"
        ),
        conversation.ChatLog("c1"),
    )
    assert len(client.calls) == 1
    assert client.calls[0]["conversation"] == "ha-assist:sat1:g0"
    assert res1.response.speech["plain"]["speech"] == "了解しました。"

    # Exact reset phrase does NOT call Hermes and advances generation
    res_reset = await entity._async_handle_message(
        conversation.ConversationInput(text="最初から。", device_id="sat1"),
        conversation.ChatLog("c2"),
    )
    assert len(client.calls) == 1
    assert res_reset.response.speech["plain"]["speech"] == MSG_RESET_DONE

    # Next turn uses g1
    await entity._async_handle_message(
        conversation.ConversationInput(text="こんにちは", device_id="sat1"),
        conversation.ChatLog("c3"),
    )
    assert len(client.calls) == 2
    assert client.calls[1]["conversation"] == "ha-assist:sat1:g1"


@pytest.mark.asyncio
async def test_idle_timeout_resets_session() -> None:
    async def handler(**_kw: Any) -> AsyncGenerator[str]:
        yield "はい。"

    entity, _, client = _make_entity(
        handler, options={CONF_IDLE_TIMEOUT_MINUTES: 20, CONF_SESSION_KEY: "home"}
    )

    with patch(
        "custom_components.hermes_assist.conversation.time.monotonic",
        side_effect=[100.0, 100.0, 200.0, 200.0, 1500.0, 1500.0],
    ):
        await entity._async_handle_message(
            conversation.ConversationInput(text="1回目", device_id="d1"),
            conversation.ChatLog("c1"),
        )
        await entity._async_handle_message(
            conversation.ConversationInput(text="2回目", device_id="d1"),
            conversation.ChatLog("c2"),
        )
        await entity._async_handle_message(
            conversation.ConversationInput(text="3回目", device_id="d1"),
            conversation.ChatLog("c3"),
        )

    assert [c["conversation"] for c in client.calls] == [
        "home:d1:g0",
        "home:d1:g0",
        "home:d1:g1",
    ]


@pytest.mark.asyncio
async def test_same_device_serialized_and_different_devices_parallel() -> None:
    events: list[str] = []
    started_both = asyncio.Event()
    active_diff = 0

    async def handler(*, text: str, **_kw: Any) -> AsyncGenerator[str]:
        nonlocal active_diff
        events.append(f"start:{text}")
        if text.startswith("diff"):
            active_diff += 1
            if active_diff == 2:
                started_both.set()
            await asyncio.wait_for(started_both.wait(), timeout=1.0)
        else:
            await asyncio.sleep(0.03)
        events.append(f"end:{text}")
        yield f"{text}完了。"

    entity, _, _ = _make_entity(handler)

    # Same device -> strictly serialized
    await asyncio.gather(
        entity._async_handle_message(
            conversation.ConversationInput(text="same1", device_id="sat1"),
            conversation.ChatLog("c1"),
        ),
        entity._async_handle_message(
            conversation.ConversationInput(text="same2", device_id="sat1"),
            conversation.ChatLog("c2"),
        ),
    )
    assert events.index("end:same1") < events.index("start:same2") or events.index(
        "end:same2"
    ) < events.index("start:same1")

    # Different devices -> run concurrently (both reach started_both before finishing)
    await asyncio.gather(
        entity._async_handle_message(
            conversation.ConversationInput(text="diff1", device_id="sat_a"),
            conversation.ChatLog("c3"),
        ),
        entity._async_handle_message(
            conversation.ConversationInput(text="diff2", device_id="sat_b"),
            conversation.ChatLog("c4"),
        ),
    )
    assert started_both.is_set()


@pytest.mark.asyncio
async def test_session_404_retries_once_with_fresh_generation() -> None:
    async def handler(*, call_index: int, **_kw: Any) -> AsyncGenerator[str]:
        if call_index == 0:
            raise HermesSessionNotFoundError("not found")
        yield "復旧しました。"

    entity, _, client = _make_entity(handler)
    res = await entity._async_handle_message(
        conversation.ConversationInput(text="テスト", device_id="d1"),
        conversation.ChatLog("c1"),
    )
    assert res.response.speech["plain"]["speech"] == "復旧しました。"
    assert [c["conversation"] for c in client.calls] == ["ha-assist:d1:g0", "ha-assist:d1:g1"]


@pytest.mark.asyncio
async def test_error_handling_reauth_and_repair_issues_lifecycle() -> None:
    mode = "auth"

    async def handler(**_kw: Any) -> AsyncGenerator[str]:
        if mode == "auth":
            raise HermesAuthError("401")
        if mode == "upstream_auth":
            raise HermesUpstreamAuthError("Provider authentication failed")
        if mode == "rate_limit":
            raise HermesRateLimitError("Provider rate-limited")
        if mode == "timeout":
            raise HermesTimeoutError("timeout")
        if mode == "connect":
            raise HermesConnectionError("down")
        if mode == "partial":
            yield "最初の文です。"
            raise HermesConnectionError("dropped")
        if mode == "empty":
            yield "```python\nx = 1\n```"
            return
        yield "正常です。"

    entity, entry, _ = _make_entity(handler)

    # 1. Gateway 401 -> reauth flow
    r = await entity._async_handle_message(
        conversation.ConversationInput(text="a"), conversation.ChatLog("c1")
    )
    assert r.response.speech["plain"]["speech"] == MSG_AUTH_ERROR
    assert entry.reauth_started is True

    # 2. Upstream auth failure -> ERROR repair issue
    mode = "upstream_auth"
    r = await entity._async_handle_message(
        conversation.ConversationInput(text="a"), conversation.ChatLog("c2")
    )
    assert r.response.speech["plain"]["speech"] == MSG_UPSTREAM_AUTH_ERROR
    assert (DOMAIN, ISSUE_UPSTREAM_AUTH) in entity.hass.issues
    assert entity.hass.issues[(DOMAIN, ISSUE_UPSTREAM_AUTH)]["severity"] == ir.IssueSeverity.ERROR

    # 3. Rate limit -> WARNING repair issue
    mode = "rate_limit"
    r = await entity._async_handle_message(
        conversation.ConversationInput(text="a"), conversation.ChatLog("c3")
    )
    assert r.response.speech["plain"]["speech"] == MSG_RATE_LIMIT
    assert (DOMAIN, ISSUE_RATE_LIMIT) in entity.hass.issues
    assert entity.hass.issues[(DOMAIN, ISSUE_RATE_LIMIT)]["severity"] == ir.IssueSeverity.WARNING

    # 4. Success clears both upstream repair issues
    mode = "ok"
    r = await entity._async_handle_message(
        conversation.ConversationInput(text="a"), conversation.ChatLog("c4")
    )
    assert r.response.speech["plain"]["speech"] == "正常です。"
    assert (DOMAIN, ISSUE_UPSTREAM_AUTH) not in entity.hass.issues
    assert (DOMAIN, ISSUE_RATE_LIMIT) not in entity.hass.issues

    # 5. Timeout / connect / mid-stream / code-only empty
    for m, expected in (
        ("timeout", MSG_TIMEOUT),
        ("connect", MSG_CANNOT_CONNECT),
        ("partial", f"最初の文です。{MSG_STREAM_INTERRUPTED}"),
        ("empty", MSG_EMPTY_RESPONSE),
    ):
        mode = m
        r = await entity._async_handle_message(
            conversation.ConversationInput(text="a"), conversation.ChatLog(f"c_{m}")
        )
        assert r.response.speech["plain"]["speech"] == expected


@pytest.mark.asyncio
async def test_cancellation_propagates_and_releases_lock() -> None:
    async def handler(*, text: str, **_kw: Any) -> AsyncGenerator[str]:
        if text == "cancel_me":
            raise asyncio.CancelledError
        yield "次の会話は成功。"

    entity, _, _ = _make_entity(handler)

    with pytest.raises(asyncio.CancelledError):
        await entity._async_handle_message(
            conversation.ConversationInput(text="cancel_me", device_id="d1"),
            conversation.ChatLog("c1"),
        )

    res = await entity._async_handle_message(
        conversation.ConversationInput(text="ok", device_id="d1"),
        conversation.ChatLog("c2"),
    )
    assert res.response.speech["plain"]["speech"] == "次の会話は成功。"
