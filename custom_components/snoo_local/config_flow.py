"""Config flow for the local SNOO integration.

Setup contacts the Happiest Baby cloud exactly once, to mint the device's
long-lived local token and read its certificate fingerprint. No IP address is
asked for or stored: the SNOO advertises itself over mDNS, so the entry keeps
the device's stable instance name (``Snoo_<id>``) and the integration resolves
the current address at runtime. The config entry stores the local token (not
the password); the Cognito refresh token is kept so the local token can be
re-minted later if it is ever rotated.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import (
    CONF_CERT_FP,
    CONF_EMAIL,
    CONF_INSTANCE,
    CONF_PASSWORD,
    CONF_REFRESH_TOKEN,
    CONF_SERIAL,
    CONF_SNI,
    CONF_TOKEN,
    CONF_TOKEN_EXPIRY,
    DOMAIN,
    LOGGER,
)
from .discovery import async_resolve_host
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
        self._discovered_id: str | None = None
        self._email: str = ""
        self._refresh_token: str = ""
        self._devices: list[SnooDevice] = []

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a SNOO discovered on the LAN via mDNS.

        We still need a one-time cloud login to obtain the local token, so this
        records which device was discovered (by its short mDNS id) and sends the
        user to the login form. No address is kept — it is resolved at runtime.
        """
        instance = discovery_info.name.split(".", 1)[0]  # e.g. "Snoo_3286"
        mdns_id = instance.rsplit("_", 1)[-1] if "_" in instance else instance
        await self.async_set_unique_id(mdns_id)
        self._abort_if_unique_id_configured()
        self._discovered_id = mdns_id
        self.context["title_placeholders"] = {"name": instance}
        return await self.async_step_user()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect cloud credentials, then mint the local token."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = user_input[CONF_EMAIL]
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
                if self._discovered_id is not None:
                    # Came from discovery: add exactly the discovered device.
                    chosen = next(
                        (d for d in self._devices if d.mdns_id == self._discovered_id),
                        None,
                    )
                    if chosen is None:
                        errors["base"] = "no_devices"
                    else:
                        result = await self._create_for(chosen, errors)
                        if result is not None:
                            return result
                elif not self._devices:
                    errors["base"] = "no_devices"
                elif len(self._devices) == 1:
                    result = await self._create_for(self._devices[0], errors)
                    if result is not None:
                        return result
                else:
                    return await self.async_step_device()

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL, default=self._email): str,
                vol.Required(CONF_PASSWORD): str,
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
                (d for d in self._devices if d.serial == user_input[CONF_SERIAL]),
                None,
            )
            if chosen is not None:
                result = await self._create_for(chosen, errors)
                if result is not None:
                    return result

        schema = vol.Schema(
            {
                vol.Required(CONF_SERIAL): vol.In(
                    {d.serial: f"{d.name} ({d.serial})" for d in self._devices}
                )
            }
        )
        return self.async_show_form(
            step_id="device", data_schema=schema, errors=errors
        )

    async def _create_for(
        self, device: SnooDevice, errors: dict[str, str]
    ) -> ConfigFlowResult | None:
        """Resolve ``device`` on the LAN, validate it, and create the entry.

        Returns a flow result on success; on a discovery/connection failure it
        records an error and returns None so the caller re-shows its form.
        """
        host = await async_resolve_host(self.hass, device.instance_name)
        if not host:
            LOGGER.debug("SNOO %s not found via mDNS", device.instance_name)
            errors["base"] = "cannot_connect"
            return None

        client = SnooLocalDevice(
            host=host,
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

        await self.async_set_unique_id(device.mdns_id)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=device.name,
            data={
                CONF_EMAIL: self._email,
                CONF_REFRESH_TOKEN: self._refresh_token,
                CONF_TOKEN: device.local_token,
                CONF_TOKEN_EXPIRY: device.token_expiry,
                CONF_CERT_FP: device.cert_fp,
                CONF_SERIAL: device.serial,
                CONF_INSTANCE: device.instance_name,
                CONF_SNI: device.sni,
            },
        )
