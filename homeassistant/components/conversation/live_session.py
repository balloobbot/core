"""LLM API and tools for a live session with a conversation entity."""

from typing import TYPE_CHECKING, override

import probatio

from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util.ulid import ulid_now

from .const import DOMAIN

if TYPE_CHECKING:
    from .models import LiveAudioOutput

LIVE_SESSION_PROMPT = (
    "You are in a live voice call with the user. "
    "Keep your answers short, as in a spoken conversation. "
    "The user can interrupt you. Then stop and listen, the call continues."
)


class LiveHangUpTool(llm.Tool):
    """Tool that lets a model end a live session."""

    name = "hang_up"
    description = (
        "End the voice call. Call it only after the user says goodbye or asks "
        "to end the call. Say goodbye before you call it."
    )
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


class LiveSessionAPI(llm.API):
    """LLM API of one live session.

    Each session has its own ID, so a chat log gets a new instance for a new
    session.
    """

    def __init__(self, hass: HomeAssistant, tools: list[llm.Tool]) -> None:
        """Initialize the API."""
        super().__init__(
            hass=hass, id=f"live_session_{ulid_now()}", name="Live session"
        )
        self._tools = tools

    @override
    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return the instance of the API."""
        return llm.APIInstance(
            api=self,
            api_prompt=LIVE_SESSION_PROMPT,
            llm_context=llm_context,
            tools=self._tools,
        )
