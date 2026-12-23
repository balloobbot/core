"""LLM tools for the zeroconf integration."""

import asyncio
from typing import override

from zeroconf import BadTypeInNameException, Zeroconf, service_type_name
from zeroconf.asyncio import AsyncServiceBrowser, AsyncZeroconfServiceTypes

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
from .discovery import ZeroconfDiscovery, info_from_service

_SERVICE_TYPE_ENUMERATION = "_services._dns-sd._udp.local."
_BROWSE_SECONDS = 2
_LOOKUP_TIMEOUT = 3000  # milliseconds


async def _async_browse(zeroconf: Zeroconf, types: str | list[str]) -> set[str]:
    """Collect advertised names without starting integration setup flows."""
    listener = AsyncZeroconfServiceTypes()
    async with AsyncServiceBrowser(zeroconf, types, listener=listener):
        await asyncio.sleep(_BROWSE_SECONDS)
    return listener.found_services


async def _async_get_service_types(discovery: ZeroconfDiscovery) -> set[str]:
    """Browse additional service types for this scan only."""
    zeroconf = discovery.zeroconf
    advertised = await _async_browse(zeroconf, _SERVICE_TYPE_ENUMERATION)
    monitored = {name.lower() for name in discovery.zeroconf_types}
    extra: set[str] = set()
    # Some responders announce services but do not answer type enumeration.
    for name in advertised.union(zeroconf.cache.names()):
        name = name.lower()
        if name in monitored or not name.startswith("_") or name.count(".") != 3:
            continue
        # One invalid type would prevent the browser from starting.
        try:
            if service_type_name(name, strict=False) == name:
                extra.add(name)
        except BadTypeInNameException, IndexError:
            continue
    if extra:
        await _async_browse(zeroconf, sorted(extra))
    return monitored | extra


class GetDiscoveredServicesTool(Tool):
    """List services discovered with Zeroconf."""

    name = "zeroconf__get_discovered_services"
    title = "Get discovered Zeroconf services"
    description = (
        "Scan the local network for all advertised Zeroconf (mDNS) services, "
        "including types without a Home Assistant integration. Returns the name, "
        "service type, port, available IP address and TXT records as properties. "
        "A scan can take up to seven seconds. The unresolved_services count "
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
        service_types = await _async_get_service_types(discovery)
        services, pending = discovery.async_get_services_from_cache(service_types)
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
