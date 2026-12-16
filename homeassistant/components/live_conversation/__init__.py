"""Integration to hold live sessions with a live audio model."""

import logging

from homeassistant.components.conversation import ConversationTraceEventType
from homeassistant.components.conversation.trace import (  # pylint: disable=home-assistant-component-root-import
    ConversationTraceEvent,
    async_conversation_trace,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.typing import ConfigType

from .const import (
    DATA_COMPONENT,
    DOMAIN,
    LIVE_SESSION_CLOSE_TIMEOUT,
    LIVE_SESSION_PROMPT,
)
from .entity import LiveConversationEntity
from .session import LiveAudioOutput, LiveHangUpTool, LiveSession

__all__ = [
    "DOMAIN",
    "LIVE_SESSION_CLOSE_TIMEOUT",
    "LIVE_SESSION_PROMPT",
    "LiveAudioOutput",
    "LiveConversationEntity",
    "LiveHangUpTool",
    "LiveSession",
    "async_converse",
    "async_get_live_conversation_entity",
]

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Live conversation."""
    hass.data[DATA_COMPONENT] = EntityComponent[LiveConversationEntity](
        _LOGGER, DOMAIN, hass
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Set up a config entry."""
    if not await hass.data[DATA_COMPONENT].async_setup_entry(entry):
        raise ConfigEntryError(
            translation_domain=HOMEASSISTANT_DOMAIN,
            translation_key="platform_setup_failed",
            translation_placeholders={"platform": entry.domain, "domain": DOMAIN},
        )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Unload a config entry."""
    await hass.data[DATA_COMPONENT].async_unload_entry(entry)


@callback
def async_get_live_conversation_entity(
    hass: HomeAssistant, entity_id: str
) -> LiveConversationEntity | None:
    """Return the live conversation entity, or None if it is not loaded."""
    return hass.data[DATA_COMPONENT].get_entity(entity_id)


async def async_converse(hass: HomeAssistant, session: LiveSession) -> None:
    """Hold a live session with a live conversation entity.

    Returns when the session is over. Cancel it to close the session at once.
    """
    entity = async_get_live_conversation_entity(hass, session.agent_id)
    if entity is None:
        raise ValueError(f"Live conversation entity {session.agent_id} not found")

    entity.async_set_context(session.context)
    with async_conversation_trace() as trace:
        trace.add_event(
            ConversationTraceEvent(
                ConversationTraceEventType.ASYNC_PROCESS, session.as_dict()
            )
        )
        await entity.internal_async_handle_live_session(session)
