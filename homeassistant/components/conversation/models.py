"""Agent foundation for conversation integration."""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from homeassistant.core import Context
from homeassistant.helpers import intent, llm

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.components.tts import PcmFormat


@dataclass(frozen=True)
class AgentInfo:
    """Container for conversation agent info."""

    id: str
    name: str
    supports_streaming: bool
    supports_audio_input: bool = False
    supports_audio_output: bool = False
    supports_live: bool = False


@dataclass(frozen=True, slots=True)
class ConversationAudioInput:
    """Spoken audio of the user."""

    pcm_format: PcmFormat
    """Format of the raw PCM audio."""

    stream: AsyncIterable[bytes]
    """Audio chunks of the voice command, until the input ends.

    The agent finds the end of the command itself: the pipeline doesn't end the
    audio before.
    """

    async_end_input: Callable[[], None]
    """End the input once the agent no longer needs the audio.

    Satellites stop listening. Without it, the input ends with the first
    response audio or assistant content, or when the agent returns.
    """


class ConversationAudioOutput(Protocol):
    """Destination for the spoken response of an agent."""

    def async_set_response_audio_stream(
        self, pcm_format: PcmFormat, audio_stream: AsyncGenerator[bytes]
    ) -> None:
        """Set the raw PCM audio of the spoken response.

        Set it once per turn, with all speech of the response, also after
        tool calls.
        """


@dataclass(slots=True)
class ConversationInput:
    """User input to be processed."""

    text: str
    """User spoken text. Empty when the spoken audio is provided instead."""

    context: Context
    """Context of the request."""

    conversation_id: str | None
    """Unique identifier for the conversation."""

    device_id: str | None
    """Unique identifier for the device."""

    satellite_id: str | None
    """Unique identifier for the satellite."""

    language: str
    """Language of the request."""

    agent_id: str
    """Agent to use for processing."""

    extra_system_prompt: str | None = None
    """Extra prompt to provide extra info to LLMs how to understand the command."""

    audio: ConversationAudioInput | None = None
    """Spoken audio of the user, only for agents that support audio input.

    A successful turn adds the transcript to the chat log as user content, also
    after the response started. The chat log keeps it before the response, and
    satellites show it.
    """

    audio_output: ConversationAudioOutput | None = None
    """Where to send the spoken response, only for agents that support audio output."""

    def as_dict(self) -> dict[str, Any]:
        """Return input as a dict."""
        result: dict[str, Any] = {
            "text": self.text,
            "context": self.context.as_dict(),
            "conversation_id": self.conversation_id,
            "device_id": self.device_id,
            "satellite_id": self.satellite_id,
            "language": self.language,
            "agent_id": self.agent_id,
            "extra_system_prompt": self.extra_system_prompt,
        }
        if self.audio is not None:
            result["audio"] = {"pcm_format": asdict(self.audio.pcm_format)}
        return result

    def as_llm_context(self, conversing_domain: str) -> llm.LLMContext:
        """Return input as an LLM context."""
        return llm.LLMContext(
            platform=conversing_domain,
            context=self.context,
            language=self.language,
            assistant=DOMAIN,
            device_id=self.device_id,
            agent_id=self.agent_id,
        )


class LiveAudioOutput(Protocol):
    """Destination for the speech of a conversation entity in a live session."""

    def async_start(self, pcm_format: PcmFormat) -> None:
        """Set the format of the raw PCM audio, once, before the first write."""

    def async_write(self, chunk: bytes) -> None:
        """Queue speech. It plays at real time, after the speech queued before."""

    def async_clear(self) -> None:
        """Drop the queued speech, for example when the user interrupts."""


type LiveTurnRole = Literal["user", "assistant"]


def _ignore_turn(role: LiveTurnRole) -> None:
    """Ignore a turn signal."""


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
    """Conversation entity that holds the session."""

    input_format: PcmFormat
    """Format of the raw PCM audio of the user."""

    audio_input: AsyncIterable[bytes]
    """Audio of the user. It ends when the session must end."""

    audio_output: LiveAudioOutput
    """Where to send the speech of the entity."""

    llm_api: llm.API | None = None
    """API of the session, to merge with the APIs that the user selected."""

    extra_system_prompt: str | None = None
    """Extra prompt to provide extra info to LLMs how to understand the session."""

    greet: bool = False
    """The entity speaks first, for example to greet a caller."""

    start_message: str | None = None
    """Message that the entity says first, in place of a greeting."""

    async_turn_start: Callable[[LiveTurnRole], None] = _ignore_turn
    """Signal that the user or the entity starts to talk. Optional."""

    async_turn_end: Callable[[LiveTurnRole], None] = _ignore_turn
    """Signal that the user or the entity stops talking. Optional."""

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

    def as_llm_context(self, conversing_domain: str) -> llm.LLMContext:
        """Return the session as an LLM context."""
        return llm.LLMContext(
            platform=conversing_domain,
            context=self.context,
            language=self.language,
            assistant=DOMAIN,
            device_id=self.device_id,
            agent_id=self.agent_id,
        )


@dataclass(slots=True)
class ConversationResult:
    """Result of async_process."""

    response: intent.IntentResponse
    conversation_id: str | None = None
    continue_conversation: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Return result as a dict."""
        return {
            "response": self.response.as_dict(),
            "conversation_id": self.conversation_id,
            "continue_conversation": self.continue_conversation,
        }


class AbstractConversationAgent(ABC):
    """Abstract conversation agent."""

    @property
    @abstractmethod
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""

    @abstractmethod
    async def async_process(self, user_input: ConversationInput) -> ConversationResult:
        """Process a sentence."""

    async def async_reload(self, language: str | None = None) -> None:  # noqa: B027
        """Clear cached intents for a language."""

    async def async_prepare(self, language: str | None = None) -> None:  # noqa: B027
        """Load intents for a language."""
