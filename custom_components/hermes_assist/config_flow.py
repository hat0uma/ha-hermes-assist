"""Config flow for Hermes Assist."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, override

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    HermesAPIClient,
    HermesAuthError,
    HermesConnectionError,
    HermesTimeoutError,
    normalize_url,
)
from .const import (
    CONF_IDLE_TIMEOUT_MINUTES,
    CONF_PROMPT,
    CONF_SESSION_KEY,
    CONF_TIMEOUT,
    DEFAULT_IDLE_TIMEOUT_MINUTES,
    DEFAULT_PROMPT,
    DEFAULT_SESSION_KEY,
    DEFAULT_TIMEOUT,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_URL): TextSelector(
            TextSelectorConfig(type=TextSelectorType.URL)
        ),
        probatio.Required(probatio.Secret(CONF_API_KEY)): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)

STEP_REAUTH_DATA_SCHEMA = probatio.Schema(
    {
        probatio.Required(probatio.Secret(CONF_API_KEY)): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
)


class HermesAssistConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Hermes Assist."""

    VERSION = 1

    async def _async_validate_input(
        self, raw_url: str, api_key: str
    ) -> tuple[str | None, dict[str, str]]:
        """Validate URL and test connection via GET /v1/models."""
        try:
            url = normalize_url(raw_url)
        except ValueError:
            return None, {"base": "invalid_url"}

        client = HermesAPIClient(
            session=async_get_clientsession(self.hass),
            base_url=url,
            api_key=api_key.strip(),
        )
        try:
            await client.async_validate_connection()
        except HermesAuthError:
            return None, {"base": "invalid_auth"}
        except (HermesConnectionError, HermesTimeoutError):
            return None, {"base": "cannot_connect"}
        except Exception:
            _LOGGER.exception("Unexpected error while validating Hermes connection")
            return None, {"base": "unknown"}

        return url, {}

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial user setup step."""
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=STEP_USER_DATA_SCHEMA
            )

        api_key = str(user_input[CONF_API_KEY]).strip()
        url, errors = await self._async_validate_input(
            str(user_input[CONF_URL]), api_key
        )
        if errors or url is None:
            return self.async_show_form(
                step_id="user",
                data_schema=self.add_suggested_values_to_schema(
                    STEP_USER_DATA_SCHEMA, {CONF_URL: user_input[CONF_URL]}
                ),
                errors=errors,
            )

        await self.async_set_unique_id(url)
        self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=url,
            data={CONF_URL: url, CONF_API_KEY: api_key},
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication when Hermes returns 401/403."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm updated Bearer API key."""
        reauth_entry = self._get_reauth_entry()
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_DATA_SCHEMA,
                description_placeholders={"url": reauth_entry.data[CONF_URL]},
            )

        api_key = str(user_input[CONF_API_KEY]).strip()
        _, errors = await self._async_validate_input(
            reauth_entry.data[CONF_URL], api_key
        )
        if errors:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=STEP_REAUTH_DATA_SCHEMA,
                description_placeholders={"url": reauth_entry.data[CONF_URL]},
                errors=errors,
            )

        return self.async_update_reload_and_abort(
            reauth_entry,
            data={**reauth_entry.data, CONF_API_KEY: api_key},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow changing URL and/or API key without deleting the entry."""
        reconfigure_entry = self._get_reconfigure_entry()
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self.add_suggested_values_to_schema(
                    STEP_USER_DATA_SCHEMA,
                    {CONF_URL: reconfigure_entry.data[CONF_URL]},
                ),
            )

        api_key = str(user_input[CONF_API_KEY]).strip()
        url, errors = await self._async_validate_input(
            str(user_input[CONF_URL]), api_key
        )
        if errors or url is None:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=self.add_suggested_values_to_schema(
                    STEP_USER_DATA_SCHEMA, {CONF_URL: user_input[CONF_URL]}
                ),
                errors=errors,
            )

        if url != reconfigure_entry.unique_id:
            await self.async_set_unique_id(url)
            self._abort_if_unique_id_configured()

        return self.async_update_reload_and_abort(
            reconfigure_entry,
            unique_id=url,
            title=url,
            data={CONF_URL: url, CONF_API_KEY: api_key},
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> HermesAssistOptionsFlow:
        """Return the options flow handler."""
        return HermesAssistOptionsFlow()


class HermesAssistOptionsFlow(OptionsFlowWithReload):
    """Handle options flow for Hermes Assist with automatic reload."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage Hermes Assist options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_PROMPT: str(user_input[CONF_PROMPT]),
                    CONF_TIMEOUT: int(user_input[CONF_TIMEOUT]),
                    CONF_SESSION_KEY: str(user_input[CONF_SESSION_KEY]).strip()
                    or DEFAULT_SESSION_KEY,
                    CONF_IDLE_TIMEOUT_MINUTES: int(
                        user_input[CONF_IDLE_TIMEOUT_MINUTES]
                    ),
                }
            )

        options = self.config_entry.options
        schema = probatio.Schema(
            {
                probatio.Required(
                    CONF_PROMPT,
                    default=options.get(CONF_PROMPT, DEFAULT_PROMPT),
                ): TextSelector(TextSelectorConfig(multiline=True)),
                probatio.Required(
                    CONF_TIMEOUT,
                    default=options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=10,
                        max=300,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="s",
                    )
                ),
                probatio.Required(
                    CONF_SESSION_KEY,
                    default=options.get(CONF_SESSION_KEY, DEFAULT_SESSION_KEY),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                probatio.Required(
                    CONF_IDLE_TIMEOUT_MINUTES,
                    default=options.get(
                        CONF_IDLE_TIMEOUT_MINUTES, DEFAULT_IDLE_TIMEOUT_MINUTES
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=1440,
                        step=1,
                        mode=NumberSelectorMode.BOX,
                        unit_of_measurement="min",
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
