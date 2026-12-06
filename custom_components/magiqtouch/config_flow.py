"""Config flow for Seeley MagIQtouch integration."""

import logging
from typing import Any, Dict

import voluptuous as vol

from homeassistant import config_entries, core, exceptions
from homeassistant.core import callback

from .magiqtouch import MagIQtouch_Driver
from .const import DOMAIN, CONF  # pylint:disable=unused-import

_LOGGER = logging.getLogger(__name__)


STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF.USERNAME): str,
        vol.Required(CONF.PASSWORD): str,
    }
)


async def validate_input(hass: core.HomeAssistant, data):
    """Validate the user input allows us to connect.

    Data has the keys from STEP_USER_DATA_SCHEMA with values provided by the user.
    """
    # If your PyPI package is not built with async, pass your methods
    # to the executor:
    # await hass.async_add_executor_job(
    #     your_validate_func, data[CONF.USERNAME], data[CONF.PASSWORD]
    # )

    driver = MagIQtouch_Driver(user=data[CONF.USERNAME], password=data[CONF.PASSWORD], hass=hass)

    try:
        if not await driver.login():
            raise InvalidAuth
        await driver.startup()
    except InvalidAuth:
        raise
    except exceptions.ConfigEntryAuthFailed as e:
        raise InvalidAuth from e
    except Exception as e:
        error_text = f"{type(e).__name__}: {e}"
        _LOGGER.debug("Could not connect to MagIQtouch: %s", error_text)
        if "InvalidSignatureException" in error_text:
            raise InvalidTime from e
        raise CannotConnect from e

    # Return info that you want to store in the config entry.
    return driver.update_config_data(data)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):  # type: ignore[call-arg]
    """Handle a config flow for Seeley MagIQtouch."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        """Handle the initial step."""
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=STEP_USER_DATA_SCHEMA)

        errors = {}

        try:
            info = await validate_input(self.hass, user_input)
        except CannotConnect:
            errors["base"] = "cannot_connect"
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except InvalidTime:
            _LOGGER.error("invalid_system_time")
            errors["base"] = "invalid_system_time"
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown"
        else:
            return self.async_create_entry(title=info["title"], data=info)

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_reauth(self, entry_data):
        """Start reauthentication for the existing account."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Validate replacement credentials without replacing the entry."""
        entry = self._get_reauth_entry()
        schema = vol.Schema({
            vol.Required(CONF.USERNAME, default=entry.data[CONF.USERNAME]): str,
            vol.Required(CONF.PASSWORD): str,
        })
        errors = {}
        if user_input is not None:
            data = {
                **entry.data,
                CONF.USERNAME: user_input[CONF.USERNAME],
                CONF.PASSWORD: user_input[CONF.PASSWORD],
            }
            try:
                info = await validate_input(self.hass, data)
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidTime:
                errors["base"] = "invalid_system_time"
            else:
                old_mac = entry.data.get(CONF.SYS_STATE, {}).get(
                    "Wifi_Module", {}
                ).get("MacAddressId")
                new_mac = info.get(CONF.SYS_STATE, {}).get(
                    "Wifi_Module", {}
                ).get("MacAddressId")
                if old_mac and old_mac != new_mac:
                    return self.async_abort(reason="wrong_device")
                return self.async_update_reload_and_abort(
                    entry, data_updates={
                        CONF.USERNAME: data[CONF.USERNAME],
                        CONF.PASSWORD: data[CONF.PASSWORD],
                    }
                )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> Dict[str, Any]:
        """Manage the options."""
        if user_input is not None:
            return self.async_create_entry(title="Settings", data=user_input)

        current_options = self.config_entry.options or {}

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF.VERBOSE,
                        default=current_options.get(CONF.VERBOSE, False),
                    ): bool
                }
            ),
        )


class CannotConnect(exceptions.HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(exceptions.HomeAssistantError):
    """Error to indicate there is invalid auth."""


class InvalidTime(exceptions.HomeAssistantError):
    """Error to indicate auth failed due to incorrect system time."""
