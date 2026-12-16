"""Common code for tests with live conversation entities."""

from collections.abc import Awaitable, Callable

from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    MockPlatform,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from homeassistant.components.conversation import ChatLog
from homeassistant.components.live_conversation import (
    LiveConversationEntity,
    LiveSession,
)
from homeassistant.config_entries import ConfigEntry, ConfigFlow
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

TEST_DOMAIN = "test_live_agent"
LIVE_AGENT_ID = "live_conversation.live_agent"


class MockLiveConversationEntity(LiveConversationEntity):
    """Mock live conversation entity that holds a session with the handler of the test."""

    _attr_name = "Live Agent"

    def __init__(self) -> None:
        """Initialize the entity."""
        self.live_session_handler: (
            Callable[[LiveSession, ChatLog], Awaitable[None]] | None
        ) = None

    async def async_handle_live_session(
        self, session: LiveSession, chat_log: ChatLog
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
            config_entry, [Platform.LIVE_CONVERSATION]
        )

    async def async_unload_entry_init(
        hass: HomeAssistant, config_entry: ConfigEntry
    ) -> None:
        """Unload test config entry."""
        await hass.config_entries.async_unload_platforms_or_raise(
            config_entry, [Platform.LIVE_CONVERSATION]
        )

    async def async_setup_entry_platform(
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        async_add_entities: AddConfigEntryEntitiesCallback,
    ) -> None:
        """Set up test live conversation platform via config entry."""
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
        f"{TEST_DOMAIN}.live_conversation",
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
