import re
from typing import Any
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_MAC, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.device_registry import format_mac
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.helpers import config_validation as cv
from homeassistant.config_entries import ConfigEntry, OptionsFlow
from homeassistant.helpers.selector import selector

from .const import (
    CONF_ADAPTER,
    CONF_EXTERNAL_TEMP_SENSOR,
    CONF_DEBUG_MODE,
    CONF_ENCRYPTION_KEY,
    Adapter,
    DEFAULT_ADAPTER,
    DOMAIN,
)
import logging

_LOGGER = logging.getLogger(__name__)


class EQ3ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for EQ3 One"""

    VERSION = 1
    MINOR_VERSION = 2

    def __init__(self):
        """Initialize the EQ3One flow."""
        self.discovery_info = None

    async def async_step_user(self, user_input=None):
        """Handle a flow initialized by the user."""
        _LOGGER.debug("async_step_user: %s", user_input)

        errors = {}
        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_NAME): str,
                        vol.Required(CONF_MAC): str,
                    }
                ),
                errors=errors,
            )

        # Home Assistant's Bluetooth looks addresses up in upper case.
        user_input[CONF_MAC] = user_input[CONF_MAC].upper()
        await self.async_set_unique_id(format_mac(user_input[CONF_MAC]))
        self._abort_if_unique_id_configured(updates=user_input)
        return self.async_create_entry(title=user_input[CONF_NAME], data=user_input)

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak):
        """Handle bluetooth discovery."""
        await self.async_set_unique_id(format_mac(discovery_info.address))
        self._abort_if_unique_id_configured()

        _LOGGER.debug(
            "Discovered eQ3 thermostat using bluetooth: %s, %s",
            discovery_info,
            discovery_info.device.name,
        )
        self.discovery_info = discovery_info
        name = self.discovery_info.device.name or self.discovery_info.name
        self.context.update(
            {
                "title_placeholders": {
                    CONF_NAME: name,
                    CONF_MAC: discovery_info.address,
                    "rssi": discovery_info.rssi,
                }
            }
        )
        return await self.async_step_init()

    async def async_step_init(self, user_input=None):
        """Handle a flow start."""
        if self.discovery_info is None:
            # mainly to shut up the type checker
            return self.async_abort(reason="not_supported")
        self._async_abort_entries_match({CONF_MAC: self.discovery_info.address})
        if user_input is None:
            name = self.discovery_info.device.name or self.discovery_info.name
            return self.async_show_form(
                step_id="init",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_NAME, default=name): str,  # type: ignore
                    }
                ),
                description_placeholders={
                    CONF_NAME: name,
                    CONF_MAC: self.discovery_info.address,
                    "rssi": str(self.discovery_info.rssi),
                },
            )
        await self.async_set_unique_id(format_mac(self.discovery_info.address))
        return self.async_create_entry(
            title=user_input[CONF_NAME],
            data={"name": user_input["name"], "mac": self.discovery_info.address},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> OptionsFlow:
        """Create the options flow."""
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(OptionsFlow):
    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        pass  # TEST (eq3-firmware-mod HA199): HA supplies config_entry itself

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Manage the options."""
        errors = {}
        if user_input is not None:
            # Spaces and capitals are allowed, as the web app shows the key or as it is pasted.
            key = re.sub(r"\s", "", user_input.get(CONF_ENCRYPTION_KEY, "")).lower()
            if re.fullmatch(r"[0-9a-f]{32}", key):
                user_input[CONF_ENCRYPTION_KEY] = key
            elif key:
                errors[CONF_ENCRYPTION_KEY] = "invalid_encryption_key"
            else:
                user_input.pop(CONF_ENCRYPTION_KEY, None)
            if not errors:
                return self.async_create_entry(title="", data=user_input)

        options = {**self.config_entry.options, **(user_input or {})}
        return self.async_show_form(
            errors=errors,
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_EXTERNAL_TEMP_SENSOR,
                        description={
                            "suggested_value": self.config_entry.options.get(
                                CONF_EXTERNAL_TEMP_SENSOR, ""
                            )
                        },
                    ): selector(
                        {"entity": {"domain": "sensor", "device_class": "temperature"}}
                    ),
                    vol.Optional(
                        CONF_ENCRYPTION_KEY,
                        description={"suggested_value": options.get(CONF_ENCRYPTION_KEY, "")},
                    ): str,
                    vol.Required(
                        CONF_ADAPTER,
                        description={
                            "suggested_value": self.config_entry.options.get(
                                CONF_ADAPTER, DEFAULT_ADAPTER
                            )
                        },
                    ): selector(
                        {
                            "select": {
                                "options": [
                                    {"label": "Automatic", "value": Adapter.AUTO},
                                    {
                                        "label": "Local adapters only",
                                        "value": Adapter.LOCAL,
                                    },
                                    {
                                        "label": "/org/bluez/hci0",
                                        "value": "/org/bluez/hci0",
                                    },
                                    {
                                        "label": "/org/bluez/hci1",
                                        "value": "/org/bluez/hci1",
                                    },
                                    {
                                        "label": "/org/bluez/hci2",
                                        "value": "/org/bluez/hci2",
                                    },
                                    {
                                        "label": "/org/bluez/hci3",
                                        "value": "/org/bluez/hci3",
                                    },
                                ],
                                "custom_value": True,
                            }
                        }
                    ),
                    vol.Required(
                        CONF_DEBUG_MODE,
                        description={
                            "suggested_value": self.config_entry.options.get(
                                CONF_DEBUG_MODE, False
                            )
                        },
                    ): cv.boolean,
                }
            ),
        )
