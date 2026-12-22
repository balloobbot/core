"""Tests for the ssdp LLM tools."""

from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from homeassistant.components.ssdp import DOMAIN
from homeassistant.components.ssdp.const import SSDP_SCANNER
from homeassistant.core import EVENT_HOMEASSISTANT_STARTED, Context, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.setup import async_setup_component

from . import _ssdp_headers, init_ssdp_component

TOOL_NAME = "ssdp__get_discovered_devices"


@pytest.fixture
async def llm_api(
    hass: HomeAssistant,
    hass_admin_user: MockUser,
    aioclient_mock: AiohttpClientMocker,
) -> llm.APIInstance:
    """Set up ssdp with discovered devices and return the LLM API."""
    aioclient_mock.get(
        "http://1.1.1.1",
        text="""
<root>
  <device>
    <deviceType>Paulus</deviceType>
    <friendlyName>Bedroom TV</friendlyName>
    <manufacturer>Paulus Inc.</manufacturer>
    <modelName>TV 3000</modelName>
    <iconList><icon><url>/icon.png</url></icon></iconList>
  </device>
</root>
    """,
    )
    aioclient_mock.get("http://1.1.1.2", text="<root><device></device></root>")
    with (
        patch(
            "homeassistant.components.ssdp.async_get_ssdp",
            return_value={
                "mock-domain": [{"deviceType": "Paulus"}],
                "st-domain": [{"st": "mock-st"}],
            },
        ),
        patch("homeassistant.components.ssdp.scanner.discovery_flow.async_create_flow"),
    ):
        ssdp_listener = await init_ssdp_component(hass)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        for location, udn, st in (
            ("http://1.1.1.1", "uuid:mock-udn", "mock-st"),
            ("http://1.1.1.1", "uuid:mock-udn", "other-st"),
            ("http://1.1.1.2", "uuid:other-udn", "other-st"),
        ):
            ssdp_listener._on_search(
                _ssdp_headers(
                    {
                        "st": st,
                        "location": location,
                        "usn": f"{udn}::{st}",
                        "_source": "search",
                    }
                )
            )
        await hass.async_block_till_done(wait_background_tasks=True)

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
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """Test one row for each device, with its integrations and setup state."""
    MockConfigEntry(
        domain="mock-domain",
        entry_id="01J00000000000000000001001",
        discovery_keys=MappingProxyType(
            {DOMAIN: (DiscoveryKey(domain=DOMAIN, key="uuid:mock-udn", version=1),)}
        ),
    ).add_to_hass(hass)

    assert (await _call(llm_api)).data == {
        "devices": [
            {
                "udn": "uuid:mock-udn",
                "name": "Bedroom TV",
                "manufacturer": "Paulus Inc.",
                "model": "TV 3000",
                "location": "http://1.1.1.1",
                "integrations": ["mock-domain", "st-domain"],
                "config_entries": ["mock-domain:1001"],
            },
            {"udn": "uuid:other-udn", "location": "http://1.1.1.2"},
        ]
    }


async def test_get_discovered_device_details(llm_api: llm.APIInstance) -> None:
    """Test the details of a device."""
    assert (await _call(llm_api, udn="uuid:mock-udn")).data == {
        "devices": [
            {
                "udn": "uuid:mock-udn",
                "name": "Bedroom TV",
                "manufacturer": "Paulus Inc.",
                "model": "TV 3000",
                "location": "http://1.1.1.1",
                "integrations": ["mock-domain", "st-domain"],
                "service_types": ["mock-st", "other-st"],
                "description": {
                    "UDN": "uuid:mock-udn",
                    "deviceType": "Paulus",
                    "friendlyName": "Bedroom TV",
                    "manufacturer": "Paulus Inc.",
                    "modelName": "TV 3000",
                },
            }
        ]
    }


async def test_get_discovered_device_not_found(llm_api: llm.APIInstance) -> None:
    """Test a UDN that is not discovered."""
    result = await _call(llm_api, udn="uuid:unknown")
    assert result.error
    assert result.data == {"error": "No discovered device has the UDN 'uuid:unknown'."}


async def test_get_discovered_devices_by_host(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """Test a config entry that is configured with the address of a device."""
    MockConfigEntry(
        domain="manual_fake",
        entry_id="01J00000000000000000001001",
        data={"host": "1.1.1.2"},
    ).add_to_hass(hass)

    result = await _call(llm_api)
    assert [device.get("config_entries") for device in result.data["devices"]] == [
        None,
        ["manual_fake:1001"],
    ]


async def test_get_discovered_devices_without_description(
    hass: HomeAssistant,
    llm_api: llm.APIInstance,
    aioclient_mock: AiohttpClientMocker,
) -> None:
    """Test a device is listed without a request when it has no description yet."""
    scanner = hass.data[DOMAIN][SSDP_SCANNER]
    scanner._description_cache.uncache_description("http://1.1.1.1")
    requests = aioclient_mock.call_count

    result = await _call(llm_api)
    assert aioclient_mock.call_count == requests
    assert result.data["devices"][0] == {
        "udn": "uuid:mock-udn",
        "location": "http://1.1.1.1",
        "integrations": ["st-domain"],
    }
