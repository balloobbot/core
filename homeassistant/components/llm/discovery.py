"""Shared helper for LLM tools that list discovered devices."""

from collections import defaultdict

from homeassistant.config_entries import SOURCE_IGNORE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import SHORT_ID_MIN_LENGTH, format_short_ids
from homeassistant.util.json import JsonObjectType, JsonValueType


@callback
def async_get_setup_states(
    hass: HomeAssistant, domain: str
) -> dict[str | tuple[str, ...], JsonObjectType]:
    """Return the setup state of the discoveries of a discovery integration.

    The result maps the key of a discovery key to the config flows that wait
    for the user, the config entries that are set up, and the integrations
    that ignore the discovery. The config tools accept the returned IDs.
    """
    states: defaultdict[
        str | tuple[str, ...], defaultdict[str, list[JsonValueType]]
    ] = defaultdict(lambda: defaultdict(list))
    for flow in hass.config_entries.flow.async_progress():
        if (key := flow["context"].get("discovery_key")) and key.domain == domain:
            states[key.key]["flow_ids"].append(
                f"{flow['handler']}:{flow['flow_id'][-SHORT_ID_MIN_LENGTH:]}"
            )

    entries = hass.config_entries.async_entries(
        include_ignore=True, include_disabled=True
    )
    short_ids = format_short_ids((entry.domain, entry.entry_id) for entry in entries)
    for entry in entries:
        for key in entry.discovery_keys.get(domain, ()):
            if entry.source == SOURCE_IGNORE:
                states[key.key]["ignored_integrations"].append(entry.domain)
            else:
                states[key.key]["config_entries"].append(short_ids[entry.entry_id])

    return {key: dict[str, JsonValueType](state) for key, state in states.items()}
