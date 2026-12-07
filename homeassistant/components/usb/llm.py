"""LLM tools for the usb integration."""

from typing import Any, override

import probatio

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    SHORT_ID_MIN_LENGTH,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
    format_short_ids,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from . import async_list_serial_ports
from .const import DOMAIN


def _format_port(
    port: dict[str, Any], short_entry_ids: dict[str, str]
) -> JsonObjectType:
    """Format a serial port for LLM consumption."""
    result: JsonObjectType = {"device": port["device"]}
    if port["resolved_device"] not in (None, port["device"]):
        result["resolved_device"] = port["resolved_device"]
    for key in ("description", "manufacturer", "serial_number", "vid", "pid"):
        if port.get(key) is not None:
            result[key] = port[key]
    if not port["present"]:
        result["present"] = False
    if port["matching_integrations"]:
        result["integrations"] = port["matching_integrations"]
    if port["discovery_flows"]:
        result["flow_ids"] = [
            f"{flow['domain']}:{flow['flow_id'][-SHORT_ID_MIN_LENGTH:]}"
            for flow in port["discovery_flows"]
        ]
    if port["consumers"]:
        result["used_by"] = [
            _format_consumer(consumer, short_entry_ids)
            for consumer in port["consumers"]
        ]
    return result


def _format_consumer(
    consumer: dict[str, Any], short_entry_ids: dict[str, str]
) -> JsonObjectType:
    """Format an integration or app that uses a serial port."""
    result: JsonObjectType = {
        "kind": consumer["kind"],
        "title": consumer["title"],
        "active": consumer["active"],
    }
    if consumer["domain"] is not None:
        result["integration"] = consumer["domain"]
    if short_id := short_entry_ids.get(consumer["config_entry_id"]):
        result["config_entry"] = short_id
    return result


class GetSerialPortsTool(Tool):
    """LLM Tool to list the serial ports."""

    name = "usb__get_serial_ports"
    title = "Get serial ports"
    description = (
        "List the serial ports of the Home Assistant system, such as USB radio "
        "sticks (Zigbee, Z-Wave, Thread), serial adapters and remote serial "
        "ports. Use it to get the 'device' path that a config flow asks for, "
        "and to find out which integration or app uses a port.\n"
        "- 'integrations' are the integrations that can set up the device.\n"
        "- 'flow_ids' are config flows that wait for the user, pass one to "
        "config__configure_flow to set up the device.\n"
        "- 'used_by' are the config entries and apps that are configured with "
        "the port, 'active' tells if they use it now.\n"
        "- 'present: false' means that a config entry or app is configured "
        "with the port, but the port is not connected."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema({})

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the serial ports."""
        try:
            ports = await async_list_serial_ports(hass, include_usage=True)
        except OSError as err:
            return ToolResult(
                data={"error": f"Failed to list the serial ports: {err}"}, error=True
            )

        short_entry_ids = format_short_ids(
            (entry.domain, entry.entry_id)
            for entry in hass.config_entries.async_entries(
                include_ignore=True, include_disabled=True
            )
        )
        return ToolResult(
            data={
                "serial_ports": list[JsonValueType](
                    _format_port(port, short_entry_ids) for port in ports
                )
            }
        )


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the usb LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetSerialPortsTool()])
