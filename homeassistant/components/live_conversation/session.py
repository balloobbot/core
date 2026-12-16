"""Live session with a live conversation entity."""

from collections.abc import AsyncIterable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Protocol, override

import probatio

from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util.ulid import ulid_now

from .const import DOMAIN, LIVE_SESSION_PROMPT

if TYPE_CHECKING:
    from homeassistant.components.tts import PcmFormat


class LiveAudioOutput(Protocol):
    """Destination for the speech of a live conversation entity."""

    hung_up: bool
    """True after async_hang_up was called, for example by a tool."""

    def async_start(self, pcm_format: PcmFormat) -> None:
        """Set the format of the raw PCM audio, once, before the first write."""

    def async_write(self, chunk: bytes) -> None:
        """Queue speech. It plays at real time, after the speech queued before."""

    def async_clear(self) -> int:
        """Drop the queued speech, for example when the user interrupts.

        Return the number of bytes that were dropped. Speech that the device
        of the user already has is not in the count.
        """

    def async_hang_up(self) -> None:
        """End the session. The audio of the user ends, the queued speech plays."""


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


@dataclass(slots=True)
class LiveSession:
    """A conversation in which the user and the entity hear each other all the time.

    The session has no turns. The audio of the user and the audio of the entity
    stay open until the session ends.
    """

    context: Context
    """Context of the session."""

    conversation_id: str | None
    """Unique identifier for the conversation."""

    device_id: str | None
    """Unique identifier for the device."""

    satellite_id: str | None
    """Unique identifier for the satellite."""

    language: str
    """Language of the session."""

    agent_id: str
    """Live conversation entity that holds the session."""

    input_format: PcmFormat
    """Format of the raw PCM audio of the user."""

    audio_input: AsyncIterable[bytes]
    """Audio of the user. It ends when the session ends."""

    audio_output: LiveAudioOutput
    """Where to send the speech of the entity."""

    llm_api: llm.API | None = None
    """API of the caller. Without it, the session has an API to hang up."""

    extra_system_prompt: str | None = None
    """Extra prompt to provide extra info to LLMs how to understand the session."""

    start_message: str | None = None
    """Message that the entity says first, for example to greet a caller.

    A model can say it in other words.
    """

    system_messages: AsyncIterable[str] | None = None
    """System messages for the model during the session.

    For example that nobody spoke for a time. The entity gives each one to its
    model, which decides what to say. It ends when the audio of the user ends.
    """

    def as_dict(self) -> dict[str, Any]:
        """Return the session as a dict."""
        return {
            "context": self.context.as_dict(),
            "conversation_id": self.conversation_id,
            "device_id": self.device_id,
            "satellite_id": self.satellite_id,
            "language": self.language,
            "agent_id": self.agent_id,
            "extra_system_prompt": self.extra_system_prompt,
            "input_format": asdict(self.input_format),
        }

    def get_llm_api(self, hass: HomeAssistant) -> llm.API:
        """Return the API to merge with the APIs that the user selected."""
        if self.llm_api is None:
            # A new ID for each session, so a chat log does not keep the tools
            # of an earlier session
            self.llm_api = llm.StaticAPI(
                hass=hass,
                id=f"live_session_{ulid_now()}",
                name="Live session",
                api_prompt=LIVE_SESSION_PROMPT,
                tools=[LiveHangUpTool(self.audio_output)],
            )
        return self.llm_api

    def as_llm_context(self, conversing_domain: str) -> llm.LLMContext:
        """Return the session as an LLM context."""
        return llm.LLMContext(
            platform=conversing_domain,
            context=self.context,
            language=self.language,
            # A live session uses the entities that are exposed to Assist
            assistant=conversation.DOMAIN,
            device_id=self.device_id,
            agent_id=self.agent_id,
        )
