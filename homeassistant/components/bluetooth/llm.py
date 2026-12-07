"""LLM tools for the bluetooth integration."""

import time
from typing import override

from habluetooth import BluetoothServiceInfoBleak
import probatio

from homeassistant.components.llm import LLMTools, discovery as llm_discovery
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from .api import _get_manager
from .const import DOMAIN

_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())


def _has_name(service_info: BluetoothServiceInfoBleak) -> bool:
    """Return if a device advertises a name, the address is the fallback."""
    return service_info.name.replace("-", ":").upper() != service_info.address.upper()


def _device_names(device_registry: dr.DeviceRegistry, address: str) -> list[str]:
    """Return the names of the Home Assistant devices with a Bluetooth address."""
    return [
        name
        for device in device_registry.async_get_devices(
            connections={(dr.CONNECTION_BLUETOOTH, address)}
        )
        if (name := device.name_by_user or device.name)
    ]


def _format_device(
    hass: HomeAssistant,
    service_info: BluetoothServiceInfoBleak,
    setup_states: dict[str | tuple[str, ...], JsonObjectType],
    *,
    details: bool,
) -> JsonObjectType:
    """Format a discovered device for LLM consumption."""
    manager = _get_manager(hass)
    device_registry = dr.async_get(hass)
    address = service_info.address

    result: JsonObjectType = {"address": address}
    if _has_name(service_info):
        result["name"] = service_info.name
    result["rssi"] = service_info.rssi
    if scanner := manager.async_scanner_by_source(service_info.source):
        scanner_names = _device_names(device_registry, scanner.source)
        result["scanner"] = scanner_names[0] if scanner_names else scanner.name
    if names := _device_names(device_registry, address):
        result["devices"] = list[JsonValueType](names)
    if integrations := manager.async_matching_domains(service_info):
        result["integrations"] = list[JsonValueType](sorted(integrations))
    result.update(setup_states.get(address, {}))

    if details:
        result["connectable"] = service_info.connectable
        result["seconds_since_last_seen"] = round(time.monotonic() - service_info.time)
        result["manufacturer_data"] = {
            str(manufacturer_id): data.hex()
            for manufacturer_id, data in service_info.manufacturer_data.items()
        }
        result["service_data"] = {
            service_uuid: data.hex()
            for service_uuid, data in service_info.service_data.items()
        }
        result["service_uuids"] = list[JsonValueType](service_info.service_uuids)
    return result


class GetDiscoveredDevicesTool(Tool):
    """LLM Tool to list the Bluetooth devices in range."""

    name = "bluetooth__get_discovered_devices"
    title = "Get discovered Bluetooth devices"
    description = (
        "List the Bluetooth devices in range of the Bluetooth adapters and "
        "proxies of Home Assistant, the strongest signal first, with their "
        "address, name, signal strength (rssi) and the scanner that receives "
        "them best. Use it to find a Bluetooth device, to check if a device is "
        "in range, or to find out why a device is not discovered. By default "
        "the list leaves out the devices that have no name, no Home Assistant "
        "device and no integration, 'other_devices' is their count.\n"
        "- 'devices' are the names of the Home Assistant devices with this "
        "address.\n"
        "- 'integrations' are the integrations that can set up the device.\n"
        "- 'flow_ids' are config flows that wait for the user, pass one to "
        "config__configure_flow to set up the device.\n"
        "- 'config_entries' are the config entries that the device is set up "
        "with.\n"
        "- 'ignored_integrations' are the integrations for which the user "
        "ignored the discovery.\n"
        "Set 'address' to also get the advertisement data of a device."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "address",
                description=(
                    "Only return the device with this address, with its details."
                ),
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "include_all",
                description=(
                    "Whether to include the devices that have no name, no Home "
                    "Assistant device and no integration."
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
        manager = _get_manager(hass)
        setup_states = llm_discovery.async_get_setup_states(hass, DOMAIN)

        if (address := args.get("address")) is not None:
            service_info = manager.async_last_service_info(address.upper(), False)
            if service_info is None:
                return ToolResult(
                    data={
                        "error": f"No discovered device has the address '{address}'."
                    },
                    error=True,
                )
            return ToolResult(
                data={
                    "devices": [
                        _format_device(hass, service_info, setup_states, details=True)
                    ]
                }
            )

        devices: list[JsonValueType] = []
        other_devices = 0
        for service_info in sorted(
            manager.async_discovered_service_info(False),
            key=lambda service_info: service_info.rssi,
            reverse=True,
        ):
            device = _format_device(hass, service_info, setup_states, details=False)
            # Only the address, the signal strength and the scanner are known
            if not args["include_all"] and device.keys() <= {
                "address",
                "rssi",
                "scanner",
            }:
                other_devices += 1
                continue
            devices.append(device)

        result: JsonObjectType = {"devices": devices}
        if other_devices:
            result["other_devices"] = other_devices
        return ToolResult(data=result)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the bluetooth LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetDiscoveredDevicesTool()])
