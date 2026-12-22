"""Tests for the dhcp LLM tools."""

from collections.abc import AsyncGenerator, Callable
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import aiodhcpwatcher
import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser

from homeassistant.components.dhcp import DOMAIN
from homeassistant.core import EVENT_HOMEASSISTANT_STARTED, Context, HomeAssistant
from homeassistant.helpers import device_registry as dr, llm
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.setup import async_setup_component

TOOL_NAME = "dhcp__get_discovered_devices"


@pytest.fixture
async def dhcp_request(
    hass: HomeAssistant,
) -> AsyncGenerator[Callable[[aiodhcpwatcher.DHCPRequest], None]]:
    """Set up dhcp and return the function that handles a DHCP request."""
    saved_callback: Callable[[aiodhcpwatcher.DHCPRequest], None] | None = None

    async def mock_start(
        callback: Callable[[aiodhcpwatcher.DHCPRequest], None],
        if_indexes: list[int] | None = None,
    ) -> None:
        nonlocal saved_callback
        saved_callback = callback

    with (
        patch("homeassistant.components.dhcp.aiodhcpwatcher.async_init"),
        patch("homeassistant.components.dhcp.aiodhcpwatcher.async_start", mock_start),
        patch("homeassistant.components.dhcp.DiscoverHosts"),
        patch(
            "homeassistant.components.dhcp.async_get_dhcp",
            return_value=[
                {"domain": "host_fake", "hostname": "happy*"},
                {"domain": "oui_fake", "macaddress": "444433*"},
                {"domain": "registered_fake", "registered_devices": True},
            ],
        ),
        patch("homeassistant.components.dhcp.discovery_flow.async_create_flow"),
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        assert saved_callback is not None
        yield saved_callback


@pytest.fixture
async def llm_api(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    dhcp_request: Callable[[aiodhcpwatcher.DHCPRequest], None],
) -> llm.APIInstance:
    """Return the Home Assistant LLM API."""
    assert await async_setup_component(hass, "llm", {})
    llm_context = llm.LLMContext(
        platform="test",
        context=Context(user_id=hass_admin_user.id),
        language="*",
        assistant="conversation",
        device_id=None,
    )
    return await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)


async def _call(llm_api: llm.APIInstance, **tool_args: Any) -> llm.ToolResult:
    """Call the tool."""
    return await llm_api.async_call_tool(
        llm.ToolInput(tool_name=TOOL_NAME, tool_args=tool_args)
    )


async def test_tools(llm_api: llm.APIInstance) -> None:
    """Test the Home Assistant API has the tool."""
    assert TOOL_NAME in [tool.name for tool in llm_api.tools]


async def test_get_discovered_devices(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    llm_api: llm.APIInstance,
    dhcp_request: Callable[[aiodhcpwatcher.DHCPRequest], None],
) -> None:
    """Test the devices with their integrations and setup state."""
    assert (await _call(llm_api)).data == {"devices": []}

    entry = MockConfigEntry(
        domain="registered_fake",
        entry_id="01J00000000000000000001001",
        discovery_keys=MappingProxyType(
            {DOMAIN: (DiscoveryKey(domain=DOMAIN, key="aabbccddeeff", version=1),)}
        ),
    )
    entry.add_to_hass(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_NETWORK_MAC, "aa:bb:cc:dd:ee:ff")},
        name="Kitchen plug",
    )

    dhcp_request(
        aiodhcpwatcher.DHCPRequest("192.168.1.20", "Happy", "44:44:33:11:23:12")
    )
    dhcp_request(aiodhcpwatcher.DHCPRequest("192.168.1.3", "plug", "AA:BB:CC:DD:EE:FF"))
    dhcp_request(aiodhcpwatcher.DHCPRequest("192.168.1.100", "", "12:34:56:78:9A:BC"))

    assert (await _call(llm_api)).data == {
        "devices": [
            {
                "mac_address": "AA:BB:CC:DD:EE:FF",
                "hostname": "plug",
                "ip_address": "192.168.1.3",
                "devices": ["Kitchen plug"],
                "integrations": ["registered_fake"],
                "config_entries": ["registered_fake:1001"],
            },
            {
                "mac_address": "44:44:33:11:23:12",
                "hostname": "Happy",
                "ip_address": "192.168.1.20",
                "integrations": ["host_fake", "oui_fake"],
            },
            {
                "mac_address": "12:34:56:78:9A:BC",
                "hostname": "",
                "ip_address": "192.168.1.100",
            },
        ]
    }


async def test_get_discovered_devices_by_host(
    hass: HomeAssistant,
    llm_api: llm.APIInstance,
    dhcp_request: Callable[[aiodhcpwatcher.DHCPRequest], None],
) -> None:
    """Test a config entry that is configured with the address of a device."""
    MockConfigEntry(
        domain="manual_fake",
        entry_id="01J00000000000000000001001",
        data={"host": "192.168.1.20"},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="manual_fake",
        entry_id="01J00000000000000000001002",
        data={"host": "printer.local"},
    ).add_to_hass(hass)

    dhcp_request(
        aiodhcpwatcher.DHCPRequest("192.168.1.20", "Happy", "44:44:33:11:23:12")
    )
    dhcp_request(
        aiodhcpwatcher.DHCPRequest("192.168.1.21", "Printer", "12:34:56:78:9A:BC")
    )
    dhcp_request(aiodhcpwatcher.DHCPRequest("192.168.1.22", "new", "12:34:56:78:9A:BD"))

    result = await _call(llm_api)
    assert [device.get("config_entries") for device in result.data["devices"]] == [
        ["manual_fake:1001"],
        ["manual_fake:1002"],
        None,
    ]

    assert (await _call(llm_api, unknown_only=True)).data == {
        "devices": [
            {
                "mac_address": "12:34:56:78:9A:BD",
                "hostname": "new",
                "ip_address": "192.168.1.22",
            }
        ]
    }
