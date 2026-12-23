"""Tests for the zeroconf LLM tools."""

from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockUser
from zeroconf import ServiceInfo, Zeroconf
from zeroconf.asyncio import AsyncServiceInfo

from homeassistant.components.zeroconf import DOMAIN, async_get_async_instance
from homeassistant.components.zeroconf.llm import async_get_tools
from homeassistant.core import Context, HomeAssistant
from homeassistant.generated import zeroconf as zc_gen
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

pytestmark = pytest.mark.usefixtures("mock_async_zeroconf")

SERVICE_TYPE = "_fakeservice._tcp.local."
TOOL_NAME = "zeroconf__get_discovered_services"


@pytest.fixture
async def llm_api(hass: HomeAssistant, hass_admin_user: MockUser) -> llm.APIInstance:
    """Set up the Home Assistant API with Zeroconf."""
    with patch.dict(zc_gen.ZEROCONF, {SERVICE_TYPE: []}, clear=True):
        assert await async_setup_component(hass, DOMAIN, {DOMAIN: {}})
    assert await async_setup_component(hass, "llm", {})
    await hass.async_block_till_done()
    context = llm.LLMContext(
        platform="test",
        context=Context(user_id=hass_admin_user.id),
        language="*",
        assistant="conversation",
        device_id=None,
    )
    return await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, context)


async def test_tools(hass: HomeAssistant, llm_api: llm.APIInstance) -> None:
    """Only the Home Assistant API offers the scan."""
    assert TOOL_NAME in [tool.name for tool in llm_api.tools]
    assert async_get_tools(hass, llm_api.llm_context, llm.LLM_API_ASSIST) is None


async def test_cached_services(hass: HomeAssistant, llm_api: llm.APIInstance) -> None:
    """Return monitored services with their decoded TXT records."""
    instance = await async_get_async_instance(hass)
    service = ServiceInfo(
        SERVICE_TYPE,
        f"Speaker.{SERVICE_TYPE}",
        server="speaker.local.",
        addresses=["192.0.2.1"],
        port=1234,
        properties={"model": "test"},
    )
    other = ServiceInfo("_other._tcp.local.", "Other._other._tcp.local.")
    instance.zeroconf.cache.async_add_records(
        [
            service.dns_pointer(),
            service.dns_service(),
            service.dns_text(),
            *service.dns_addresses(),
            other.dns_pointer(),
        ]
    )
    with patch.object(AsyncServiceInfo, "async_request") as request:
        result = await llm_api.async_call_tool(llm.ToolInput(TOOL_NAME, {}))
    request.assert_not_called()
    assert result.data == {
        "services": [
            {
                "name": "Speaker",
                "type": SERVICE_TYPE,
                "port": 1234,
                "ip_address": "192.0.2.1",
                "properties": {"model": "test"},
            }
        ]
    }


async def test_resolve_services(hass: HomeAssistant, llm_api: llm.APIInstance) -> None:
    """Resolve missing addresses and count unanswered requests."""
    instance = await async_get_async_instance(hass)
    cache = instance.zeroconf.cache
    service = ServiceInfo(
        SERVICE_TYPE,
        f"Bridge.{SERVICE_TYPE}",
        server="bridge.local.",
        addresses=["192.0.2.2"],
        port=5678,
    )
    silent = ServiceInfo(SERVICE_TYPE, f"Silent.{SERVICE_TYPE}")
    cache.async_add_records([service.dns_pointer(), silent.dns_pointer()])

    async def mock_request(
        info: AsyncServiceInfo, zeroconf: Zeroconf, timeout: float
    ) -> bool:
        """Only the bridge answers."""
        assert timeout == 3000
        cache.async_add_records(
            [service.dns_service(), service.dns_text(), *service.dns_addresses()]
        )
        return info.load_from_cache(zeroconf)

    with patch.object(AsyncServiceInfo, "async_request", new=mock_request):
        result = await llm_api.async_call_tool(llm.ToolInput(TOOL_NAME, {}))
    assert result.data == {
        "services": [
            {
                "name": "Bridge",
                "type": SERVICE_TYPE,
                "port": 5678,
                "ip_address": "192.0.2.2",
                "properties": {},
            }
        ],
        "unresolved_services": 1,
    }
