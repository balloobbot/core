"""Tests for the bluetooth LLM tools."""

from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser
from pytest_homeassistant.components.bluetooth import (
    HCI0_SOURCE_ADDRESS,
    HCI1_SOURCE_ADDRESS,
    generate_advertisement_data,
    generate_ble_device,
    inject_advertisement_with_source,
)

from homeassistant.components.bluetooth import DOMAIN
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import device_registry as dr, llm
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.setup import async_setup_component

TOOL_NAME = "bluetooth__get_discovered_devices"
NAMED_ADDRESS = "44:44:33:11:23:12"
MATCHED_ADDRESS = "44:44:33:11:23:13"
SET_UP_ADDRESS = "44:44:33:11:23:14"
UNKNOWN_ADDRESS = "44:44:33:11:23:15"


@pytest.fixture
async def llm_api(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    device_registry: dr.DeviceRegistry,
    mock_bleak_scanner_start: MagicMock,
    mock_bluetooth_adapters: None,
) -> llm.APIInstance:
    """Set up bluetooth with discovered devices and return the LLM API."""
    with (
        patch(
            "homeassistant.components.bluetooth.async_get_bluetooth",
            return_value=[
                {"domain": "id_fake", "manufacturer_id": 123},
                {"domain": "name_fake", "local_name": "wohand*"},
            ],
        ),
        patch(
            "homeassistant.components.bluetooth.manager.discovery_flow.async_create_flow"
        ),
    ):
        assert await async_setup_component(hass, DOMAIN, {})
        await hass.async_block_till_done()
        assert await async_setup_component(hass, "llm", {})

        for address, name, rssi, manufacturer_data, source in (
            (NAMED_ADDRESS, "wohand_signal_100", -100, {}, HCI0_SOURCE_ADDRESS),
            (MATCHED_ADDRESS, None, -60, {123: b"abc"}, HCI1_SOURCE_ADDRESS),
            (SET_UP_ADDRESS, None, -80, {}, HCI0_SOURCE_ADDRESS),
            (UNKNOWN_ADDRESS, None, -50, {}, HCI0_SOURCE_ADDRESS),
        ):
            inject_advertisement_with_source(
                hass,
                generate_ble_device(address, name),
                generate_advertisement_data(
                    local_name=name,
                    manufacturer_data=manufacturer_data,
                    service_uuids=[],
                    rssi=rssi,
                ),
                source,
            )

    entry = MockConfigEntry(
        domain="set_up_fake",
        entry_id="01J00000000000000000001001",
        discovery_keys=MappingProxyType(
            {DOMAIN: (DiscoveryKey(domain=DOMAIN, key=SET_UP_ADDRESS, version=1),)}
        ),
    )
    entry.add_to_hass(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, SET_UP_ADDRESS)},
        name="Plant sensor",
    )
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, HCI1_SOURCE_ADDRESS)},
        name="Kitchen proxy",
    )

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
    llm_api: llm.APIInstance, register_hci0_scanner: None, register_hci1_scanner: None
) -> None:
    """Test the devices that have a name, a device or an integration."""
    assert (await _call(llm_api)).data == {
        "devices": [
            {
                "address": MATCHED_ADDRESS,
                "rssi": -60,
                "scanner": "Kitchen proxy",
                "integrations": ["id_fake"],
            },
            {
                "address": SET_UP_ADDRESS,
                "rssi": -80,
                "scanner": f"hci0 ({HCI0_SOURCE_ADDRESS})",
                "devices": ["Plant sensor"],
                "config_entries": ["set_up_fake:1001"],
            },
            {
                "address": NAMED_ADDRESS,
                "name": "wohand_signal_100",
                "rssi": -100,
                "scanner": f"hci0 ({HCI0_SOURCE_ADDRESS})",
                "integrations": ["name_fake"],
            },
        ],
        "other_devices": 1,
    }


async def test_get_all_discovered_devices(llm_api: llm.APIInstance) -> None:
    """Test the devices without a name, a device and an integration."""
    result = await _call(llm_api, include_all=True)
    assert "other_devices" not in result.data
    assert result.data["devices"][0] == {"address": UNKNOWN_ADDRESS, "rssi": -50}
    assert len(result.data["devices"]) == 4


async def test_get_discovered_device_details(llm_api: llm.APIInstance) -> None:
    """Test the details of a device."""
    result = await _call(llm_api, address=MATCHED_ADDRESS.lower())
    seconds = result.data["devices"][0].pop("seconds_since_last_seen")
    assert 0 <= seconds < 60
    assert result.data == {
        "devices": [
            {
                "address": MATCHED_ADDRESS,
                "rssi": -60,
                "integrations": ["id_fake"],
                "connectable": True,
                "manufacturer_data": {"123": "616263"},
                "service_data": {},
                "service_uuids": [],
            }
        ]
    }


async def test_get_discovered_device_not_found(llm_api: llm.APIInstance) -> None:
    """Test an address that is not discovered."""
    result = await _call(llm_api, address="AA:BB:CC:DD:EE:FF")
    assert result.error
    assert result.data == {
        "error": "No discovered device has the address 'AA:BB:CC:DD:EE:FF'."
    }
