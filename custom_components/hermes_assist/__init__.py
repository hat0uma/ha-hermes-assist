"""The Hermes Assist integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_URL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import HermesAPIClient

PLATFORMS: list[Platform] = [Platform.CONVERSATION]


@dataclass
class SessionState:
    """Per-session continuity and serialization state."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    last_activity: float = 0.0
    turn_count: int = 0


@dataclass
class UsageStats:
    """In-memory token usage counters for diagnostics and future health sensors."""

    total_requests: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    last_input_tokens: int = 0
    last_output_tokens: int = 0


@dataclass
class HermesAssistRuntimeData:
    """Runtime data stored on a Hermes Assist config entry."""

    client: HermesAPIClient
    sessions: dict[str, SessionState] = field(default_factory=dict)
    usage: UsageStats = field(default_factory=UsageStats)


type HermesAssistConfigEntry = ConfigEntry[HermesAssistRuntimeData]


async def async_setup_entry(
    hass: HomeAssistant, entry: HermesAssistConfigEntry
) -> bool:
    """Set up Hermes Assist from a config entry."""
    client = HermesAPIClient(
        session=async_get_clientsession(hass),
        base_url=entry.data[CONF_URL],
        api_key=entry.data[CONF_API_KEY],
    )
    entry.runtime_data = HermesAssistRuntimeData(client=client)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: HermesAssistConfigEntry
) -> bool:
    """Unload a Hermes Assist config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
