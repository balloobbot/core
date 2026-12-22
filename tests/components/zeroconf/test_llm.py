"""Tests for the zeroconf LLM tools."""

import socket
from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, MockUser
from zeroconf import DNSAddress, DNSPointer, DNSService, DNSText, const
from zeroconf.asyncio import AsyncServiceInfo

from homeassistant.components.zeroconf import DOMAIN, async_get_async_instance
from homeassistant.core import Context, HomeAssistant
from homeassistant.generated import zeroconf as zc_gen
from homeassistant.helpers import llm
from homeassistant.helpers.discovery_flow import DiscoveryKey
from homeassistant.setup import async_setup_component

TOOL_NAME = "zeroconf__get_discovered_services"
FAKE_TYPE = "_fakeservice._tcp.local."
HAP_TYPE = "_hap._tcp.local."


def _records(
    service_type: str, name: str, *, address: str | None, text: bytes = b""
) -> list[Any]:
    """Return the DNS records of a service."""
    full_name = f"{name}.{service_type}"
    records: list[Any] = [
        DNSPointer(
            service_type,
            const._TYPE_PTR,
            const._CLASS_IN,
            const._DNS_OTHER_TTL,
            full_name,
        ),
        DNSService(
            full_name,
            const._TYPE_SRV,
            const._CLASS_IN,
            const._DNS_OTHER_TTL,
            0,
            0,
            1234,
            f"{name}.local.",
        ),
        DNSText(full_name, const._TYPE_TXT, const._CLASS_IN, const._DNS_HOST_TTL, text),
    ]
    if address is not None:
        records.append(
            DNSAddress(
                f"{name}.local.",
                const._TYPE_A,
                const._CLASS_IN,
                const._DNS_HOST_TTL,
                socket.inet_aton(address),
            )
        )
    return records


@pytest.fixture
async def llm_api(
    hass: HomeAssistant, hass_admin_user: MockUser, mock_async_zeroconf: MagicMock
) -> llm.APIInstance:
    """Set up zeroconf with discovered services and return the LLM API."""
    instance = await async_get_async_instance(hass)
    instance.zeroconf.cache.async_add_records(
        [
            *_records(FAKE_TYPE, "foo", address="127.0.0.1", text=b"\x09model=one"),
            *_records(FAKE_TYPE, "Bar", address="127.0.0.2", text=b"\x09model=two"),
            *_records(HAP_TYPE, "bridge", address="127.0.0.3", text=b"\x09md=Bridge"),
            *_records("_notbrowsed._tcp.local.", "other", address="127.0.0.4"),
        ]
    )
    with (
        patch.dict(
            zc_gen.ZEROCONF,
            {
                FAKE_TYPE: [
                    {"domain": "all_fake"},
                    {"domain": "one_fake", "properties": {"model": "one"}},
                    {"domain": "bar_fake", "name": "bar*"},
                ],
                HAP_TYPE: [{"domain": "homekit_controller"}],
            },
            clear=True,
        ),
        patch.dict(
            zc_gen.HOMEKIT,
            {
                "Bridge": {"domain": "bridge_fake", "always_discover": True},
                "Lamp": {"domain": "lamp_fake", "always_discover": False},
            },
            clear=True,
        ),
    ):
        assert await async_setup_component(hass, DOMAIN, {DOMAIN: {}})
    assert await async_setup_component(hass, "llm", {})
    await hass.async_block_till_done()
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


async def test_get_discovered_services(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """Test the services with their integrations and setup state."""
    MockConfigEntry(
        domain="all_fake",
        entry_id="01J00000000000000000001001",
        discovery_keys=MappingProxyType(
            {
                DOMAIN: (
                    DiscoveryKey(
                        domain=DOMAIN, key=(FAKE_TYPE, f"foo.{FAKE_TYPE}"), version=1
                    ),
                )
            }
        ),
    ).add_to_hass(hass)

    assert (await _call(llm_api)).data == {
        "services": [
            {
                "name": "Bar",
                "type": FAKE_TYPE,
                "port": 1234,
                "ip_address": "127.0.0.2",
                "integrations": ["all_fake", "bar_fake"],
            },
            {
                "name": "foo",
                "type": FAKE_TYPE,
                "port": 1234,
                "ip_address": "127.0.0.1",
                "integrations": ["all_fake", "one_fake"],
                "config_entries": ["all_fake:1001"],
            },
            {
                "name": "bridge",
                "type": HAP_TYPE,
                "port": 1234,
                "ip_address": "127.0.0.3",
                "integrations": ["bridge_fake", "homekit_controller"],
            },
        ]
    }


@pytest.mark.parametrize("service_type", [HAP_TYPE, "_hap._tcp", "_HAP._tcp.local"])
async def test_get_discovered_services_of_type(
    llm_api: llm.APIInstance, service_type: str
) -> None:
    """Test the services of one service type."""
    result = await _call(llm_api, type=service_type)
    assert [service["name"] for service in result.data["services"]] == ["bridge"]


async def test_get_discovered_service_details(llm_api: llm.APIInstance) -> None:
    """Test the details of the services with a name."""
    assert (await _call(llm_api, name="bar")).data == {
        "services": [
            {
                "name": "Bar",
                "type": FAKE_TYPE,
                "port": 1234,
                "ip_address": "127.0.0.2",
                "integrations": ["all_fake", "bar_fake"],
                "hostname": "Bar.local.",
                "ip_addresses": ["127.0.0.2"],
                "properties": {"model": "two"},
            }
        ]
    }


async def test_unpaired_homekit_service(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """An unpaired device with a native integration has no second setup flow."""
    instance = await async_get_async_instance(hass)
    instance.zeroconf.cache.async_add_records(
        _records(HAP_TYPE, "lamp", address="127.0.0.6", text=b"\x07md=Lamp\x04sf=1")
    )
    result = await _call(llm_api, name="lamp")
    assert result.data["services"][0]["integrations"] == ["lamp_fake"]


async def test_named_lookup(hass: HomeAssistant, llm_api: llm.APIInstance) -> None:
    """Only look up the requested service, even when it does not answer."""
    instance = await async_get_async_instance(hass)
    instance.zeroconf.cache.async_add_records(
        [
            *_records(HAP_TYPE, "quiet", address=None),
            *_records(FAKE_TYPE, "other", address=None),
        ]
    )
    with patch.object(AsyncServiceInfo, "async_request", return_value=False) as request:
        result = await _call(llm_api, name="quiet")
    request.assert_awaited_once()
    assert result.data == {"services": [], "unresolved_services": 1}


async def test_get_discovered_services_lookup(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """Test the lookup of the services that the cache cannot resolve."""
    instance = await async_get_async_instance(hass)
    cache = instance.zeroconf.cache
    cache.async_add_records(
        [
            *_records(HAP_TYPE, "quiet", address=None),
            *_records(HAP_TYPE, "silent", address=None),
        ]
    )

    async def mock_request(
        service: AsyncServiceInfo, zeroconf: MagicMock, timeout: float
    ) -> bool:
        """Answer the lookup of the quiet service."""
        assert timeout == 3000
        if service.name != f"quiet.{HAP_TYPE}":
            return False
        cache.async_add_records(_records(HAP_TYPE, "quiet", address="127.0.0.5")[3:])
        return service.load_from_cache(zeroconf)

    with patch.object(AsyncServiceInfo, "async_request", new=mock_request):
        result = await _call(llm_api, type=HAP_TYPE)
    assert [
        (service["name"], service["ip_address"]) for service in result.data["services"]
    ] == [("bridge", "127.0.0.3"), ("quiet", "127.0.0.5")]
    assert result.data["unresolved_services"] == 1

    # All services resolve from the cache
    with patch.object(AsyncServiceInfo, "async_request") as mock_no_request:
        result = await _call(llm_api, type=FAKE_TYPE)
    assert len(mock_no_request.mock_calls) == 0
    assert "unresolved_services" not in result.data


async def test_get_discovered_services_by_host(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """Test a config entry that is configured with the address of a service."""
    MockConfigEntry(
        domain="manual_fake",
        entry_id="01J00000000000000000001001",
        data={"host": "127.0.0.3"},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="manual_fake",
        entry_id="01J00000000000000000001002",
        data={"url": "http://bar.local:8080"},
    ).add_to_hass(hass)

    result = await _call(llm_api)
    assert {
        service["name"]: service.get("config_entries")
        for service in result.data["services"]
    } == {
        "Bar": ["manual_fake:1002"],
        "foo": None,
        "bridge": ["manual_fake:1001"],
    }

    result = await _call(llm_api, unknown_only=True)
    assert [service["name"] for service in result.data["services"]] == ["foo"]


@pytest.mark.parametrize(
    ("tool_args", "error"),
    [
        (
            {"type": "_notbrowsed._tcp"},
            "No integration listens to the service type '_notbrowsed._tcp.local.', "
            "so Home Assistant does not browse it.",
        ),
        ({"name": "other"}, "No discovered service has the name 'other'."),
        (
            {"type": HAP_TYPE, "name": "foo"},
            "No discovered service has the name 'foo'.",
        ),
    ],
)
async def test_get_discovered_services_error(
    llm_api: llm.APIInstance, tool_args: dict[str, str], error: str
) -> None:
    """Test the errors."""
    result = await _call(llm_api, **tool_args)
    assert result.error
    assert result.data == {"error": error}


async def test_search_network_devices(
    hass: HomeAssistant, llm_api: llm.APIInstance
) -> None:
    """The combined search can find a name even when its address has expired."""
    instance = await async_get_async_instance(hass)
    instance.zeroconf.cache.async_add_records(
        _records(FAKE_TYPE, "Quiet", address=None)
    )
    with patch.object(AsyncServiceInfo, "async_request") as request:
        result = await llm_api.async_call_tool(
            llm.ToolInput("llm__search_network_devices", {"query": "qui"})
        )
    request.assert_not_called()
    assert result.data["sources"] == ["zeroconf"]
    assert result.data["total"] == 1
    assert result.data["matches"][0]["source"] == "zeroconf"
    assert result.data["matches"][0]["name"] == "Quiet"
    assert "ip_address" not in result.data["matches"][0]

    result = await llm_api.async_call_tool(
        llm.ToolInput("llm__search_network_devices", {"query": "ONE"})
    )
    assert [record["name"] for record in result.data["matches"]] == ["foo"]
