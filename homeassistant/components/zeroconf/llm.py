"""LLM tools for the zeroconf integration."""

import asyncio
from typing import cast, override

import probatio
from zeroconf import BadTypeInNameException, DNSPointer, current_time_millis
from zeroconf.asyncio import AsyncServiceInfo, IPVersion

from homeassistant.components.llm import LLMTools, discovery as llm_discovery
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from .const import CLASS_IN, DATA_DISCOVERY, DATA_INSTANCE, DOMAIN, TYPE_PTR
from .discovery import ZeroconfDiscovery, info_from_service

_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())
# Time to look up the services that the cache cannot resolve, in milliseconds.
# The address records of a device expire after 2 minutes, so the cache only
# resolves the devices that answered a query on the network in that time.
_LOOKUP_TIMEOUT = 3000


def _error_result(error: str) -> ToolResult:
    """Return an error ToolResult."""
    return ToolResult(data={"error": error}, error=True)


async def _async_get_services(
    hass: HomeAssistant, service_types: list[str], name: str | None
) -> tuple[list[AsyncServiceInfo], int]:
    """Return the discovered services of the service types.

    A service that the cache cannot resolve gets a lookup. The second value
    is the count of the services that did not answer.
    """
    services, lookups = _cached_services(hass, service_types, name)
    if not lookups:
        return services, 0

    zeroconf = hass.data[DATA_INSTANCE].zeroconf
    resolved = await asyncio.gather(
        *(service.async_request(zeroconf, _LOOKUP_TIMEOUT) for service in lookups)
    )
    services.extend(
        service
        for service, is_resolved in zip(lookups, resolved, strict=True)
        if is_resolved
    )
    return services, resolved.count(False)


def _cached_services(
    hass: HomeAssistant, service_types: list[str], name: str | None
) -> tuple[list[AsyncServiceInfo], list[AsyncServiceInfo]]:
    """Split cached services into resolved and incomplete records."""
    zeroconf = hass.data[DATA_INSTANCE].zeroconf
    now = current_time_millis()
    services: list[AsyncServiceInfo] = []
    lookups: list[AsyncServiceInfo] = []
    for service_type in service_types:
        for record in cast(
            list[DNSPointer],
            zeroconf.cache.async_all_by_details(service_type, TYPE_PTR, CLASS_IN),
        ):
            try:
                service = AsyncServiceInfo(record.name, record.alias)
            except BadTypeInNameException:
                continue
            if (
                name is not None
                and _instance_name(service).casefold() != name.casefold()
            ):
                continue
            if service.load_from_cache(zeroconf, now):
                services.append(service)
            else:
                lookups.append(service)
    return services, lookups


def _instance_name(service: AsyncServiceInfo) -> str:
    """Return the name of a service without its service type."""
    return service.name.removesuffix(f".{service.type}")


def _format_service(
    discovery: ZeroconfDiscovery,
    service: AsyncServiceInfo,
    setup_states: llm_discovery.SetupStates,
    *,
    details: bool,
) -> JsonObjectType:
    """Format a service for LLM consumption."""
    result: JsonObjectType = {
        "name": _instance_name(service),
        "type": service.type,
        "port": service.port,
    }
    if info := info_from_service(service):
        result["ip_address"] = str(info.ip_address)
    ip_addresses = [
        str(ip_address) for ip_address in service.ip_addresses_by_version(IPVersion.All)
    ]

    props = service.decoded_properties
    integrations = [
        domain
        for domain, _ in discovery.async_matching_domains(
            service.type, service.name, props
        )
    ]
    if integrations:
        result["integrations"] = list[JsonValueType](dict.fromkeys(integrations))
    result.update(
        setup_states.get((service.type, service.name), [*ip_addresses, service.server])
    )

    if details:
        result["hostname"] = service.server
        result["ip_addresses"] = list[JsonValueType](ip_addresses)
        result["properties"] = dict[str, JsonValueType](props)
    return result


class GetDiscoveredServicesTool(llm_discovery.NetworkDiscoveryTool):
    """LLM Tool to list the services discovered with zeroconf."""

    name = "zeroconf__get_discovered_services"
    title = "Get discovered zeroconf services"
    description = (
        "List the devices and services on the local network that Home Assistant "
        "discovered with zeroconf (mDNS), with their IP address and port. Use it "
        "to find a device on the network, to get the address of a device for a "
        "config flow, or to find out why a device is not discovered. Home "
        "Assistant only browses the service types that an integration listens "
        "to. A call can take 3 seconds, because Home Assistant looks up the "
        "services of which it does not know the address. 'unresolved_services' "
        "is the count of the services that did not answer and are left out.\n"
        "- 'integrations' are the integrations that can set up the service.\n"
        "- 'flow_ids' are config flows that wait for the user, pass one to "
        "config__configure_flow to set up the device.\n"
        "- 'config_entries' are the config entries that are set up from the "
        "service or configured with its address.\n"
        "- 'ignored_integrations' are the integrations for which the user "
        "ignored the discovery.\n"
        "Set 'name' to also get the hostname, all IP addresses and the "
        "properties (TXT records) of a service."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "type",
                description=(
                    "Only return services of this service type (e.g. "
                    "'_shelly._tcp.local.')."
                ),
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "name",
                description=(
                    "Only return the services with this name, with their details."
                ),
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "unknown_only",
                description="Whether to only return the services without a config entry.",
                default=False,
            ): cv.boolean,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the discovered services."""
        args = self.parameters(tool_input.tool_args)
        name: str | None = args.get("name")
        discovery = hass.data[DATA_DISCOVERY]

        service_types = list(discovery.zeroconf_types)
        if (service_type := args.get("type")) is not None:
            service_type = service_type.lower().rstrip(".").removesuffix(".local")
            service_type = f"{service_type}.local."
            if service_type not in discovery.zeroconf_types:
                return _error_result(
                    f"No integration listens to the service type '{service_type}', "
                    "so Home Assistant does not browse it."
                )
            service_types = [service_type]

        services, unresolved = await _async_get_services(hass, service_types, name)
        if name is not None and not services and not unresolved:
            return _error_result(f"No discovered service has the name '{name}'.")

        setup_states = llm_discovery.SetupStates(hass, DOMAIN)
        services.sort(key=lambda service: (service.type, service.name))
        formatted = [
            _format_service(discovery, service, setup_states, details=name is not None)
            for service in services
        ]
        if args["unknown_only"]:
            formatted = [
                service for service in formatted if "config_entries" not in service
            ]

        result: JsonObjectType = {"services": list[JsonValueType](formatted)}
        if unresolved:
            result["unresolved_services"] = unresolved
        return ToolResult(data=result)

    @override
    def async_discover(self, hass: HomeAssistant) -> list[JsonObjectType]:
        """Include advertised names even if their address records have expired."""
        discovery = hass.data[DATA_DISCOVERY]
        services, lookups = _cached_services(hass, list(discovery.zeroconf_types), None)
        setup_states = llm_discovery.SetupStates(hass, DOMAIN)
        records: list[JsonObjectType] = []
        for service in sorted(
            services + lookups, key=lambda service: (service.type, service.name)
        ):
            record = _format_service(discovery, service, setup_states, details=False)
            if service.server:
                record["hostname"] = service.server
            props = service.decoded_properties
            if model := props.get("model") or props.get("md"):
                record["model"] = model
            records.append(record)
        return records


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the zeroconf LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(tools=[GetDiscoveredServicesTool()])
