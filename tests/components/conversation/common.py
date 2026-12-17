"""Provide common tests tools for conversation."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    MockPlatform,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry, ConfigFlow
from homeassistant.const import MATCH_ALL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import MockAgent

TEST_DOMAIN = "test_live_agent"
LIVE_AGENT_ID = "conversation.live_agent"


def mock_conversation_agent_fixture_helper(hass: HomeAssistant) -> MockAgent:
    """Mock agent."""
    entry = MockConfigEntry(entry_id="mock-entry")
    entry.add_to_hass(hass)
    agent = MockAgent(entry.entry_id, ["smurfish"])
    conversation.async_set_agent(hass, entry, agent)
    return agent


class MockLiveConversationEntity(conversation.ConversationEntity):
    """Mock conversation entity that holds a live session with the handler of the test."""

    _attr_name = "Live Agent"
    _attr_supported_features = (
        conversation.ConversationEntityFeature.LIVE
        | conversation.ConversationEntityFeature.NO_TEXT
    )

    def __init__(self) -> None:
        """Initialize the entity."""
        self.live_session_handler: (
            Callable[[conversation.LiveSession, conversation.ChatLog], Awaitable[None]]
            | None
        ) = None

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    async def async_handle_live_session(
        self, session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session with the handler of the test."""
        assert self.live_session_handler is not None
        await self.live_session_handler(session, chat_log)


async def async_setup_live_agent(
    hass: HomeAssistant, entity: MockLiveConversationEntity
) -> MockConfigEntry:
    """Set up a live conversation entity with a config entry."""

    async def async_setup_entry_init(
        hass: HomeAssistant, config_entry: ConfigEntry
    ) -> None:
        """Set up test config entry."""
        await hass.config_entries.async_forward_entry_setups(
            config_entry, [Platform.CONVERSATION]
        )

    async def async_unload_entry_init(
        hass: HomeAssistant, config_entry: ConfigEntry
    ) -> None:
        """Unload test config entry."""
        await hass.config_entries.async_unload_platforms_or_raise(
            config_entry, [Platform.CONVERSATION]
        )

    async def async_setup_entry_platform(
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        """Set up test conversation platform via config entry."""
        async_add_entities([entity])

    mock_integration(
        hass,
        MockModule(
            TEST_DOMAIN,
            async_setup_entry=async_setup_entry_init,
            async_unload_entry=async_unload_entry_init,
        ),
    )
    mock_platform(
        hass,
        f"{TEST_DOMAIN}.conversation",
        MockPlatform(async_setup_entry=async_setup_entry_platform),
    )
    mock_platform(hass, f"{TEST_DOMAIN}.config_flow")

    config_entry = MockConfigEntry(domain=TEST_DOMAIN)
    config_entry.add_to_hass(hass)
    with mock_config_flow(TEST_DOMAIN, ConfigFlow):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    assert hass.states.get(LIVE_AGENT_ID)
    return config_entry
