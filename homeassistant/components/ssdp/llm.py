"""LLM tools for the ssdp integration."""

from typing import override

import probatio

from homeassistant.components.llm import LLMTools, discovery as llm_discovery
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.helpers.service_info.ssdp import (
    ATTR_UPNP_FRIENDLY_NAME,
    ATTR_UPNP_MANUFACTURER,
    ATTR_UPNP_MODEL_NAME,
    SsdpServiceInfo,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from .const import DOMAIN, SSDP_SCANNER
from .scanner import Scanner

_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())
# Parts of the description that are large and do not identify the device
_SKIPPED_DESCRIPTION_KEYS = {"iconList", "serviceList", "deviceList"}


def _format_device(
    udn: str | None,
    discovery_infos: list[SsdpServiceInfo],
    setup_states: llm_discovery.SetupStates,
    *,
    details: bool,
) -> JsonObjectType:
    """Format the discovery_infos of a device for LLM consumption."""
    upnp = discovery_infos[0].upnp
    result: JsonObjectType = {"udn": udn}
    for key, upnp_key in (
        ("name", ATTR_UPNP_FRIENDLY_NAME),
        ("manufacturer", ATTR_UPNP_MANUFACTURER),
        ("model", ATTR_UPNP_MODEL_NAME),
    ):
        if value := upnp.get(upnp_key):
            result[key] = value
    result["location"] = discovery_infos[0].ssdp_location

    if integrations := {
        domain
        for discovery_info in discovery_infos
        for domain in discovery_info.x_homeassistant_matching_domains
    }:
        result["integrations"] = list[JsonValueType](sorted(integrations))
    result.update(
        setup_states.get(
            udn or "",
            [
                location
                for discovery_info in discovery_infos
                for location in discovery_info.ssdp_all_locations
            ],
        )
    )

    if details:
        result["service_types"] = list[JsonValueType](
            sorted({discovery_info.ssdp_st for discovery_info in discovery_infos})
        )
        result["description"] = {
            key: value
            for key, value in upnp.items()
            if key not in _SKIPPED_DESCRIPTION_KEYS
        }
    return result


class GetDiscoveredDevicesTool(llm_discovery.NetworkDiscoveryTool):
    """LLM Tool to list the devices discovered with SSDP."""

    name = "ssdp__get_discovered_devices"
    title = "Get discovered SSDP devices"
    description = (
        "List the devices on the local network that Home Assistant discovered "
        "with SSDP (UPnP), such as media players, TVs, routers and bridges, with "
        "their name, manufacturer, model and location URL. Use it to find a "
        "device on the network, to get the address of a device for a config "
        "flow, or to find out why a device is not discovered. The tool reads "
        "what Home Assistant has in memory and sends nothing on the network.\n"
        "- 'integrations' are the integrations that can set up the device.\n"
        "- 'flow_ids' are config flows that wait for the user, pass one to "
        "config__configure_flow to set up the device.\n"
        "- 'config_entries' are the config entries that are set up from the "
        "device or configured with its address.\n"
        "- 'ignored_integrations' are the integrations for which the user "
        "ignored the discovery.\n"
        "Set 'udn' to also get the service types and the UPnP description of a "
        "device."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "udn",
                description="Only return the device with this UDN, with its details.",
            ): _NON_EMPTY_STRING,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the discovered devices."""
        args = self.parameters(tool_input.tool_args)
        udn: str | None = args.get("udn")
        devices = self.async_discover(hass, udn)
        if udn is not None and not devices:
            return ToolResult(
                data={"error": f"No discovered device has the UDN '{udn}'."},
                error=True,
            )
        return ToolResult(data={"devices": list[JsonValueType](devices)})

    @override
    def async_discover(
        self, hass: HomeAssistant, udn: str | None = None
    ) -> list[JsonObjectType]:
        """List cached UPnP devices."""
        scanner: Scanner = hass.data[DOMAIN][SSDP_SCANNER]

        devices: dict[str | None, list[SsdpServiceInfo]] = {}
        for discovery_info in scanner.async_get_discovery_infos():
            devices.setdefault(discovery_info.ssdp_udn, []).append(discovery_info)
        setup_states = llm_discovery.SetupStates(hass, DOMAIN)
        return [
            _format_device(
                device_udn, discovery_infos, setup_states, details=udn is not None
            )
            for device_udn, discovery_infos in devices.items()
            if udn is None or device_udn == udn
        ]


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the ssdp LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetDiscoveredDevicesTool()])
