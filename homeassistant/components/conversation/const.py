"""Const for conversation integration."""

from enum import IntFlag, StrEnum
from typing import TYPE_CHECKING, Final

from homeassistant.util.hass_dict import HassKey

if TYPE_CHECKING:
    from homeassistant.helpers.entity_component import EntityComponent

    from .entity import ConversationEntity

DOMAIN: Final = "conversation"
HOME_ASSISTANT_AGENT = "conversation.home_assistant"

DATA_COMPONENT: HassKey[EntityComponent[ConversationEntity]] = HassKey(DOMAIN)


class ConversationEntityFeature(IntFlag):
    """Supported features of the conversation entity."""

    CONTROL = 1
    AUDIO_INPUT = 2
    AUDIO_OUTPUT = 4
    LIVE = 8
    NO_TEXT = 16


LIVE_SESSION_PROMPT = (
    "You are in a live voice call with the user. "
    "Keep your answers short, as in a spoken conversation. "
    "The user can interrupt you. Then stop and listen, the call continues. "
    "Unless another instruction says when the call ends: end the call only "
    "after the user says goodbye or asks to end it. Then say goodbye and call "
    "the conversation__hang_up tool."
)

# Seconds that an entity has to return after the user ended a live session
LIVE_SESSION_CLOSE_TIMEOUT = 5

METADATA_CUSTOM_SENTENCE = "hass_custom_sentence"
METADATA_CUSTOM_FILE = "hass_custom_file"


class IntentSource(StrEnum):
    """Source of intents."""

    CONFIG = "config"
    TRIGGER = "trigger"


class ChatLogEventType(StrEnum):
    """Chat log event type."""

    INITIAL_STATE = "initial_state"
    CREATED = "created"
    UPDATED = "updated"
    DELETED = "deleted"
    CONTENT_ADDED = "content_added"


class ConversationService(StrEnum):
    """Store keys for conversation services."""

    PROCESS = "process"
    RELOAD = "reload"


class ConversationServiceArgument(StrEnum):
    """Store keys for conversation service arguments."""

    AGENT_ID = "agent_id"
    CONVERSATION_ID = "conversation_id"
    LANGUAGE = "language"
    TEXT = "text"
