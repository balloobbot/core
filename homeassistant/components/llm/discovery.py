"""Shared helper for LLM tools that list discovered devices."""

from abc import abstractmethod
from collections.abc import Iterable
from typing import override
from urllib.parse import urlsplit

import probatio

from homeassistant.config_entries import SOURCE_IGNORE
from homeassistant.const import CONF_HOST, CONF_IP_ADDRESS, CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import (
    SHORT_ID_MIN_LENGTH,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
    format_short_ids,
)
from homeassistant.util.json import JsonObjectType, JsonValueType

from .const import DOMAIN

# Where a config entry keeps the address of the device that it connects to
_ADDRESS_KEYS = (CONF_HOST, CONF_IP_ADDRESS, CONF_URL)


def _normalize_host(value: object) -> str | None:
    """Return the host of an address or URL in a form to compare."""
    if not isinstance(value, str):
        return None
    if "://" in value:
        value = urlsplit(value).hostname or ""
    return value.strip().lower().rstrip(".").removesuffix(".local") or None


class SetupStates:
    """Setup state of the discoveries of a discovery integration.

    Reads the config flows in progress and the config entries one time, so a
    tool can get the state of many discoveries.
    """

    def __init__(self, hass: HomeAssistant, domain: str) -> None:
        """Index the config flows and the config entries."""
        self._states: dict[str | tuple[str, ...], dict[str, list[JsonValueType]]] = {}
        self._host_entries: dict[str, list[JsonValueType]] = {}

        for flow in hass.config_entries.flow.async_progress():
            if (key := flow["context"].get("discovery_key")) and key.domain == domain:
                self._add(
                    key.key,
                    "flow_ids",
                    f"{flow['handler']}:{flow['flow_id'][-SHORT_ID_MIN_LENGTH:]}",
                )

        entries = hass.config_entries.async_entries(
            include_ignore=True, include_disabled=True
        )
        short_ids = format_short_ids(
            (entry.domain, entry.entry_id) for entry in entries
        )
        for entry in entries:
            short_id = short_ids[entry.entry_id]
            for key in entry.discovery_keys.get(domain, ()):
                if entry.source == SOURCE_IGNORE:
                    self._add(key.key, "ignored_integrations", entry.domain)
                else:
                    self._add(key.key, "config_entries", short_id)
            for address_key in _ADDRESS_KEYS:
                if host := _normalize_host(entry.data.get(address_key)):
                    self._host_entries.setdefault(host, []).append(short_id)

    def _add(self, key: str | tuple[str, ...], field: str, value: str) -> None:
        """Add a value to a field of the state of a discovery."""
        self._states.setdefault(key, {}).setdefault(field, []).append(value)

    @callback
    def get(
        self, key: str | tuple[str, ...], hosts: Iterable[str | None] = ()
    ) -> JsonObjectType:
        """Return the setup state of a discovery.

        The state has the config flows that wait for the user, the config
        entries that are set up, and the integrations that ignore the
        discovery. A config entry is set up when it has the discovery key, or
        when it is configured with one of the hosts. The config tools accept
        the returned IDs.
        """
        found = self._states.get(key, {})
        state = dict[str, JsonValueType](found)
        config_entries = dict.fromkeys(found.get("config_entries", []))
        for host in hosts:
            if normalized := _normalize_host(host):
                config_entries.update(
                    dict.fromkeys(self._host_entries.get(normalized, []))
                )
        if config_entries:
            state["config_entries"] = list(config_entries)
        return state


_LIMIT = 20


class NetworkDiscoveryTool(Tool):
    """A discovery tool that provides cached records for network searches."""

    integration: str

    @abstractmethod
    def async_discover(self, hass: HomeAssistant) -> Iterable[JsonObjectType]:
        """Return cached discoveries without contacting the devices."""


class SearchNetworkDevicesTool(Tool):
    """Search discoveries from the tools available to this API."""

    name = "llm__search_network_devices"
    title = "Search discovered network devices"
    description = (
        "Start here to find a device on the local network by name, model, address "
        "or integration. Search cached DHCP, SSDP and Zeroconf records without "
        "scanning the network. A device can have multiple records. Use the "
        "source's discovery tool for details or to resolve a missing address."
    )
    integration = DOMAIN
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "query",
                description="Text to find, case-insensitive. Omit to list all.",
                default="",
            ): probatio.All(str, probatio.Strip),
            probatio.Optional(
                "unknown_only",
                description="Only show records without a linked device or config entry.",
                default=False,
            ): bool,
            probatio.Optional(
                "offset", description="Use next_offset to get more results.", default=0
            ): probatio.All(int, probatio.Range(min=0)),
        }
    )

    def __init__(self, sources: list[NetworkDiscoveryTool]) -> None:
        """Keep the discovery sources available to this API."""
        self.sources = sources

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return matching records with their source."""
        args = self.parameters(tool_input.tool_args)
        query = args["query"].casefold()
        offset = args["offset"]
        matches: list[JsonValueType] = []
        total = 0
        for source in self.sources:
            for record in source.async_discover(hass):
                if args["unknown_only"] and (
                    record.get("config_entries") or record.get("devices")
                ):
                    continue
                if query and not any(
                    query in value.casefold()
                    for field in record.values()
                    for value in (field if isinstance(field, list) else [field])
                    if isinstance(value, str)
                ):
                    continue
                if offset <= total < offset + _LIMIT:
                    matches.append({"source": source.integration, **record})
                total += 1
        result: JsonObjectType = {
            "sources": [source.integration for source in self.sources],
            "total": total,
            "matches": matches,
        }
        if offset + _LIMIT < total:
            result["next_offset"] = offset + _LIMIT
        return ToolResult(data=result)
