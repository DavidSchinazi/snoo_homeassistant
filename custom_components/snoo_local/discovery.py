"""mDNS resolution for the local SNOO integration.

A SNOO gets its LAN address from DHCP, so storing a fixed IP in the config
entry would silently break on a lease change. Instead the entry stores the
device's stable mDNS instance name (``Snoo_<id>``), and its current IP is
resolved from that — via Home Assistant's shared Zeroconf instance — at setup
and on every reconnect, so an address change self-heals.
"""

from __future__ import annotations

from homeassistant.components import zeroconf
from homeassistant.core import HomeAssistant
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncServiceInfo

SERVICE_TYPE = "_snoo._tcp.local."


async def async_resolve_host(
    hass: HomeAssistant, instance_name: str, timeout: float = 3.0
) -> str | None:
    """Resolve a SNOO's mDNS instance name to a current IP address.

    Returns the first IPv4 address advertised for
    ``<instance_name>._snoo._tcp.local.``, falling back to any address, or
    ``None`` if the device does not answer within ``timeout`` seconds (offline,
    or not on this network).
    """
    aiozc = await zeroconf.async_get_async_instance(hass)
    info = AsyncServiceInfo(SERVICE_TYPE, f"{instance_name}.{SERVICE_TYPE}")
    # python-zeroconf takes the timeout in milliseconds.
    if not await info.async_request(aiozc.zeroconf, timeout * 1000):
        return None
    addresses = info.parsed_addresses(IPVersion.V4Only) or info.parsed_addresses()
    return addresses[0] if addresses else None
