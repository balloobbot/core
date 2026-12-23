"""LLM tools for the zeroconf integration."""

import asyncio
from typing import override

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from .const import DATA_DISCOVERY, DOMAIN
from .discovery import info_from_service

_LOOKUP_TIMEOUT = 3000  # milliseconds


class GetDiscoveredServicesTool(Tool):
    """List services discovered with Zeroconf."""

    name = "zeroconf__get_discovered_services"
    title = "Get discovered Zeroconf services"
    description = (
        "List local network services discovered by Home Assistant via Zeroconf "
        "(mDNS). Returns the name, service type, port, available IP address "
        "and TXT records as properties. "
        "Only service types monitored by Home Assistant are included. "
        "Lookups can take up to three seconds. The unresolved_services count "
        "shows how many services did not respond and were omitted."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=True
    )
    integration = DOMAIN

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the discovered services."""
        discovery = hass.data[DATA_DISCOVERY]
        services, pending = discovery.async_get_services_from_cache()
        unresolved = 0
        if pending:
            resolved = await asyncio.gather(
                *(
                    service.async_request(discovery.zeroconf, _LOOKUP_TIMEOUT)
                    for service in pending
                )
            )
            unresolved = resolved.count(False)
            services.extend(
                service
                for service, success in zip(pending, resolved, strict=True)
                if success
            )

        results: list[JsonValueType] = []
        for service in sorted(services, key=lambda item: (item.type, item.name)):
            item: JsonObjectType = {
                "name": service.name.removesuffix(f".{service.type}"),
                "type": service.type,
                "port": service.port,
                "properties": dict[str, JsonValueType](service.decoded_properties),
            }
            if info := info_from_service(service):
                item["ip_address"] = str(info.ip_address)
            results.append(item)

        data: JsonObjectType = {"services": results}
        if unresolved:
            data["unresolved_services"] = unresolved
        return ToolResult(data=data)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the zeroconf LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetDiscoveredServicesTool()])
