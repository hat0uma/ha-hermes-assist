"""Async HTTP/SSE client for Hermes Agent API server."""

from __future__ import annotations

import codecs
import json
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from .const import CONNECT_TIMEOUT, DEFAULT_MODEL

_LOGGER = logging.getLogger(__name__)

_UPSTREAM_AUTH_RE = re.compile(
    r"(provider\s+authentication\s+failed|incorrect\s+api\s+key|invalid\s+api\s+key"
    r"|invalid_grant|token\s+expired|oauth|(?<![\d:,.])401(?!\d))",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"(provider\s+rate-limited|rate\s+limit|rate-limited|\b429\b|quota|usage\s+limit)",
    re.IGNORECASE,
)
_PROVIDER_ERR_PREFIXES = (
    "Provider authentication failed",
    "Provider rate-limited",
)


class HermesError(Exception):
    """Base exception for Hermes API errors."""


class HermesAuthError(HermesError):
    """Gateway API key authentication error (HTTP 401/403)."""


class HermesUpstreamAuthError(HermesError):
    """Upstream LLM provider authentication error inside Hermes."""


class HermesRateLimitError(HermesError):
    """Upstream LLM provider rate-limit or quota exhaustion error."""


class HermesConnectionError(HermesError):
    """Network or unreachable Hermes server error."""


class HermesTimeoutError(HermesError):
    """Request timeout waiting for Hermes."""


class HermesSessionNotFoundError(HermesError):
    """Stored response or conversation reference was not found (HTTP 404)."""


class HermesAPIError(HermesError):
    """Unexpected Hermes API error."""


@dataclass(slots=True)
class StreamResult:
    """Metadata captured from a completed /v1/responses call."""

    response_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    job_delegated: bool = False


@dataclass(frozen=True, slots=True)
class TextDeltaEvent:
    """Incremental assistant speech text delta."""

    delta: str


@dataclass(frozen=True, slots=True)
class FillerEvent:
    """Immediate filler speech + external tool flush event (`hermes_assist.filler`)."""

    text: str
    tool_name: str
    call_id: str


@dataclass(frozen=True, slots=True)
class ControlRequestEvent:
    """Local HA device-control request (`hermes_assist.control_request`)."""

    request_id: str
    actions: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class JobDelegatedEvent:
    """Async background job creation notification (`hermes_assist.job_delegated`)."""

    job_id: str


type StreamEvent = TextDeltaEvent | FillerEvent | ControlRequestEvent | JobDelegatedEvent


def normalize_url(raw_url: str) -> str:
    """Validate and normalize a Hermes server base URL."""
    cleaned = raw_url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError("URL must use http or https and include a host")
    scheme = parts.scheme.lower()
    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def _classify_error_text(message: str) -> HermesError:
    if _RATE_LIMIT_RE.search(message):
        return HermesRateLimitError(message)
    if _UPSTREAM_AUTH_RE.search(message):
        return HermesUpstreamAuthError(message)
    return HermesAPIError(message)


def _extract_output_text(response_obj: dict[str, Any]) -> str:
    """Extract concatenated output_text from a Responses envelope."""
    parts: list[str] = []
    for item in response_obj.get("output") or ():
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        if item.get("phase") == "commentary":
            continue
        for block in item.get("content") or ():
            if isinstance(block, dict) and block.get("type") == "output_text":
                text = block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
    return "".join(parts)


def _record_usage(result_out: StreamResult | None, response_obj: dict[str, Any]) -> int:
    """Copy response id and usage tokens into result_out; return total_tokens."""
    usage = response_obj.get("usage")
    inp = int(usage.get("input_tokens", 0)) if isinstance(usage, dict) else 0
    out = int(usage.get("output_tokens", 0)) if isinstance(usage, dict) else 0
    total = int(usage.get("total_tokens", inp + out)) if isinstance(usage, dict) else 0
    if result_out is not None:
        if isinstance(rid := response_obj.get("id"), str):
            result_out.response_id = rid
        result_out.input_tokens = inp
        result_out.output_tokens = out
        result_out.total_tokens = total
    return total


def _extract_error_message(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"]
        if isinstance(err, str):
            return err
    return fallback


async def _iter_sse_lines(
    content: aiohttp.StreamReader,
) -> AsyncGenerator[str]:
    """Yield decoded lines from an aiohttp StreamReader without line-length limits."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buf = ""
    async for chunk in content.iter_any():
        if not chunk:
            continue
        buf += decoder.decode(chunk)
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            yield line.rstrip("\r")
    buf += decoder.decode(b"", final=True)
    if buf:
        yield buf.rstrip("\r")


class HermesAPIClient:
    """Minimal async client for Hermes Agent /v1/models and /v1/responses."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        api_key: str,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self._base_url = normalize_url(base_url)
        self._api_key = api_key

    @property
    def base_url(self) -> str:
        """Return the normalized base URL."""
        return self._base_url

    def _headers(self, *, accept_sse: bool = False) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        if accept_sse:
            headers["Accept"] = "text/event-stream"
        return headers

    async def async_validate_connection(self) -> list[str]:
        """Validate connectivity and Bearer auth via GET /v1/models."""
        url = f"{self._base_url}/v1/models"
        timeout = aiohttp.ClientTimeout(total=CONNECT_TIMEOUT, sock_connect=CONNECT_TIMEOUT)
        try:
            async with self._session.get(
                url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise HermesAuthError(f"Gateway authentication failed ({resp.status})")
                if resp.status != 200:
                    raise HermesConnectionError(f"Unexpected status {resp.status}")
                payload = await resp.json(content_type=None)
        except HermesAuthError, HermesConnectionError:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise HermesConnectionError(f"Connection failed: {type(err).__name__}") from err

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            raise HermesConnectionError("Invalid /v1/models response shape")
        return [
            item["id"]
            for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]

    async def async_stream_response(
        self,
        *,
        text: str,
        conversation: str,
        instructions: str,
        timeout: int,
        model: str = DEFAULT_MODEL,
        result_out: StreamResult | None = None,
        ha_context: dict[str, Any] | None = None,
    ) -> AsyncGenerator[str]:
        """Stream assistant text deltas from POST /v1/responses (backwards-compatible)."""
        async for ev in self.async_stream_events(
            text=text,
            conversation=conversation,
            instructions=instructions,
            timeout=timeout,
            model=model,
            result_out=result_out,
            ha_context=ha_context,
        ):
            if isinstance(ev, TextDeltaEvent):
                yield ev.delta

    async def async_stream_events(
        self,
        *,
        text: str,
        conversation: str,
        instructions: str,
        timeout: int,
        model: str = DEFAULT_MODEL,
        result_out: StreamResult | None = None,
        ha_context: dict[str, Any] | None = None,
    ) -> AsyncGenerator[StreamEvent]:
        """Stream text deltas and hermes_assist.* extension SSE events from POST /v1/responses."""
        url = f"{self._base_url}/v1/responses"
        body: dict[str, Any] = {
            "model": model,
            "input": text,
            "instructions": instructions,
            "stream": True,
            "store": True,
            "conversation": conversation,
        }
        if ha_context is not None:
            body["ha_context"] = ha_context
        req_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=CONNECT_TIMEOUT)
        try:
            async with self._session.post(
                url,
                json=body,
                headers=self._headers(accept_sse=True),
                timeout=req_timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise HermesAuthError(f"Gateway authentication failed ({resp.status})")
                if resp.status == 404:
                    raise HermesSessionNotFoundError("Stored conversation not found (404)")
                if resp.status == 429:
                    raise HermesRateLimitError("Rate limited (429)")
                if resp.status >= 400:
                    raw = (await resp.text())[:500]
                    try:
                        err_msg = _extract_error_message(json.loads(raw), raw)
                    except ValueError:
                        err_msg = raw or f"HTTP {resp.status}"
                    raise _classify_error_text(err_msg)

                content_type = resp.headers.get("Content-Type", "").lower()
                if "application/json" in content_type:
                    payload = await resp.json(content_type=None)
                    if not isinstance(payload, dict):
                        raise HermesAPIError("Invalid JSON response")
                    total_tokens = _record_usage(result_out, payload)
                    if payload.get("status") == "failed":
                        raise _classify_error_text(
                            _extract_error_message(payload, "Response failed")
                        )
                    out_text = _extract_output_text(payload)
                    if total_tokens == 0 and out_text:
                        self._check_zero_token_error(out_text)
                    if out_text:
                        yield TextDeltaEvent(delta=out_text)
                    return

                async for ev in self._parse_sse_events(resp.content, result_out):
                    yield ev
        except HermesError:
            raise
        except TimeoutError as err:
            raise HermesTimeoutError("Request timed out") from err
        except aiohttp.ClientError as err:
            raise HermesConnectionError(f"Connection error: {type(err).__name__}") from err

    async def async_submit_control_results(
        self,
        *,
        request_id: str,
        results: list[dict[str, Any]],
        timeout: int = CONNECT_TIMEOUT,
    ) -> None:
        """Send local HA control execution results back via POST /v1/control_results."""
        url = f"{self._base_url}/v1/control_results"
        req_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=CONNECT_TIMEOUT)
        try:
            async with self._session.post(
                url,
                json={"request_id": request_id, "results": results},
                headers=self._headers(),
                timeout=req_timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise HermesAuthError(f"Gateway authentication failed ({resp.status})")
                if resp.status >= 400:
                    raw = (await resp.text())[:300]
                    raise HermesAPIError(f"control_results failed ({resp.status}): {raw}")
        except HermesError:
            raise
        except TimeoutError as err:
            raise HermesTimeoutError("Timed out sending control results") from err
        except aiohttp.ClientError as err:
            raise HermesConnectionError(f"Connection error: {type(err).__name__}") from err

    async def async_get_job_notifications(
        self,
        *,
        device_id: str | None = None,
        timeout: int = CONNECT_TIMEOUT,
    ) -> list[dict[str, Any]]:
        """Fetch unnotified completed jobs via GET /v1/jobs/notifications."""
        url = f"{self._base_url}/v1/jobs/notifications"
        params = {"device_id": device_id} if device_id else None
        req_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=CONNECT_TIMEOUT)
        try:
            async with self._session.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=req_timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise HermesAuthError(f"Gateway authentication failed ({resp.status})")
                if resp.status != 200:
                    return []
                payload = await resp.json(content_type=None)
        except HermesError:
            raise
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            raise HermesConnectionError(f"Connection error: {type(err).__name__}") from err

        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list):
            return []
        return [j for j in jobs if isinstance(j, dict)]

    async def async_ack_job_notification(
        self,
        *,
        job_id: str,
        timeout: int = CONNECT_TIMEOUT,
    ) -> None:
        """Mark a job notification as delivered via POST /v1/jobs/{job_id}/ack."""
        url = f"{self._base_url}/v1/jobs/{job_id}/ack"
        req_timeout = aiohttp.ClientTimeout(total=timeout, sock_connect=CONNECT_TIMEOUT)
        try:
            async with self._session.post(
                url,
                json={},
                headers=self._headers(),
                timeout=req_timeout,
                allow_redirects=False,
            ) as resp:
                if resp.status in (401, 403):
                    raise HermesAuthError(f"Gateway authentication failed ({resp.status})")
                if resp.status >= 400:
                    raw = (await resp.text())[:300]
                    raise HermesAPIError(f"job ack failed ({resp.status}): {raw}")
        except HermesError:
            raise
        except TimeoutError as err:
            raise HermesTimeoutError("Timed out acking job notification") from err
        except aiohttp.ClientError as err:
            raise HermesConnectionError(f"Connection error: {type(err).__name__}") from err

    async def _parse_sse_events(
        self,
        content: aiohttp.StreamReader,
        result_out: StreamResult | None,
    ) -> AsyncGenerator[StreamEvent]:
        current_event: str | None = None
        emitted_any = False
        held_prefix: str | None = None
        accumulated: list[str] = []

        async for line in _iter_sse_lines(content):
            if not line:
                current_event = None
                continue
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                current_event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue

            raw_data = line[5:].strip()
            if not raw_data or raw_data == "[DONE]":
                continue
            try:
                payload = json.loads(raw_data)
            except ValueError:
                _LOGGER.debug("Skipping malformed SSE data frame")
                continue
            if not isinstance(payload, dict):
                continue

            event_type = current_event or payload.get("type", "")
            if event_type == "response.output_text.delta":
                delta = payload.get("delta")
                if not isinstance(delta, str) or not delta:
                    continue
                accumulated.append(delta)
                if (
                    not emitted_any
                    and held_prefix is None
                    and delta.lstrip().startswith(_PROVIDER_ERR_PREFIXES)
                ):
                    held_prefix = delta
                    continue
                if held_prefix is not None:
                    held_prefix += delta
                    continue
                emitted_any = True
                yield TextDeltaEvent(delta=delta)
            elif event_type in ("hermes_assist.filler", "hermes_assist.speech_flush"):
                text = str(payload.get("text") or "").strip()
                tool_name = str(payload.get("tool_name") or "search_web")
                call_id = str(payload.get("call_id") or "hermes_assist_filler")
                if text:
                    yield FillerEvent(text=text, tool_name=tool_name, call_id=call_id)
            elif event_type == "hermes_assist.control_request":
                req_id = str(payload.get("request_id") or "")
                actions = payload.get("actions")
                if req_id and isinstance(actions, list):
                    yield ControlRequestEvent(
                        request_id=req_id,
                        actions=[a for a in actions if isinstance(a, dict)],
                    )
            elif event_type == "hermes_assist.job_delegated":
                job_id = str(payload.get("job_id") or "")
                if result_out is not None:
                    result_out.job_delegated = True
                if job_id:
                    yield JobDelegatedEvent(job_id=job_id)
            elif event_type in ("response.completed", "response.incomplete"):
                resp_obj = payload.get("response")
                if not isinstance(resp_obj, dict):
                    continue
                total_tokens = _record_usage(result_out, resp_obj)
                full_text = "".join(accumulated) or _extract_output_text(resp_obj)
                if total_tokens == 0 and full_text:
                    self._check_zero_token_error(full_text)
                if held_prefix:
                    emitted_any = True
                    yield TextDeltaEvent(delta=held_prefix)
                    held_prefix = None
                elif not emitted_any and full_text:
                    emitted_any = True
                    yield TextDeltaEvent(delta=full_text)
            elif event_type in ("response.failed", "error"):
                resp_obj = payload.get("response")
                target = resp_obj if isinstance(resp_obj, dict) else payload
                raise _classify_error_text(_extract_error_message(target, "Response failed"))
            elif event_type == "hermes.status":
                _LOGGER.debug("Hermes status event: %s", payload.get("kind"))

        if held_prefix:
            yield TextDeltaEvent(delta=held_prefix)

    @staticmethod
    def _check_zero_token_error(text: str) -> None:
        if _RATE_LIMIT_RE.search(text):
            raise HermesRateLimitError(text[:300])
        if _UPSTREAM_AUTH_RE.search(text):
            raise HermesUpstreamAuthError(text[:300])
