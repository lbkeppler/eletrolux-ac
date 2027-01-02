"""The Electrolux AC integration."""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_COUNTRY,
    CONF_OCP_COUNTRY,
    CONF_OCP_PASSWORD,
    CONF_OCP_USERNAME,
    CONF_PASSWORD,
    CONF_USERNAME,
    DEFAULT_COUNTRY,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import ElectroluxCoordinator
from .models import ElectroluxConfigEntry
from .ocp import ElectroluxOcpClient, OcpAuthError, OcpError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> bool:
    """Set up Electrolux AC from a config entry."""
    if not entry.data.get(CONF_USERNAME) or not entry.data.get(CONF_PASSWORD):
        # Migrated from v1 without the optional app login: ask for it.
        raise ConfigEntryAuthFailed("Electrolux account login required")

    ocp = ElectroluxOcpClient(
        async_get_clientsession(hass),
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        entry.data.get(CONF_COUNTRY) or hass.config.country or DEFAULT_COUNTRY,
    )
    try:
        await ocp.async_login()
    except OcpAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except OcpError as err:
        raise ConfigEntryNotReady(str(err)) from err

    # Entries migrated from v1 carry no (or the Developer API's) unique id.
    account_id = ocp.account_id
    if account_id and entry.unique_id != account_id:
        other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, account_id)
        if other is None:
            hass.config_entries.async_update_entry(entry, unique_id=account_id)

    coordinator = ElectroluxCoordinator(hass, entry, ocp)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_create_background_task(
        hass,
        coordinator.async_run_stream(),
        name=f"{DOMAIN}_stream_{entry.entry_id}",
    )
    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_migrate_entry(
    hass: HomeAssistant, entry: ElectroluxConfigEntry
) -> bool:
    """v1 (Developer API tokens + optional app login) -> v2 (app login only).

    The Developer API key and tokens are dropped. The app login, if it was
    set in the options, becomes the entry's data; otherwise setup asks for it
    through a reauth flow.
    """
    if entry.version > 2:
        return False
    if entry.version == 1:
        options = entry.options
        data: dict[str, str] = {}
        if options.get(CONF_OCP_USERNAME) and options.get(CONF_OCP_PASSWORD):
            data = {
                CONF_USERNAME: options[CONF_OCP_USERNAME],
                CONF_PASSWORD: options[CONF_OCP_PASSWORD],
                CONF_COUNTRY: (options.get(CONF_OCP_COUNTRY) or "").upper(),
            }
        hass.config_entries.async_update_entry(
            entry, data=data, options={}, version=2
        )
        _LOGGER.info(
            "Migrated Electrolux AC to the app backend%s",
            "" if data else " (account login required)",
        )
    return True
