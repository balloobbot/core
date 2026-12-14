"""LLM tools for a live session with a conversation entity."""

from typing import TYPE_CHECKING, override

import probatio

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN

if TYPE_CHECKING:
    from .models import LiveAudioOutput

LIVE_SESSION_PROMPT = (
    "You are in a live voice call with the user. "
    "Keep your answers short, as in a spoken conversation. "
    "The user can interrupt you. Then stop and listen, the call continues. "
    "Unless another instruction says when the call ends: end the call only "
    "after the user says goodbye or asks to end it. Then say goodbye and call "
    "the hang_up tool."
)

# Seconds that a conversation entity has to return after the user ended a session
LIVE_SESSION_CLOSE_TIMEOUT = 5


class LiveHangUpTool(llm.Tool):
    """Tool that lets a model end a live session."""

    name = "hang_up"
    description = "End the voice call. Speak your last words before you call it."
    parameters = probatio.Schema({})
    integration = DOMAIN

    def __init__(self, audio_output: LiveAudioOutput) -> None:
        """Initialize the tool."""
        self._audio_output = audio_output

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """End the session."""
        self._audio_output.async_hang_up()
        return llm.ToolResult(data={"success": True})
