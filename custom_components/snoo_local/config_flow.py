"""Config flow for the local SNOO integration.

Setup contacts the Happiest Baby cloud exactly once, to mint the device's
long-lived local token and read its certificate fingerprint. After that the
integration talks only to the device on the LAN, so the config entry stores the
local token (not the password); the Cognito refresh token is kept so the local
token can be re-minted later if it is ever rotated.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import (
    CONF_CERT_FP,
    CONF_DEVICE_ID,
    CONF_EMAIL,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_SERIAL,
    CONF_SNI,
    CONF_TOKEN,
    DOMAIN,
    LOGGER,
)
from .snoo_local import (
    SnooAuthError,
    SnooDevice,
    SnooLocalDevice,
    SnooLocalError,
    cognito_login,
    fetch_devices,
)


class SnooLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a locally-controlled SNOO."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered_host: str | None = None
        self._email: str = ""
        self._refresh_token: str = ""
        self._host: str = ""
        self._devices: list[SnooDevice] = []

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a SNOO discovered on the LAN via mDNS.

        We still need a one-time cloud login to obtain the local token, so this
        just records the discovered IP and sends the user to the login form.
        """
        instance = discovery_info.name.split(".", 1)[0]  # e.g. "Snoo_3286"
        device_id = instance.rsplit("_", 1)[-1] if "_" in instance else instance
        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: discovery_info.host})
        self._discovered_host = discovery_info.host
        self.context["title_placeholders"] = {"name": instance}
        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect cloud credentials + device IP, then mint the local token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = user_input[CONF_EMAIL]
            self._host = user_input[CONF_HOST]
            try:
                auth = await self.hass.async_add_executor_job(
                    cognito_login, self._email, user_input[CONF_PASSWORD]
                )
                self._refresh_token = auth.get("RefreshToken", "")
                self._devices = await self.hass.async_add_executor_job(
                    fetch_devices, auth["IdToken"]
                )
            except SnooAuthError as err:
                LOGGER.debug("SNOO cloud auth failed: %s", err)
                errors["base"] = "invalid_auth"
            else:
                if not self._devices:
                    errors["base"] = "no_devices"
                elif len(self._devices) == 1:
                    return await self._create_for(self._devices[0], errors)
                else:
                    return await self.async_step_device()

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Required(
                    CONF_HOST, default=self._host or self._discovered_host or ""
                ): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick which SNOO to add when the account has more than one."""
        errors: dict[str, str] = {}
        if user_input is not None:
            chosen = next(
                (d for d in self._devices if d.device_id == user_input[CONF_DEVICE_ID]),
                None,
            )
            if chosen is not None:
                result = await self._create_for(chosen, errors)
                if result is not None:
                    return result

        schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_ID): vol.In(
                    {d.device_id: f"{d.name} ({d.serial})" for d in self._devices}
                )
            }
        )
        return self.async_show_form(
            step_id="device", data_schema=schema, errors=errors
        )

    async def _create_for(
        self, device: SnooDevice, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Validate local connectivity to ``device`` and create the entry.

        Returns a flow result on success; on a local-connection failure it
        records an error and returns None so the caller re-shows its form.
        """
        client = SnooLocalDevice(
            host=self._host,
            token=device.local_token,
            sni=device.sni,
            cert_fp=device.cert_fp,
        )
        try:
            await self.hass.async_add_executor_job(client.get_state)
        except SnooLocalError as err:
            LOGGER.debug("SNOO local connection failed: %s", err)
            errors["base"] = "cannot_connect"
            return None

        await self.async_set_unique_id(device.device_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=device.name,
            data={
                CONF_EMAIL: self._email,
                CONF_REFRESH_TOKEN: self._refresh_token,
                CONF_HOST: self._host,
                CONF_TOKEN: device.local_token,
                CONF_CERT_FP: device.cert_fp,
                CONF_SERIAL: device.serial,
                CONF_DEVICE_ID: device.device_id,
                CONF_SNI: device.sni,
            },
        )
