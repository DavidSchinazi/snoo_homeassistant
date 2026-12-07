"""Config flow for the local SNOO integration.

Mirrors the core ``snoo`` integration's hub model: one entry per Happiest Baby
account. The username and password are stored and used to authenticate at every
startup (and re-collected by a reauth step when they stop working). The entry
owns every SNOO on that account — so, since prod and debug units can live on
separate accounts, signing in with one account never touches another's devices.
Local tokens, cert fingerprints and mDNS names are fetched fresh from the cloud
at setup, never persisted.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import DOMAIN, LOGGER
from .snoo_local import SnooAuthError, SnooDevice, cognito_login, fetch_devices


class SnooLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for a locally-controlled SNOO account."""

    VERSION = 1

    def __init__(self) -> None:
        self._username: str = ""
        self._password: str = ""
        self._devices: list[SnooDevice] = []

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle a SNOO discovered on the LAN via mDNS.

        We can't tell which Happiest Baby account owns the device without signing
        in, so clicking "Add" just opens the normal account ("hub") login form;
        that entry then owns this SNOO and any other SNOO on the same account.
        """
        instance = discovery_info.name.split(".", 1)[0]  # e.g. "Snoo_3286"
        mdns_id = instance.rsplit("_", 1)[-1] if "_" in instance else instance

        # If a hub already manages a SNOO whose serial starts with this id, it's
        # already set up — don't surface a discovery card for it.
        registry = dr.async_get(self.hass)
        for device in registry.devices.values():
            if any(
                domain == DOMAIN and identifier[:4] == mdns_id
                for domain, identifier in device.identifiers
            ):
                return self.async_abort(reason="already_configured")

        # Dedupe repeated announcements of the same device into one flow.
        await self.async_set_unique_id(mdns_id)
        self.context["title_placeholders"] = {"name": instance}
        return await self.async_step_user()

    async def _async_login(self, errors: dict[str, str]) -> bool:
        """Authenticate and load the account's devices. True on success."""
        try:
            auth = await self.hass.async_add_executor_job(
                cognito_login, self._username, self._password
            )
            self._devices = await self.hass.async_add_executor_job(
                fetch_devices, auth["IdToken"]
            )
        except SnooAuthError as err:
            LOGGER.debug("SNOO cloud auth failed: %s", err)
            errors["base"] = "invalid_auth"
            return False
        return True

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in to the account; the entry then owns all its SNOOs."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            self._password = user_input[CONF_PASSWORD]
            if await self._async_login(errors):
                if not self._devices:
                    errors["base"] = "no_devices"
                else:
                    await self.async_set_unique_id(self._username.lower())
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=self._username,
                        data={
                            CONF_USERNAME: self._username,
                            CONF_PASSWORD: self._password,
                        },
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=self._username): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    # -- Reauth: re-collect the password, mirroring the core integration -----

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth after the stored credentials stop working."""
        self._username = entry_data[CONF_USERNAME]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again and update the entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            if await self._async_login(errors):
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_PASSWORD: self._password},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={CONF_USERNAME: self._username},
            errors=errors,
        )
