"""Unit tests for HermesAPIClient HTTP and SSE handling."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any, Self

import aiohttp
import pytest

from custom_components.hermes_assist.api import (
    HermesAPIClient,
    HermesAPIError,
    HermesAuthError,
    HermesConnectionError,
    HermesRateLimitError,
    HermesSessionNotFoundError,
    HermesTimeoutError,
    HermesUpstreamAuthError,
    StreamResult,
    normalize_url,
)


class FakeStreamReader:
    """Async byte-chunk stream simulating aiohttp.StreamReader.iter_any."""

    def __init__(
        self, chunks: list[bytes], *, cancel_after: int | None = None
    ) -> None:
        self._chunks = chunks
        self._cancel_after = cancel_after

    async def iter_any(self) -> AsyncIterator[bytes]:
        for idx, chunk in enumerate(self._chunks):
            if self._cancel_after is not None and idx == self._cancel_after:
                raise asyncio.CancelledError
            yield chunk


class FakeResponse:
    """Async context manager simulating aiohttp.ClientResponse."""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        text_body: str = "",
        sse_chunks: list[bytes] | None = None,
        cancel_after: int | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {"Content-Type": "text/event-stream"}
        self._json_body = json_body
        self._text_body = text_body
        self.content = FakeStreamReader(sse_chunks or [], cancel_after=cancel_after)
        self.closed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.closed = True

    async def json(self, content_type: Any = None) -> Any:
        return self._json_body

    async def text(self) -> str:
        return self._text_body


class FakeSession:
    """Minimal aiohttp.ClientSession mock recording calls."""

    def __init__(
        self,
        *,
        get_resp: FakeResponse | Exception | None = None,
        post_resp: FakeResponse | Exception | None = None,
    ) -> None:
        self._get_resp = get_resp
        self._post_resp = post_resp
        self.last_get: dict[str, Any] | None = None
        self.last_post: dict[str, Any] | None = None

    def get(self, url: str, **kwargs: Any) -> Any:
        self.last_get = {"url": url, **kwargs}
        if isinstance(self._get_resp, Exception):
            raise self._get_resp
        return self._get_resp

    def post(self, url: str, **kwargs: Any) -> Any:
        self.last_post = {"url": url, **kwargs}
        if isinstance(self._post_resp, Exception):
            raise self._post_resp
        return self._post_resp


def _sse_bytes(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode()


def test_normalize_url() -> None:
    assert normalize_url(" HTTP://192.0.2.50:8642/ ") == "http://192.0.2.50:8642"
    assert normalize_url("https://Hermes.Local/api/") == "https://hermes.local/api"
    with pytest.raises(ValueError):
        normalize_url("ftp://192.0.2.50:8642")
    with pytest.raises(ValueError):
        normalize_url("http://")


@pytest.mark.asyncio
async def test_validate_connection_success_and_headers() -> None:
    resp = FakeResponse(
        status=200,
        headers={"Content-Type": "application/json"},
        json_body={"object": "list", "data": [{"id": "hermes-agent"}]},
    )
    session = FakeSession(get_resp=resp)
    client = HermesAPIClient(session, "http://192.0.2.50:8642/", "secret-key")
    models = await client.async_validate_connection()
    assert models == ["hermes-agent"]
    assert session.last_get is not None
    assert session.last_get["url"] == "http://192.0.2.50:8642/v1/models"
    assert session.last_get["allow_redirects"] is False
    assert session.last_get["headers"]["Authorization"] == "Bearer secret-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_validate_connection_auth_error(status: int) -> None:
    session = FakeSession(get_resp=FakeResponse(status=status))
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "bad")
    with pytest.raises(HermesAuthError):
        await client.async_validate_connection()


@pytest.mark.asyncio
async def test_validate_connection_timeout_or_500() -> None:
    session = FakeSession(get_resp=TimeoutError())
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
    with pytest.raises(HermesConnectionError):
        await client.async_validate_connection()

    session500 = FakeSession(get_resp=FakeResponse(status=500))
    client500 = HermesAPIClient(session500, "http://192.0.2.50:8642", "k")
    with pytest.raises(HermesConnectionError):
        await client500.async_validate_connection()


@pytest.mark.asyncio
async def test_stream_response_utf8_chunk_split_and_large_line() -> None:
    # Include >64KB tool payload in an ignored event + split multi-byte Japanese delta bytes
    huge_payload = {"type": "response.output_item.done", "item": {"blob": "x" * 80000}}
    raw_stream = (
        b": keepalive\n\n"
        + _sse_bytes("response.created", {"type": "response.created", "response": {"id": "resp_1"}})
        + _sse_bytes("response.output_item.done", huge_payload)
        + _sse_bytes("hermes.status", {"kind": "wait", "text": "waiting"})
        + _sse_bytes("response.output_text.delta", {"delta": "こんにちは。"})
        + _sse_bytes("response.output_text.delta", {"delta": "元気ですか？"})
        + _sse_bytes(
            "response.completed",
            {
                "response": {
                    "id": "resp_1",
                    "status": "completed",
                    "usage": {
                        "input_tokens": 1000,
                        "output_tokens": 50,
                        "total_tokens": 1050,
                    },
                }
            },
        )
    )
    # Slice into small chunks that deliberately cut across multi-byte UTF-8 sequences
    chunks = [raw_stream[i : i + 7] for i in range(0, len(raw_stream), 7)]
    resp = FakeResponse(status=200, sse_chunks=chunks)
    session = FakeSession(post_resp=resp)
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "secret-key")
    meta = StreamResult()

    got = [
        delta
        async for delta in client.async_stream_response(
            text="おはよう",
            conversation="ha-assist:dev1:g0",
            instructions="簡潔に",
            timeout=60,
            result_out=meta,
        )
    ]

    assert got == ["こんにちは。", "元気ですか？"]
    assert meta.response_id == "resp_1"
    assert meta.input_tokens == 1000
    assert meta.output_tokens == 50
    assert meta.total_tokens == 1050
    assert session.last_post is not None
    assert session.last_post["allow_redirects"] is False
    assert session.last_post["json"] == {
        "model": "hermes-agent",
        "input": "おはよう",
        "instructions": "簡潔に",
        "stream": True,
        "store": True,
        "conversation": "ha-assist:dev1:g0",
    }
    assert "X-Hermes-Session-Id" not in session.last_post["headers"]
    assert "X-Hermes-Session-Key" not in session.last_post["headers"]


@pytest.mark.asyncio
async def test_stream_zero_token_provider_auth_error_suppressed() -> None:
    chunks = [
        _sse_bytes(
            "response.output_text.delta",
            {"delta": "Provider authentication failed: OAuth token expired"},
        ),
        _sse_bytes(
            "response.completed",
            {
                "response": {
                    "id": "resp_auth",
                    "status": "completed",
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                }
            },
        ),
    ]
    session = FakeSession(post_resp=FakeResponse(status=200, sse_chunks=chunks))
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
    emitted: list[str] = []

    with pytest.raises(HermesUpstreamAuthError):
        async for d in client.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            emitted.append(d)

    # Raw English provider error must NOT have been yielded to TTS
    assert emitted == []


@pytest.mark.asyncio
async def test_stream_zero_token_rate_limit_suppressed() -> None:
    chunks = [
        _sse_bytes(
            "response.output_text.delta",
            {"delta": "Provider rate-limited: HTTP 429 quota exceeded"},
        ),
        _sse_bytes(
            "response.completed",
            {
                "response": {
                    "id": "resp_rl",
                    "status": "completed",
                    "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                }
            },
        ),
    ]
    session = FakeSession(post_resp=FakeResponse(status=200, sse_chunks=chunks))
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
    emitted: list[str] = []

    with pytest.raises(HermesRateLimitError):
        async for d in client.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            emitted.append(d)

    assert emitted == []


@pytest.mark.asyncio
async def test_stream_response_failed_events() -> None:
    chunks = [
        _sse_bytes(
            "response.failed",
            {"response": {"error": {"message": "upstream 401 unauthorized"}}},
        )
    ]
    session = FakeSession(post_resp=FakeResponse(status=200, sse_chunks=chunks))
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
    with pytest.raises(HermesUpstreamAuthError):
        async for _ in client.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            pass


@pytest.mark.asyncio
async def test_non_streaming_json_fallback() -> None:
    resp = FakeResponse(
        status=200,
        headers={"Content-Type": "application/json"},
        json_body={
            "id": "resp_json",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "thinking"}],
                },
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "最終回答です。"}],
                },
            ],
            "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        },
    )
    session = FakeSession(post_resp=resp)
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
    meta = StreamResult()
    got = [
        d
        async for d in client.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30, result_out=meta
        )
    ]
    assert got == ["最終回答です。"]
    assert meta.total_tokens == 110


@pytest.mark.asyncio
async def test_http_status_and_network_exceptions() -> None:
    for status, exc_cls in (
        (401, HermesAuthError),
        (404, HermesSessionNotFoundError),
        (429, HermesRateLimitError),
        (500, HermesAPIError),
    ):
        session = FakeSession(post_resp=FakeResponse(status=status, text_body="boom"))
        client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")
        with pytest.raises(exc_cls):
            async for _ in client.async_stream_response(
                text="hi", conversation="c", instructions="", timeout=30
            ):
                pass

    session_to = FakeSession(post_resp=TimeoutError())
    client_to = HermesAPIClient(session_to, "http://192.0.2.50:8642", "k")
    with pytest.raises(HermesTimeoutError):
        async for _ in client_to.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            pass

    session_ce = FakeSession(post_resp=aiohttp.ClientConnectionError("down"))
    client_ce = HermesAPIClient(session_ce, "http://192.0.2.50:8642", "k")
    with pytest.raises(HermesConnectionError):
        async for _ in client_ce.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            pass


@pytest.mark.asyncio
async def test_cancelled_error_closes_connection_and_propagates() -> None:
    resp = FakeResponse(
        status=200,
        sse_chunks=[
            _sse_bytes("response.output_text.delta", {"delta": "途中まで。"}),
            _sse_bytes("response.output_text.delta", {"delta": "来ない"}),
        ],
        cancel_after=1,
    )
    session = FakeSession(post_resp=resp)
    client = HermesAPIClient(session, "http://192.0.2.50:8642", "k")

    with pytest.raises(asyncio.CancelledError):
        async for _ in client.async_stream_response(
            text="hi", conversation="c", instructions="", timeout=30
        ):
            pass

    assert resp.closed is True
