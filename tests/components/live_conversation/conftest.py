"""Test fixtures for the Live conversation integration."""

import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .common import MockLiveConversationEntity, async_setup_live_agent


@pytest.fixture
def mock_live_agent() -> MockLiveConversationEntity:
    """Mock live conversation entity."""
    return MockLiveConversationEntity()


@pytest.fixture
async def init_live_agent(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> MockConfigEntry:
    """Set up the mock live conversation entity."""
    assert await async_setup_component(hass, "homeassistant", {})
    return await async_setup_live_agent(hass, mock_live_agent)
