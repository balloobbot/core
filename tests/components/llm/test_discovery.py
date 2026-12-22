"""Tests for the shared LLM discovery helper."""

from types import MappingProxyType
from typing import Any
from unittest.mock import Mock

from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from homeassistant.components.llm import discovery as llm_discovery
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_ZEROCONF,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.discovery_flow import DiscoveryKey

TEST_DOMAIN = "test"


class _DiscoveryFlow(ConfigFlow):
    """Config flow that waits for the user after a discovery."""

    async def async_step_zeroconf(self, discovery_info: Any) -> ConfigFlowResult:
        """Handle a discovery."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for the user."""
        return self.async_show_form(step_id="confirm")


def _keys(*keys: str | tuple[str, ...], domain: str = "zeroconf") -> MappingProxyType:
    """Return the discovery keys of a config entry."""
    return MappingProxyType(
        {domain: tuple(DiscoveryKey(domain=domain, key=key, version=1) for key in keys)}
    )


async def test_setup_states(hass: HomeAssistant) -> None:
    """Test the config flows, config entries and ignores of discoveries."""
    mock_integration(hass, MockModule(TEST_DOMAIN))
    mock_platform(hass, f"{TEST_DOMAIN}.config_flow", None)

    MockConfigEntry(
        domain=TEST_DOMAIN,
        entry_id="01J00000000000000000001001",
        discovery_keys=_keys(("_a._tcp.local.", "set_up"), ("_a._tcp.local.", "both")),
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="other",
        entry_id="01J00000000000000000001002",
        source=SOURCE_IGNORE,
        discovery_keys=_keys(("_a._tcp.local.", "both")),
    ).add_to_hass(hass)
    MockConfigEntry(
        domain=TEST_DOMAIN,
        entry_id="01J00000000000000000001003",
        discovery_keys=_keys("AA:BB", domain="bluetooth"),
    ).add_to_hass(hass)

    with mock_config_flow(TEST_DOMAIN, _DiscoveryFlow):
        flow = await hass.config_entries.flow.async_init(
            TEST_DOMAIN,
            context={
                "source": SOURCE_ZEROCONF,
                "discovery_key": DiscoveryKey(
                    domain="zeroconf", key=("_a._tcp.local.", "new"), version=1
                ),
            },
        )
        await hass.config_entries.flow.async_init(
            TEST_DOMAIN, context={"source": SOURCE_ZEROCONF}
        )

        zeroconf = llm_discovery.SetupStates(hass, "zeroconf")
        assert zeroconf.get(("_a._tcp.local.", "new")) == {
            "flow_ids": [f"{TEST_DOMAIN}:{flow['flow_id'][-4:]}"]
        }
        assert zeroconf.get(("_a._tcp.local.", "set_up")) == {
            "config_entries": [f"{TEST_DOMAIN}:1001"]
        }
        assert zeroconf.get(("_a._tcp.local.", "both")) == {
            "config_entries": [f"{TEST_DOMAIN}:1001"],
            "ignored_integrations": ["other"],
        }
        assert zeroconf.get(("_a._tcp.local.", "unknown")) == {}

        assert llm_discovery.SetupStates(hass, "bluetooth").get("AA:BB") == {
            "config_entries": [f"{TEST_DOMAIN}:1003"]
        }
        assert llm_discovery.SetupStates(hass, "ssdp").get("AA:BB") == {}


async def test_setup_states_hosts(hass: HomeAssistant) -> None:
    """Test the config entries that are configured with the host of a discovery."""
    for entry_id, data, discovery_keys in (
        ("1001", {"host": "192.168.1.5"}, _keys("by_key")),
        ("1002", {"ip_address": "192.168.1.6"}, MappingProxyType({})),
        ("1003", {"url": "http://Plug.local.:8080/api"}, MappingProxyType({})),
        ("1004", {"host": 1234, "other": "192.168.1.7"}, MappingProxyType({})),
    ):
        MockConfigEntry(
            domain=TEST_DOMAIN,
            entry_id=f"01J0000000000000000000{entry_id}",
            data=data,
            discovery_keys=discovery_keys,
        ).add_to_hass(hass)

    states = llm_discovery.SetupStates(hass, "zeroconf")
    assert states.get("by_key", ["192.168.1.5", None]) == {
        "config_entries": [f"{TEST_DOMAIN}:1001"]
    }
    assert states.get("other", ["192.168.1.6", "192.168.1.5"]) == {
        "config_entries": [f"{TEST_DOMAIN}:1002", f"{TEST_DOMAIN}:1001"]
    }
    assert states.get("other", ["plug.local", "PLUG"]) == {
        "config_entries": [f"{TEST_DOMAIN}:1003"]
    }
    assert states.get("other", ["192.168.1.7", "1234", ""]) == {}


async def test_search_network_devices(hass: HomeAssistant) -> None:
    """A shared IP address does not imply that two records refer to the same device."""
    dhcp = Mock(spec=llm_discovery.NetworkDiscoveryTool, integration="dhcp")
    dhcp.async_discover.return_value = [
        {"hostname": "lamp", "ip_address": "192.168.1.2", "devices": ["Kitchen light"]},
        {"hostname": "plug", "ip_address": "192.168.1.3"},
    ]
    ssdp = Mock(spec=llm_discovery.NetworkDiscoveryTool, integration="ssdp")
    ssdp.async_discover.return_value = [
        {"name": "Kitchen TV", "location": "http://192.168.1.2/description.xml"}
    ]
    tool = llm_discovery.SearchNetworkDevicesTool([dhcp, ssdp])
    context = llm.LLMContext(
        platform="test",
        context=None,
        language="*",
        assistant="conversation",
        device_id=None,
    )
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"query": "kitchen"}), context
    )
    assert result.data == {
        "sources": ["dhcp", "ssdp"],
        "total": 2,
        "matches": [
            {
                "source": "dhcp",
                "hostname": "lamp",
                "ip_address": "192.168.1.2",
                "devices": ["Kitchen light"],
            },
            {
                "source": "ssdp",
                "name": "Kitchen TV",
                "location": "http://192.168.1.2/description.xml",
            },
        ],
    }
    result = await tool.async_call(
        hass,
        llm.ToolInput(tool.name, {"query": "192.168.1.2", "unknown_only": True}),
        context,
    )
    assert result.data["total"] == 1
    assert result.data["matches"][0]["source"] == "ssdp"

    dhcp.async_discover.return_value = [
        {"hostname": f"device-{index}"} for index in range(20)
    ]
    result = await tool.async_call(hass, llm.ToolInput(tool.name, {}), context)
    assert result.data["total"] == 21
    assert len(result.data["matches"]) == 20
    assert result.data["next_offset"] == 20
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"offset": 20}), context
    )
    assert [record["source"] for record in result.data["matches"]] == ["ssdp"]
    assert "next_offset" not in result.data
