"""Live sessions on the OpenAI Realtime API."""

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from dataclasses import dataclass, field
import json
from time import monotonic
from typing import Any, Final

import audioop  # pylint: disable=deprecated-module
from openai import Omit, omit
from openai.resources.realtime.realtime import AsyncRealtimeConnection
from openai.types.realtime import (
    ConversationItemInputAudioTranscriptionCompletedEvent,
    ConversationItemInputAudioTranscriptionFailedEvent,
    ConversationItemParam,
    InputAudioBufferCommittedEvent,
    InputAudioBufferSpeechStartedEvent,
    RealtimeErrorEvent,
    RealtimeFunctionToolParam,
    RealtimeResponseCreateParamsParam,
    RealtimeServerEvent,
    RealtimeSessionCreateRequestParam,
    ResponseAudioDeltaEvent,
    ResponseAudioTranscriptDeltaEvent,
    ResponseAudioTranscriptDoneEvent,
    ResponseCreatedEvent,
    ResponseDoneEvent,
)

from homeassistant.components import conversation, tts
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.json import json_dumps

from .const import LOGGER
from .entity import _format_tool

# The Realtime API only takes and gives PCM audio at 24 kHz, 16-bit mono
LIVE_SAMPLE_RATE: Final = 24000
LIVE_SAMPLE_WIDTH = 2
LIVE_OUTPUT_FORMAT = tts.PcmFormat(
    sample_rate=LIVE_SAMPLE_RATE, sample_width=LIVE_SAMPLE_WIDTH, channels=1
)

# The Realtime API does not transcribe the audio of the user itself
LIVE_TRANSCRIPTION_MODEL = "gpt-transcribe"

# OpenAI recommends to start with low for a voice agent
LIVE_REASONING_EFFORT: Final = "low"

# Instructions that make the model speak first in a live session
LIVE_START_MESSAGE_PROMPT = (
    "The call has started. Say this message to the user, word for word, and "
    "say nothing else:\n{message}"
)

# Audio of the user in one event to the API. The pipeline sends chunks of 10 ms.
MS_PER_AUDIO_CHUNK = 40

# Seconds to wait for the connection to the Realtime API
CONNECT_TIMEOUT = 10

# Seconds a live session waits for the model to finish after the input ended
LIVE_FINISH_TIMEOUT = 20

# Seconds that content of the model waits for the transcript of the user that
# spoke before it. The transcript comes from another model than the response.
TRANSCRIPT_TIMEOUT = 3

# Seconds to wait for the audio of the user to end after a tool call. A tool
# can hang up, and the audio then ends a moment after the tool returns.
HANG_UP_GRACE = 0.1

# The API reports an error in a command with the ID of that command
SESSION_UPDATE_EVENT_ID = "session_update"

ERROR_TALKING_TO_OPENAI = "Error talking to OpenAI"


@dataclass(slots=True)
class _UserSpeech:
    """Speech of the user. Its transcript comes later."""

    transcript: str | None = None
    transcribed: asyncio.Event = field(default_factory=asyncio.Event)
    added: bool = False


@dataclass(slots=True)
class _AssistantSpeech:
    """Speech of the model."""

    transcript: str


@dataclass(slots=True)
class _ToolCalls:
    """Tool calls of one response of the model."""

    tool_calls: list[llm.ToolInput]
    spoke: bool
    """If the model also spoke in the response."""


@dataclass(slots=True)
class _QueuedSpeech:
    """Speech of the model that the audio output did not play to its end."""

    item_id: str
    content_index: int
    starts_at: float
    """Monotonic time at which the audio output starts to play it."""
    seconds: float = 0.0

    @property
    def ends_at(self) -> float:
        """Return the monotonic time at which the audio output played all of it."""
        return self.starts_at + self.seconds


class OpenAILiveSession:
    """A conversation without turns, on one connection to the Realtime API."""

    def __init__(
        self,
        hass: HomeAssistant,
        chat_log: conversation.ChatLog,
        agent_id: str,
        session: conversation.LiveSession,
        voice: str,
    ) -> None:
        """Initialize the session."""
        input_format = session.input_format
        if input_format.sample_width != LIVE_SAMPLE_WIDTH or input_format.channels != 1:
            raise HomeAssistantError("The audio of the user must be 16-bit mono PCM")
        self._hass = hass
        self._chat_log = chat_log
        self._agent_id = agent_id
        self._session = session
        self._voice = voice
        self._input_ended = asyncio.Event()
        # Set while the model does not respond and the chat log is up to date
        self._idle = asyncio.Event()
        self._idle.set()
        self._response_expected = False
        self._response_id: str | None = None
        self._interrupted_response_id: str | None = None
        self._queued_speech: list[_QueuedSpeech] = []
        self._user_speech: dict[str, _UserSpeech] = {}
        self._assistant_transcripts: dict[tuple[str, int], str] = {}
        # Content for the chat log, in the order of the conversation
        self._content: asyncio.Queue[_UserSpeech | _AssistantSpeech | _ToolCalls] = (
            asyncio.Queue()
        )
        self._content_count = 0

    async def async_run(self, connection: AsyncRealtimeConnection) -> None:
        """Hold the session until the input ends and the model is done."""
        await connection.session.update(
            session=self._session_config(), event_id=SESSION_UPDATE_EVENT_ID
        )
        for item in _history_items(self._chat_log.content[1:]):
            await connection.conversation.item.create(item=item)
        self._session.audio_output.async_start(LIVE_OUTPUT_FORMAT)
        if start_message := self._session.start_message:
            # The model only speaks after input
            await self._async_create_response(
                connection,
                {
                    "instructions": LIVE_START_MESSAGE_PROMPT.format(
                        message=start_message
                    ),
                    "tool_choice": "none",
                },
            )

        sender = self._hass.async_create_task(
            self._async_send_audio(connection), "openai_live_audio"
        )
        receiver = self._hass.async_create_task(
            self._async_receive(connection), "openai_live_receive"
        )
        writer = self._hass.async_create_task(
            self._async_write_chat_log(connection), "openai_live_chat_log"
        )
        tasks = (sender, receiver, writer)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if self._input_ended.is_set() and not (receiver.done() or writer.done()):
                # The model can still say goodbye
                with suppress(TimeoutError):
                    async with asyncio.timeout(LIVE_FINISH_TIMEOUT):
                        idle = self._hass.async_create_task(self._idle.wait())
                        try:
                            await asyncio.wait(
                                (receiver, writer, idle),
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            idle.cancel()
            for task in tasks:
                if task.done():
                    # Raise its error
                    task.result()
            if receiver.done() and not self._input_ended.is_set():
                # The connection closed without an error
                raise HomeAssistantError(ERROR_TALKING_TO_OPENAI)
        finally:
            for task in tasks:
                task.cancel()
            # The tasks that ended raised their error above
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._async_add_remaining_speech()

    def _session_config(self) -> RealtimeSessionCreateRequestParam:
        """Create the configuration of the Realtime session."""
        config = RealtimeSessionCreateRequestParam(
            type="realtime",
            output_modalities=["audio"],
            audio={
                "input": {
                    "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE},
                    "transcription": {"model": LIVE_TRANSCRIPTION_MODEL},
                    "turn_detection": {
                        "type": "server_vad",
                        "create_response": True,
                        "interrupt_response": True,
                    },
                },
                "output": {
                    "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE},
                    "voice": self._voice,
                },
            },
            reasoning={"effort": LIVE_REASONING_EFFORT},
        )
        if isinstance(prompt := self._chat_log.content[0], conversation.SystemContent):
            config["instructions"] = prompt.content
        if llm_api := self._chat_log.llm_api:
            config["tools"] = [
                _format_live_tool(tool, llm_api.custom_serializer)
                for tool in llm_api.tools
            ]
            config["tool_choice"] = "auto"
        return config

    async def _async_create_response(
        self,
        connection: AsyncRealtimeConnection,
        response: RealtimeResponseCreateParamsParam | Omit = omit,
    ) -> None:
        """Ask the model to respond."""
        self._response_expected = True
        self._async_update_idle()
        await connection.response.create(response=response)

    @callback
    def _async_update_idle(self) -> None:
        """Set if the session can end when the input ended."""
        if self._response_expected or self._content_count:
            self._idle.clear()
        else:
            self._idle.set()

    async def _async_send_audio(self, connection: AsyncRealtimeConnection) -> None:
        """Send the audio of the user until it ends."""
        sample_rate = self._session.input_format.sample_rate
        bytes_per_chunk = (
            LIVE_SAMPLE_RATE * LIVE_SAMPLE_WIDTH * MS_PER_AUDIO_CHUNK // 1000
        )
        buffer = bytearray()
        state = None
        async for chunk in self._session.audio_input:
            if sample_rate != LIVE_SAMPLE_RATE:
                chunk, state = audioop.ratecv(
                    chunk, LIVE_SAMPLE_WIDTH, 1, sample_rate, LIVE_SAMPLE_RATE, state
                )
            buffer += chunk
            while len(buffer) >= bytes_per_chunk:
                await connection.input_audio_buffer.append(
                    audio=base64.b64encode(buffer[:bytes_per_chunk]).decode()
                )
                del buffer[:bytes_per_chunk]
        self._input_ended.set()

    async def _async_receive(self, connection: AsyncRealtimeConnection) -> None:
        """Handle the events of the API until the connection closes."""
        async for event in connection:
            await self._async_handle_event(connection, event)

    async def _async_handle_event(
        self, connection: AsyncRealtimeConnection, event: RealtimeServerEvent
    ) -> None:
        """Handle an event of the API."""
        if isinstance(event, ResponseAudioDeltaEvent):
            if event.response_id != self._interrupted_response_id:
                self._async_write_speech(event)
            return
        LOGGER.debug("Received event: %s", event.type)
        if isinstance(event, ResponseAudioTranscriptDeltaEvent):
            key = (event.item_id, event.content_index)
            self._assistant_transcripts[key] = (
                self._assistant_transcripts.get(key, "") + event.delta
            )
        elif isinstance(event, ResponseAudioTranscriptDoneEvent):
            # Also sent for a response that the user interrupted
            transcript = self._assistant_transcripts.pop(
                (event.item_id, event.content_index), ""
            )
            self._async_queue_assistant_speech(event.transcript or transcript)
        elif isinstance(event, InputAudioBufferSpeechStartedEvent):
            await self._async_interrupt(connection)
        elif isinstance(event, InputAudioBufferCommittedEvent):
            # The server found the end of a turn of the user. It now starts a
            # response, and transcribes the turn at the same time.
            self._response_expected = True
            self._user_speech[event.item_id] = speech = _UserSpeech()
            self._async_queue_content(speech)
        elif isinstance(event, ConversationItemInputAudioTranscriptionCompletedEvent):
            self._async_set_user_transcript(event.item_id, event.transcript)
        elif isinstance(event, ConversationItemInputAudioTranscriptionFailedEvent):
            LOGGER.debug("No transcript of the user: %s", event.error.message)
            self._async_set_user_transcript(event.item_id, None)
        elif isinstance(event, ResponseCreatedEvent):
            self._response_id = event.response.id
            self._response_expected = True
            self._async_update_idle()
        elif isinstance(event, ResponseDoneEvent):
            self._async_handle_response_done(event)
        elif isinstance(event, RealtimeErrorEvent):
            if event.error.event_id == SESSION_UPDATE_EVENT_ID:
                # The session has no prompt and no tools
                raise HomeAssistantError(
                    f"{ERROR_TALKING_TO_OPENAI}: {event.error.message}"
                )
            # The session stays open after other errors
            LOGGER.warning("Error from the Realtime API: %s", event.error.message)

    @callback
    def _async_write_speech(self, event: ResponseAudioDeltaEvent) -> None:
        """Send speech of the model to the audio output."""
        chunk = base64.b64decode(event.delta)
        now = monotonic()
        queued = self._queued_speech
        if (
            not queued
            or queued[-1].item_id != event.item_id
            or queued[-1].content_index != event.content_index
        ):
            # The audio output plays at real time, after the speech before
            starts_at = max(now, queued[-1].ends_at) if queued else now
            self._queued_speech = queued = [
                speech for speech in queued if speech.ends_at > now
            ]
            queued.append(
                _QueuedSpeech(event.item_id, event.content_index, starts_at=starts_at)
            )
        queued[-1].seconds += len(chunk) / (LIVE_SAMPLE_RATE * LIVE_SAMPLE_WIDTH)
        self._session.audio_output.async_write(chunk)

    async def _async_interrupt(self, connection: AsyncRealtimeConnection) -> None:
        """Drop the speech that the user talks over.

        The server already cancelled its response. It does not know how much of
        the speech the user heard, so tell it.
        """
        self._interrupted_response_id = self._response_id
        now = monotonic()
        queued = [speech for speech in self._queued_speech if speech.ends_at > now]
        self._queued_speech = []
        if not queued:
            return
        self._session.audio_output.async_clear()
        for speech in queued:
            await connection.conversation.item.truncate(
                item_id=speech.item_id,
                content_index=speech.content_index,
                audio_end_ms=max(0, int((now - speech.starts_at) * 1000)),
            )

    @callback
    def _async_handle_response_done(self, event: ResponseDoneEvent) -> None:
        """Handle the end of a response of the model."""
        response = event.response
        self._response_id = None
        self._response_expected = False
        if (usage := response.usage) is not None:
            details = usage.input_token_details
            self._chat_log.async_trace(
                {
                    "stats": {
                        "input_tokens": usage.input_tokens,
                        "cached_input_tokens": (details.cached_tokens or 0)
                        if details
                        else 0,
                        "output_tokens": usage.output_tokens,
                    }
                }
            )

        if response.status == "failed":
            reason = "unknown reason"
            if response.status_details and response.status_details.error:
                reason = response.status_details.error.message or reason
            raise HomeAssistantError(f"OpenAI response failed: {reason}")

        # The transcripts of a response end before the response ends
        for transcript in self._assistant_transcripts.values():
            self._async_queue_assistant_speech(transcript)
        self._assistant_transcripts.clear()

        output = response.output or []
        # A response that the user interrupted does not call its tools
        if response.status == "completed" and (
            tool_calls := [
                llm.ToolInput(
                    id=item.call_id or item.id or "",
                    tool_name=item.name,
                    tool_args=json.loads(item.arguments) if item.arguments else {},
                )
                for item in output
                if item.type == "function_call"
            ]
        ):
            self._async_queue_content(
                _ToolCalls(
                    tool_calls, spoke=any(item.type == "message" for item in output)
                )
            )
        self._async_update_idle()

    @callback
    def _async_queue_assistant_speech(self, transcript: str) -> None:
        """Queue what the model said for the chat log."""
        if transcript := transcript.strip():
            self._async_queue_content(_AssistantSpeech(transcript))

    @callback
    def _async_queue_content(
        self, content: _UserSpeech | _AssistantSpeech | _ToolCalls
    ) -> None:
        """Queue content for the chat log."""
        self._content_count += 1
        self._content.put_nowait(content)
        self._async_update_idle()

    @callback
    def _async_set_user_transcript(self, item_id: str, transcript: str | None) -> None:
        """Set the transcript of speech of the user."""
        if (speech := self._user_speech.pop(item_id, None)) is None:
            return
        speech.transcript = transcript
        speech.transcribed.set()
        if speech.added:
            # The content after it did not wait longer. Late is better than
            # not in the chat log.
            self._async_add_user_speech(speech)

    @callback
    def _async_add_user_speech(self, speech: _UserSpeech) -> None:
        """Add what the user said to the chat log."""
        speech.added = True
        if speech.transcript and (transcript := speech.transcript.strip()):
            self._chat_log.async_add_user_content(
                conversation.UserContent(content=transcript)
            )

    async def _async_add_assistant_speech(self, speech: _AssistantSpeech) -> None:
        """Add what the model said to the chat log."""
        async for _content in self._chat_log.async_add_delta_content_stream(
            self._agent_id, _async_one_delta({"content": speech.transcript})
        ):
            pass

    async def _async_write_chat_log(self, connection: AsyncRealtimeConnection) -> None:
        """Add the content of the conversation to the chat log, in its order."""
        while True:
            content = await self._content.get()
            if isinstance(content, _UserSpeech):
                with suppress(TimeoutError):
                    async with asyncio.timeout(TRANSCRIPT_TIMEOUT):
                        await content.transcribed.wait()
                self._async_add_user_speech(content)
            elif isinstance(content, _AssistantSpeech):
                await self._async_add_assistant_speech(content)
            else:
                await self._async_call_tools(connection, content)
            self._content_count -= 1
            self._async_update_idle()

    async def _async_call_tools(
        self, connection: AsyncRealtimeConnection, content: _ToolCalls
    ) -> None:
        """Call the tools that the model asks for and send the results."""
        results = [
            result
            async for result in self._chat_log.async_add_delta_content_stream(
                self._agent_id, _async_one_delta({"tool_calls": content.tool_calls})
            )
            if isinstance(result, conversation.ToolResultContent)
        ]
        for result in results:
            await connection.conversation.item.create(
                item={
                    "type": "function_call_output",
                    "call_id": result.tool_call_id,
                    "output": json_dumps(
                        {"data": result.result.data, "error": result.result.error}
                    ),
                }
            )
        if content.spoke:
            # The model can say goodbye and hang up in one response. It then
            # has nothing more to say.
            with suppress(TimeoutError):
                async with asyncio.timeout(HANG_UP_GRACE):
                    await self._input_ended.wait()
            if self._input_ended.is_set():
                return
        if self._response_expected:
            # The user spoke during the tool calls, and the server already
            # started the response to that
            return
        # The model only uses the results in a new response
        await self._async_create_response(connection)

    async def _async_add_remaining_speech(self) -> None:
        """Add the speech that the chat log does not have yet."""
        for transcript in self._assistant_transcripts.values():
            self._async_queue_assistant_speech(transcript)
        self._assistant_transcripts.clear()
        while not self._content.empty():
            content = self._content.get_nowait()
            if isinstance(content, _UserSpeech):
                self._async_add_user_speech(content)
            elif isinstance(content, _AssistantSpeech):
                await self._async_add_assistant_speech(content)


def _format_live_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> RealtimeFunctionToolParam:
    """Format the specification of a tool for the Realtime API."""
    spec = _format_tool(tool, custom_serializer)
    return RealtimeFunctionToolParam(
        type="function",
        name=spec["name"],
        description=spec.get("description") or "",
        parameters=spec["parameters"],
    )


async def _async_one_delta(
    delta: conversation.AssistantContentDeltaDict,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """Yield one assistant message as chat log deltas."""
    yield {"role": "assistant"}
    yield delta


def _history_items(contents: list[conversation.Content]) -> list[ConversationItemParam]:
    """Convert the chat log to text items for the Realtime API."""
    items: list[ConversationItemParam] = []
    for content in contents:
        if isinstance(content, conversation.UserContent) and content.content:
            items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": content.content}],
                }
            )
        elif isinstance(content, conversation.AssistantContent) and content.content:
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content.content}],
                }
            )
    return items
