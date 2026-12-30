"""The Electrolux AC integration."""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ElectroluxApiClient, Tokens
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_OCP_COUNTRY,
    CONF_OCP_PASSWORD,
    CONF_OCP_USERNAME,
    CONF_REFRESH_TOKEN,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import ElectroluxCoordinator
from .models import ElectroluxConfigEntry
from .ocp import ElectroluxOcpClient


async def async_setup_entry(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> bool:
    """Set up Electrolux AC from a config entry."""
    session = async_get_clientsession(hass)

    def _persist_tokens(tokens: Tokens) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCESS_TOKEN: tokens.access_token,
                CONF_REFRESH_TOKEN: tokens.refresh_token,
            },
        )

    client = ElectroluxApiClient(
        session,
        entry.data[CONF_API_KEY],
        entry.data[CONF_ACCESS_TOKEN],
        entry.data[CONF_REFRESH_TOKEN],
        token_updated_cb=_persist_tokens,
    )

    ocp: ElectroluxOcpClient | None = None
    if entry.options.get(CONF_OCP_USERNAME) and entry.options.get(CONF_OCP_PASSWORD):
        ocp = ElectroluxOcpClient(
            session,
            entry.options[CONF_OCP_USERNAME],
            entry.options[CONF_OCP_PASSWORD],
            entry.options.get(CONF_OCP_COUNTRY) or hass.config.country or "BR",
        )

    coordinator = ElectroluxCoordinator(hass, entry, client, ocp)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The listener also fires when tokens are persisted into entry.data, so
    # reload only when the options (account login) actually changed.
    options_at_setup = dict(entry.options)

    async def _async_options_updated(
        hass: HomeAssistant, entry: ElectroluxConfigEntry
    ) -> None:
        if dict(entry.options) != options_at_setup:
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    entry.async_create_background_task(
        hass,
        coordinator.async_run_sse(),
        name=f"{DOMAIN}_sse_{entry.entry_id}",
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
