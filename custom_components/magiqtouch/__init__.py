"""The Seeley MagIQtouch integration."""

import logging
import asyncio

import voluptuous as vol

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from .magiqtouch import MagIQtouch_Driver
from .const import (
    SCAN_INTERVAL,
    DOMAIN,
    CONF,
    ZoneType,
)
from .structures import SystemDetails, RemoteStatus
from homeassistant.const import Platform

CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({})}, extra=vol.ALLOW_EXTRA)

# List the platforms that you want to support.
PLATFORMS = [
    CLIMATE_DOMAIN,
    Platform.SENSOR,
]

_LOGGER = logging.getLogger("magiqtouch")


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the Seeley MagIQtouch component."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up Seeley MagIQtouch from a config entry."""
    username = entry.data[CONF.USERNAME]
    password = entry.data[CONF.PASSWORD]

    driver = MagIQtouch_Driver(
        user=username,
        password=password,
        hass=hass,
        config_entry=entry,
    )
    driver.set_verbose(entry.options.get(CONF.VERBOSE, False), initial=True)
    try:
        if state := entry.data.get(CONF.SYS_STATE):
            driver.set_system_state(SystemDetails.from_dict(state))
        if zones := entry.data.get(CONF.ZONES):
            driver.zone_list = [ZoneType(*cz) for cz in zones]
        if state := entry.data.get(CONF.STATE):
            driver.current_state = RemoteStatus.from_dict(state)

        await driver.full_refresh(initial=True)
    except ConfigEntryAuthFailed:
        await driver.logout()
        raise
    except Exception as exc:
        await driver.logout()
        raise ConfigEntryNotReady("Unable to refresh MagIQtouch controller") from exc

    coordinator = MagIQtouchCoordinator(hass, driver, entry)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "driver": driver,
        "coordinator": coordinator,
    }
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    driver = hass.data[DOMAIN].pop(entry.entry_id)["driver"]
    await driver.logout()
    return True


class MagIQtouchCoordinator(DataUpdateCoordinator):
    """An update coordinator that handles updates for the entire MagIQtouch integration."""

    controller: MagIQtouch_Driver

    def __init__(self, hass, controller, entry):
        """Initialize my coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="MagIQtouch",
            config_entry=entry,
            update_interval=SCAN_INTERVAL,
        )
        self.controller = controller
        self.controller.set_listener(self.data_updated)

    def data_updated(self):
        self.async_set_updated_data(None)

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        Data should be pre-processed here if possible.
        For more info, see https://developers.home-assistant.io/docs/integration_fetching_data#coordinated-single-api-poll-for-data-for-all-entities
        """
        try:
            return await self.controller.refresh_state()
        except ConfigEntryAuthFailed:
            raise
        except Exception as ex:
            _LOGGER.warning(
                "Updating the state failed, will retry with login: %s(%s)" % (type(ex), ex)
            )
            if not await self.controller.login():
                raise ConfigEntryAuthFailed("MagIQtouch authentication rejected") from ex
            try:
                return await self.controller.refresh_state()
            except ConfigEntryAuthFailed:
                raise
            except asyncio.TimeoutError as retry_ex:
                if self.controller.has_confirmed_state:
                    _LOGGER.warning(
                        "MagIQtouch cloud sent no state after login; "
                        "retaining the last controller-confirmed state"
                    )
                    return None
                raise UpdateFailed("MagIQtouch state refresh failed after login") from retry_ex
            except Exception as retry_ex:
                raise UpdateFailed("MagIQtouch state refresh failed after login") from retry_ex
