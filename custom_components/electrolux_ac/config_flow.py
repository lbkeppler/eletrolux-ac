"""Config flow for Electrolux AC (Electrolux ONE app account)."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_COUNTRY,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_COUNTRY,
    DOMAIN,
)
from .ocp import ElectroluxOcpClient, OcpAuthError, OcpError


class ElectroluxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Log in with the e-mail and password of the Electrolux app."""

    VERSION = 2

    def _schema(self, defaults: Mapping[str, Any], *, password_optional: bool) -> vol.Schema:
        password_key = vol.Optional if password_optional else vol.Required
        return vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME,
                    description={"suggested_value": defaults.get(CONF_USERNAME)},
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.EMAIL)),
                password_key(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_COUNTRY,
                    description={
                        "suggested_value": defaults.get(CONF_COUNTRY)
                        or self.hass.config.country
                        or DEFAULT_COUNTRY
                    },
                ): str,
            }
        )

    async def _validate(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str] | None, str | None, dict[str, str]]:
        """Log in; return (data, account_id, errors)."""
        data = {
            CONF_USERNAME: (user_input.get(CONF_USERNAME) or "").strip(),
            CONF_PASSWORD: user_input.get(CONF_PASSWORD) or "",
            CONF_COUNTRY: (user_input.get(CONF_COUNTRY) or "").strip().upper(),
        }
        client = ElectroluxOcpClient(
            async_get_clientsession(self.hass),
            data[CONF_USERNAME],
            data[CONF_PASSWORD],
            data[CONF_COUNTRY] or self.hass.config.country or DEFAULT_COUNTRY,
        )
        try:
            await client.async_login()
            await client.async_get_appliances()
        except OcpAuthError:
            return None, None, {"base": "invalid_auth"}
        except OcpError:
            return None, None, {"base": "cannot_connect"}
        return data, client.account_id or data[CONF_USERNAME].lower(), {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data, account_id, errors = await self._validate(user_input)
            if data is not None:
                await self.async_set_unique_id(account_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title="Electrolux AC", data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=self._schema(user_input or {}, password_optional=False),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            if not user_input.get(CONF_PASSWORD):
                # Keep the saved password when the field is left empty.
                user_input = {**user_input, CONF_PASSWORD: entry.data.get(CONF_PASSWORD, "")}
            data, account_id, errors = await self._validate(user_input)
            if data is not None:
                # Entries migrated from v1 may still carry the Developer API's
                # account id; only refuse a *different* app account.
                if entry.unique_id and entry.unique_id != account_id:
                    other = self.hass.config_entries.async_entry_for_domain_unique_id(
                        DOMAIN, account_id
                    )
                    if other is not None and other.entry_id != entry.entry_id:
                        return self.async_abort(reason="already_configured")
                return self.async_update_reload_and_abort(
                    entry, unique_id=account_id, data=data
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self._schema(
                user_input or entry.data, password_optional=bool(entry.data.get(CONF_PASSWORD))
            ),
            errors=errors,
        )
