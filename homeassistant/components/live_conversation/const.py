"""Constants for the Live conversation integration."""

from typing import TYPE_CHECKING, Final

from homeassistant.util.hass_dict import HassKey

if TYPE_CHECKING:
    from homeassistant.helpers.entity_component import EntityComponent

    from .entity import LiveConversationEntity

DOMAIN: Final = "live_conversation"

DATA_COMPONENT: HassKey[EntityComponent[LiveConversationEntity]] = HassKey(DOMAIN)

LIVE_SESSION_PROMPT = (
    "You are in a live voice call with the user. "
    "Keep your answers short, as in a spoken conversation. "
    "The user can interrupt you. Then stop and listen, the call continues. "
    "Unless another instruction says when the call ends: end the call only "
    "after the user says goodbye or asks to end it. Then say goodbye and call "
    "the hang_up tool."
)

# Seconds that an entity has to return after the user ended a session
LIVE_SESSION_CLOSE_TIMEOUT = 5
