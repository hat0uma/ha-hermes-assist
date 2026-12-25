"""Unit tests for config flow, options flow, entry setup, and metadata files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import AbortFlow, ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_URL, Platform
from homeassistant.core import HomeAssistant

from custom_components.hermes_assist import async_setup_entry, async_unload_entry
from custom_components.hermes_assist.api import (
    HermesAuthError,
    HermesConnectionError,
)
from custom_components.hermes_assist.config_flow import (
    HermesAssistConfigFlow,
    HermesAssistOptionsFlow,
)
from custom_components.hermes_assist.const import (
    CONF_IDLE_TIMEOUT_MINUTES,
    CONF_PROMPT,
    CONF_SESSION_KEY,
    CONF_TIMEOUT,
    DEFAULT_SESSION_KEY,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPONENT_DIR = REPO_ROOT / "custom_components" / "hermes_assist"


@pytest.mark.asyncio
async def test_user_flow_success_and_duplicate_abort() -> None:
    flow = HermesAssistConfigFlow()
    form = await flow.async_step_user()
    assert form["type"] == "form"
    assert form["step_id"] == "user"

    with patch(
        "custom_components.hermes_assist.config_flow.HermesAPIClient.async_validate_connection",
        new=AsyncMock(return_value=["hermes-agent"]),
    ):
        res = await flow.async_step_user(
            {CONF_URL: "http://192.0.2.50:8642/", CONF_API_KEY: " my-key "}
        )
    assert res["type"] == "create_entry"
    assert res["title"] == "http://192.0.2.50:8642"
    assert res["data"] == {
        CONF_URL: "http://192.0.2.50:8642",
        CONF_API_KEY: "my-key",
    }
    assert res["unique_id"] == "http://192.0.2.50:8642"

    # Duplicate normalized URL aborts
    flow2 = HermesAssistConfigFlow()
    flow2._configured_unique_ids.add("http://192.0.2.50:8642")
    with (
        patch(
            "custom_components.hermes_assist.config_flow.HermesAPIClient.async_validate_connection",
            new=AsyncMock(return_value=["hermes-agent"]),
        ),
        pytest.raises(AbortFlow) as exc_info,
    ):
        await flow2.async_step_user({CONF_URL: "HTTP://192.0.2.50:8642", CONF_API_KEY: "my-key"})
    assert exc_info.value.reason == "already_configured"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_url", "side_effect", "expected_err"),
    [
        ("not-a-url", None, "invalid_url"),
        ("http://192.0.2.50:8642", HermesAuthError("401"), "invalid_auth"),
        ("http://192.0.2.50:8642", HermesConnectionError("down"), "cannot_connect"),
        ("http://192.0.2.50:8642", RuntimeError("boom"), "unknown"),
    ],
)
async def test_user_flow_errors(
    raw_url: str, side_effect: Exception | None, expected_err: str
) -> None:
    flow = HermesAssistConfigFlow()
    with patch(
        "custom_components.hermes_assist.config_flow.HermesAPIClient.async_validate_connection",
        new=AsyncMock(side_effect=side_effect),
    ):
        res = await flow.async_step_user({CONF_URL: raw_url, CONF_API_KEY: "k"})
    assert res["type"] == "form"
    assert res["errors"] == {"base": expected_err}


@pytest.mark.asyncio
async def test_reauth_and_reconfigure_flows() -> None:
    entry = ConfigEntry(
        entry_id="e1",
        unique_id="http://192.0.2.50:8642",
        data={CONF_URL: "http://192.0.2.50:8642", CONF_API_KEY: "old-key"},
    )
    flow = HermesAssistConfigFlow()
    flow._reauth_entry = entry

    form = await flow.async_step_reauth(entry.data)
    assert form["type"] == "form"
    assert form["step_id"] == "reauth_confirm"

    with patch(
        "custom_components.hermes_assist.config_flow.HermesAPIClient.async_validate_connection",
        new=AsyncMock(return_value=["hermes-agent"]),
    ):
        res = await flow.async_step_reauth_confirm({CONF_API_KEY: "new-key"})
    assert res["type"] == "abort"
    assert entry.data[CONF_API_KEY] == "new-key"

    # Reconfigure to new URL
    flow_rec = HermesAssistConfigFlow()
    flow_rec._reconfigure_entry = entry
    form_rec = await flow_rec.async_step_reconfigure()
    assert form_rec["type"] == "form"
    assert form_rec["step_id"] == "reconfigure"

    with patch(
        "custom_components.hermes_assist.config_flow.HermesAPIClient.async_validate_connection",
        new=AsyncMock(return_value=["hermes-agent"]),
    ):
        res_rec = await flow_rec.async_step_reconfigure(
            {CONF_URL: "http://192.0.2.51:8642/", CONF_API_KEY: "key2"}
        )
    assert res_rec["type"] == "abort"
    assert entry.unique_id == "http://192.0.2.51:8642"
    assert entry.data == {CONF_URL: "http://192.0.2.51:8642", CONF_API_KEY: "key2"}


@pytest.mark.asyncio
async def test_options_flow_coerces_types_and_defaults() -> None:
    entry = ConfigEntry(data={CONF_URL: "http://192.0.2.50:8642", CONF_API_KEY: "k"})
    opt_flow = HermesAssistConfigFlow.async_get_options_flow(entry)
    assert isinstance(opt_flow, HermesAssistOptionsFlow)
    assert opt_flow.automatic_reload is True
    opt_flow.config_entry = entry

    form = await opt_flow.async_step_init()
    assert form["type"] == "form"

    res = await opt_flow.async_step_init(
        {
            CONF_PROMPT: "カスタムプロンプト",
            CONF_TIMEOUT: 45.0,
            CONF_SESSION_KEY: "   ",
            CONF_IDLE_TIMEOUT_MINUTES: 15.0,
        }
    )
    assert res == {
        "type": "create_entry",
        "data": {
            CONF_PROMPT: "カスタムプロンプト",
            CONF_TIMEOUT: 45,
            CONF_SESSION_KEY: DEFAULT_SESSION_KEY,
            CONF_IDLE_TIMEOUT_MINUTES: 15,
        },
    }


@pytest.mark.asyncio
async def test_setup_and_unload_entry() -> None:
    hass = HomeAssistant()
    entry = ConfigEntry(
        entry_id="e_setup",
        data={CONF_URL: "http://192.0.2.50:8642", CONF_API_KEY: "k"},
    )
    assert await async_setup_entry(hass, entry) is True
    assert entry.runtime_data is not None
    assert entry.runtime_data.client.base_url == "http://192.0.2.50:8642"
    assert hass.config_entries.forwarded == [("e_setup", [Platform.CONVERSATION])]

    assert await async_unload_entry(hass, entry) is True
    assert hass.config_entries.unloaded == [("e_setup", [Platform.CONVERSATION])]


def test_marketplace_metadata_and_translation_parity() -> None:
    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "Hermes Assist"
    assert hacs["homeassistant"] == "2026.12.0"

    manifest = json.loads((COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8"))
    release_manifest = json.loads(
        (REPO_ROOT / ".release-please-manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["domain"] == "hermes_assist"
    assert manifest["requirements"] == []
    assert manifest["config_flow"] is True
    assert manifest["version"] == release_manifest["."]
    assert "conversation" in manifest["dependencies"]

    def _key_paths(obj: Any, prefix: str = "") -> set[str]:
        paths: set[str] = set()
        if isinstance(obj, dict):
            for k, v in obj.items():
                p = f"{prefix}.{k}" if prefix else k
                paths.add(p)
                paths |= _key_paths(v, p)
        return paths

    strings = json.loads((COMPONENT_DIR / "strings.json").read_text(encoding="utf-8"))
    ja = json.loads((COMPONENT_DIR / "translations" / "ja.json").read_text(encoding="utf-8"))
    en = json.loads((COMPONENT_DIR / "translations" / "en.json").read_text(encoding="utf-8"))
    assert _key_paths(strings) == _key_paths(ja) == _key_paths(en)
