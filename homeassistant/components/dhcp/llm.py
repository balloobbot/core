"""LLM tools for the dhcp integration."""

from typing import override

from cached_ipaddress import cached_ip_addresses
import probatio

from homeassistant.components.llm import LLMTools, discovery as llm_discovery
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from . import async_matching_domains
from .const import DOMAIN, HOSTNAME, IP_ADDRESS
from .models import DATA_DHCP


def _ip_address_order(ip_address: str) -> tuple[int, int]:
    """Return the sort key of an IP address."""
    if (made_ip_address := cached_ip_addresses(ip_address)) is None:
        return (0, 0)
    return (made_ip_address.version, int(made_ip_address))


class GetDiscoveredDevicesTool(llm_discovery.NetworkDiscoveryTool):
    """LLM Tool to list the devices discovered on the network."""

    name = "dhcp__get_discovered_devices"
    title = "Get discovered network devices"
    description = (
        "List the devices on the local network that Home Assistant knows, with "
        "their MAC address, hostname and IP address. Home Assistant learns them "
        "from DHCP requests, network scans, device trackers and its device "
        "registry, so a device can be missing and an IP address can be old. Use "
        "it to find a device on the network or to get the IP address of a device "
        "for a config flow.\n"
        "- 'devices' are the names of the Home Assistant devices with this MAC "
        "address.\n"
        "- 'integrations' are the integrations that can set up the device.\n"
        "- 'flow_ids' are config flows that wait for the user, pass one to "
        "config__configure_flow to set up the device.\n"
        "- 'config_entries' are the config entries that are set up from the "
        "device or configured with its address.\n"
        "- 'ignored_integrations' are the integrations for which the user "
        "ignored the discovery."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "unknown_only",
                description=(
                    "Whether to only return the devices without a Home Assistant "
                    "device and without a config entry."
                ),
                default=False,
            ): cv.boolean,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the discovered devices."""
        args = self.parameters(tool_input.tool_args)
        devices = self.async_discover(hass)
        if args["unknown_only"]:
            devices = [
                device
                for device in devices
                if not (device.get("devices") or device.get("config_entries"))
            ]
        return ToolResult(data={"devices": list[JsonValueType](devices)})

    @override
    def async_discover(self, hass: HomeAssistant) -> list[JsonObjectType]:
        """List cached DHCP records."""
        dhcp_data = hass.data[DATA_DHCP]
        device_registry = dr.async_get(hass)
        setup_states = llm_discovery.SetupStates(hass, DOMAIN)

        devices: list[JsonObjectType] = []
        for mac_address, data in sorted(
            dhcp_data.address_data.items(),
            key=lambda item: _ip_address_order(item[1][IP_ADDRESS]),
        ):
            formatted_mac = dr.format_mac(mac_address)
            device: JsonObjectType = {
                "mac_address": formatted_mac.upper(),
                "hostname": data[HOSTNAME],
                "ip_address": data[IP_ADDRESS],
            }
            if names := [
                device_entry.name_by_user or device_entry.name
                for device_entry in device_registry.async_get_devices(
                    connections={(dr.CONNECTION_NETWORK_MAC, formatted_mac)}
                )
            ]:
                device["devices"] = list[JsonValueType](names)
            if integrations := async_matching_domains(
                hass,
                dhcp_data.integration_matchers,
                mac_address,
                data[HOSTNAME].lower(),
            ):
                device["integrations"] = list[JsonValueType](sorted(integrations))
            device.update(
                setup_states.get(mac_address, [data[IP_ADDRESS], data[HOSTNAME]])
            )
            devices.append(device)
        return devices


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the dhcp LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetDiscoveredDevicesTool()])
