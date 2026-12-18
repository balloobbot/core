"""Live sessions on the realtime API of OpenRouter."""

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
import json
from typing import TYPE_CHECKING, Any, Final

import audioop  # pylint: disable=deprecated-module
import openai
from openai.resources.realtime.realtime import AsyncRealtimeConnection
from openai.types.realtime import (
    ConversationItemInputAudioTranscriptionCompletedEvent,
    ConversationItemInputAudioTranscriptionFailedEvent,
    ConversationItemParam,
    InputAudioBufferCommittedEvent,
    InputAudioBufferSpeechStartedEvent,
    RealtimeAudioConfigInputParam,
    RealtimeAudioConfigOutputParam,
    RealtimeErrorEvent,
    RealtimeFunctionToolParam,
    RealtimeServerEvent,
    RealtimeSessionCreateRequestParam,
    ResponseAudioDeltaEvent,
    ResponseAudioTranscriptDeltaEvent,
    ResponseAudioTranscriptDoneEvent,
    ResponseCreatedEvent,
    ResponseDoneEvent,
)
from websockets.exceptions import WebSocketException

from homeassistant.components import conversation, tts
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.json import json_dumps

from .const import CONF_VOICE, DOMAIN, LOGGER
from .entity import OpenRouterEntity, _format_tool

# All models of the realtime API take and give PCM audio at 24 kHz, 16-bit mono
LIVE_SAMPLE_RATE: Final = 24000
LIVE_SAMPLE_WIDTH = 2
LIVE_OUTPUT_FORMAT = tts.PcmFormat(
    sample_rate=LIVE_SAMPLE_RATE, sample_width=LIVE_SAMPLE_WIDTH, channels=1
)

# Models of these providers transcribe the audio of the user when the session
# asks for it. The realtime API ends the session when another model gets a
# transcription setting.
TRANSCRIPTION_SETTING_MODEL_PREFIXES = ("elevenlabs/", "x-ai/")
# Models of these providers give transcripts of the user
TRANSCRIBING_MODEL_PREFIXES = (*TRANSCRIPTION_SETTING_MODEL_PREFIXES, "qwen/")

# Gemini Live refuses to shorten speech that the user interrupted
NO_TRUNCATE_MODEL_PREFIXES = ("google/",)

# Input that makes the model speak first in a live session
LIVE_START_MESSAGE_PROMPT = (
    "The call has started. Say this message to the user, word for word, and "
    "say nothing else:\n{message}"
)

# Input that gives the model a system message of the session
LIVE_SYSTEM_MESSAGE_PROMPT = "Notice, not said by the user: {message}"

# Audio of the user in one event to the API. The pipeline sends chunks of 10 ms.
MS_PER_AUDIO_CHUNK = 40

# Seconds to wait for the connection to the realtime API
CONNECT_TIMEOUT = 10

# Seconds that content of the model waits for the transcript of the user that
# spoke before it. The transcript comes from another model than the response.
TRANSCRIPT_TIMEOUT = 3

# The API reports an error in a command with the ID of that command
SESSION_UPDATE_EVENT_ID = "session_update"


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
    content: conversation.AssistantContent | None = None
    """Its content in the chat log."""


@dataclass(slots=True)
class _ToolCalls:
    """Tool calls of one response of the model."""

    tool_calls: list[llm.ToolInput]
    spoke: bool
    """If the response also had speech."""


@dataclass(slots=True)
class _WrittenSpeech:
    """Speech of the model that the audio output got."""

    item_id: str
    content_index: int
    size: int = 0
    """Number of bytes."""


class OpenRouterLiveSession:
    """A conversation without turns, on one connection to the realtime API."""

    def __init__(
        self,
        hass: HomeAssistant,
        chat_log: conversation.ChatLog,
        agent_id: str,
        session: conversation.LiveSession,
        model: str,
        voice: str | None,
    ) -> None:
        """Initialize the session."""
        input_format = session.input_format
        if input_format.sample_width != LIVE_SAMPLE_WIDTH or input_format.channels != 1:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="live_audio_format_not_supported",
            )
        self._hass = hass
        self._chat_log = chat_log
        self._agent_id = agent_id
        self._session = session
        self._voice = voice
        self._transcribes_user = model.startswith(TRANSCRIBING_MODEL_PREFIXES)
        self._transcription_setting = model.startswith(
            TRANSCRIPTION_SETTING_MODEL_PREFIXES
        )
        self._truncates = not model.startswith(NO_TRUNCATE_MODEL_PREFIXES)
        self._input_ended = asyncio.Event()
        self._response_expected = False
        self._response_id: str | None = None
        self._interrupted_response_id: str | None = None
        # Speech since the last time the user interrupted
        self._written_speech: list[_WrittenSpeech] = []
        # The transcripts of that speech that the server finished
        self._finished_speech: dict[tuple[str, int], _AssistantSpeech] = {}
        # The part that the user heard of speech that the server did not
        # finish when the user interrupted
        self._heard: dict[tuple[str, int], float] = {}
        self._user_speech: dict[str, _UserSpeech] = {}
        self._assistant_transcripts: dict[tuple[str, int], str] = {}
        # Content for the chat log, in the order of the conversation
        self._content: asyncio.Queue[_UserSpeech | _AssistantSpeech | _ToolCalls] = (
            asyncio.Queue()
        )
        self._content_count = 0
        # Set while the chat log has all content
        self._written = asyncio.Event()
        self._written.set()

    async def async_run(self, connection: AsyncRealtimeConnection) -> None:
        """Hold the session until the audio of the user ends."""
        await connection.session.update(
            session=self._session_config(), event_id=SESSION_UPDATE_EVENT_ID
        )
        for item in _history_items(self._chat_log.content[1:]):
            await connection.conversation.item.create(item=item)
        self._session.audio_output.async_start(LIVE_OUTPUT_FORMAT)
        if start_message := self._session.start_message:
            # The model only speaks after input
            await connection.conversation.item.create(
                item=_user_text_item(
                    LIVE_START_MESSAGE_PROMPT.format(message=start_message)
                )
            )
            await self._async_create_response(connection)

        sender = self._hass.async_create_task(
            self._async_send_audio(connection), "open_router_live_audio"
        )
        receiver = self._hass.async_create_task(
            self._async_receive(connection), "open_router_live_receive"
        )
        writer = self._hass.async_create_task(
            self._async_write_chat_log(connection), "open_router_live_chat_log"
        )
        notifier = self._hass.async_create_task(
            self._async_send_system_messages(connection),
            "open_router_live_system_messages",
        )
        tasks = (sender, receiver, writer, notifier)
        try:
            # The system messages can end before the session does
            await asyncio.wait(
                (sender, receiver, writer), return_when=asyncio.FIRST_COMPLETED
            )
            if self._input_ended.is_set() and not (receiver.done() or writer.done()):
                # After a hang up, the audio output already has the last
                # speech: the model calls its tools after its response. Without
                # a hang up, the user closed the session and nobody hears a
                # response that still runs. Only a tool call or a transcript of
                # the user can still be on its way to the chat log.
                written = self._hass.async_create_task(self._written.wait())
                try:
                    await asyncio.wait(
                        (receiver, writer, written),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    written.cancel()
            for task in tasks:
                if task.done():
                    # Raise its error
                    task.result()
            if receiver.done() and not self._input_ended.is_set():
                # The connection closed without an error
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="live_session_error"
                )
        finally:
            for task in tasks:
                task.cancel()
            # The tasks that ended raised their error above
            await asyncio.gather(*tasks, return_exceptions=True)
            self._async_add_remaining_content()

    def _session_config(self) -> RealtimeSessionCreateRequestParam:
        """Create the configuration of the realtime session."""
        audio_input: RealtimeAudioConfigInputParam = {
            "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE},
            "turn_detection": {
                "type": "server_vad",
                "create_response": True,
                "interrupt_response": True,
            },
        }
        if self._transcription_setting:
            # The provider selects the transcription model
            audio_input["transcription"] = {}
        audio_output: RealtimeAudioConfigOutputParam = {
            "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE}
        }
        if self._voice:
            audio_output["voice"] = self._voice
        config = RealtimeSessionCreateRequestParam(
            type="realtime",
            output_modalities=["audio"],
            audio={"input": audio_input, "output": audio_output},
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

    async def _async_create_response(self, connection: AsyncRealtimeConnection) -> None:
        """Ask the model to respond."""
        self._response_expected = True
        await connection.response.create()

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

    async def _async_send_system_messages(
        self, connection: AsyncRealtimeConnection
    ) -> None:
        """Give the system messages of the session to the model."""
        if self._session.system_messages is None:
            return
        async for message in self._session.system_messages:
            await connection.conversation.item.create(
                item=_user_text_item(LIVE_SYSTEM_MESSAGE_PROMPT.format(message=message))
            )
            if self._response_expected or not self._written.is_set():
                # The API refuses a second response. The response that
                # follows the tool calls or the next turn has the system message.
                continue
            await self._async_create_response(connection)

    async def _async_receive(self, connection: AsyncRealtimeConnection) -> None:
        """Handle the events of the API until the connection closes."""
        async for event in connection:
            await self._async_handle_event(connection, event)

    async def _async_handle_event(
        self, connection: AsyncRealtimeConnection, event: RealtimeServerEvent
    ) -> None:
        """Handle an event of the API."""
        if self._input_ended.is_set() and not isinstance(
            event,
            (
                ConversationItemInputAudioTranscriptionCompletedEvent,
                ConversationItemInputAudioTranscriptionFailedEvent,
                RealtimeErrorEvent,
            ),
        ):
            # Nobody hears what the model does after the session ended
            return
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
            key = (event.item_id, event.content_index)
            transcript = self._assistant_transcripts.pop(key, "")
            self._async_queue_assistant_speech(
                key, event.transcript or transcript, event.response_id
            )
        elif isinstance(event, InputAudioBufferSpeechStartedEvent):
            await self._async_interrupt(connection)
        elif isinstance(event, InputAudioBufferCommittedEvent):
            # The server found the end of a turn of the user. It now starts a
            # response, and transcribes the turn at the same time.
            self._response_expected = True
            if self._transcribes_user:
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
        elif isinstance(event, ResponseDoneEvent):
            self._async_handle_response_done(event)
        elif isinstance(event, RealtimeErrorEvent):
            if event.error.event_id == SESSION_UPDATE_EVENT_ID:
                # The session has no prompt and no tools
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="api_error",
                    translation_placeholders={"error": event.error.message},
                )
            # The session stays open after other errors
            LOGGER.warning(
                "Error from the realtime API: %s (%s)",
                event.error.message,
                event.error.code,
            )

    @callback
    def _async_write_speech(self, event: ResponseAudioDeltaEvent) -> None:
        """Send speech of the model to the audio output."""
        if not (chunk := base64.b64decode(event.delta)):
            return
        written = self._written_speech
        if (
            not written
            or written[-1].item_id != event.item_id
            or written[-1].content_index != event.content_index
        ):
            written.append(_WrittenSpeech(event.item_id, event.content_index))
        written[-1].size += len(chunk)
        self._session.audio_output.async_write(chunk)

    async def _async_interrupt(self, connection: AsyncRealtimeConnection) -> None:
        """Drop the speech that the user talks over.

        The server already cancelled its response. It does not know how much of
        the speech the user heard, so tell it.
        """
        self._interrupted_response_id = self._response_id
        written, self._written_speech = self._written_speech, []
        finished, self._finished_speech = self._finished_speech, {}
        if not written:
            return
        dropped = self._session.audio_output.async_clear()
        # The audio output dropped the end of the speech
        for speech in reversed(written):
            heard = max(0, speech.size - dropped)
            dropped = max(0, dropped - speech.size)
            key = (speech.item_id, speech.content_index)
            if (finished_speech := finished.get(key)) is None:
                # Its transcript comes later
                self._heard[key] = heard / speech.size
            else:
                finished_speech.transcript = _heard_transcript(
                    finished_speech.transcript, heard / speech.size
                )
                self._async_update_chat_log(finished_speech)
            if heard == speech.size or not self._truncates:
                continue
            await connection.conversation.item.truncate(
                item_id=speech.item_id,
                content_index=speech.content_index,
                audio_end_ms=heard * 1000 // (LIVE_SAMPLE_RATE * LIVE_SAMPLE_WIDTH),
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
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": reason},
            )

        # The transcripts of a response end before the response ends
        for key, transcript in self._assistant_transcripts.items():
            self._async_queue_assistant_speech(key, transcript, response.id)
        self._assistant_transcripts.clear()
        self._heard.clear()

        # A response that the user interrupted does not call its tools
        if response.status == "completed" and (
            tool_calls := [
                llm.ToolInput(
                    id=item.call_id or item.id or "",
                    tool_name=item.name,
                    tool_args=json.loads(item.arguments) if item.arguments else {},
                )
                for item in response.output or []
                if item.type == "function_call"
            ]
        ):
            spoke = any(item.type == "message" for item in response.output or [])
            self._async_queue_content(_ToolCalls(tool_calls, spoke))

    @callback
    def _async_queue_assistant_speech(
        self, key: tuple[str, int], transcript: str, response_id: str | None
    ) -> None:
        """Queue what the user heard of speech of the model for the chat log."""
        heard = self._heard.pop(key, None)
        if (
            heard is None
            and response_id
            and response_id == self._interrupted_response_id
        ):
            # The audio output did not get the speech that came after the
            # interruption
            heard = 0.0
        if heard is not None:
            transcript = _heard_transcript(transcript, heard)
        if transcript := transcript.strip():
            self._finished_speech[key] = speech = _AssistantSpeech(transcript)
            self._async_queue_content(speech)

    @callback
    def _async_update_chat_log(self, speech: _AssistantSpeech) -> None:
        """Give the chat log the transcript of speech that it already has."""
        if (content := speech.content) is None or content.content == speech.transcript:
            return
        log = self._chat_log.content
        for index in reversed(range(len(log))):
            if log[index] is not content:
                continue
            if speech.transcript:
                log[index] = speech.content = replace(
                    content, content=speech.transcript
                )
            else:
                del log[index]
            break

    @callback
    def _async_queue_content(
        self, content: _UserSpeech | _AssistantSpeech | _ToolCalls
    ) -> None:
        """Queue content for the chat log."""
        self._content_count += 1
        self._written.clear()
        self._content.put_nowait(content)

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
        if not speech.transcript:
            # The user heard nothing of it
            return
        async for content in self._chat_log.async_add_delta_content_stream(
            self._agent_id, _async_one_delta({"content": speech.transcript})
        ):
            if TYPE_CHECKING:
                assert isinstance(content, conversation.AssistantContent)
            speech.content = content
        # The user can interrupt while the chat log takes the speech
        self._async_update_chat_log(speech)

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
            if not self._content_count:
                self._written.set()

    async def _async_call_tools(
        self, connection: AsyncRealtimeConnection, content: _ToolCalls
    ) -> None:
        """Call the tools that the model asks for and send the results."""
        try:
            results = [
                result
                async for result in self._chat_log.async_add_delta_content_stream(
                    self._agent_id,
                    _async_one_delta({"tool_calls": content.tool_calls}),
                )
                if isinstance(result, conversation.ToolResultContent)
            ]
        except asyncio.CancelledError:
            self._async_add_missing_tool_results(content.tool_calls)
            raise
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
        if self._input_ended.is_set() or self._response_expected:
            # The session ended, or the user spoke during the tool calls and
            # the server already started the response to that
            return
        if self._session.audio_output.hung_up and content.spoke:
            # The model said its last words before it hung up
            return
        # The model only uses the results in a new response. A model that hung
        # up before it spoke says its last words in that response.
        await self._async_create_response(connection)

    @callback
    def _async_add_missing_tool_results(self, tool_calls: list[llm.ToolInput]) -> None:
        """Give a result to the tool calls that the end of the session cancelled.

        LLM providers refuse a tool call without a result.
        """
        log = self._chat_log.content
        answered: set[str] = set()
        index = len(log) - 1
        while isinstance(content := log[index], conversation.ToolResultContent):
            answered.add(content.tool_call_id)
            index -= 1
        if (
            not isinstance(content, conversation.AssistantContent)
            or content.tool_calls != tool_calls
        ):
            # The chat log does not have the tool calls
            return
        for tool_call in tool_calls:
            if tool_call.id not in answered:
                self._chat_log.async_add_assistant_content_without_tools(
                    conversation.ToolResultContent(
                        agent_id=self._agent_id,
                        tool_call_id=tool_call.id,
                        tool_name=tool_call.tool_name,
                        result=llm.ToolResult(
                            data={"error": "The session ended"}, error=True
                        ),
                    )
                )

    @callback
    def _async_add_remaining_content(self) -> None:
        """Add the content that the chat log does not have yet.

        The session can end with a cancel, so this does not wait.
        """
        for key, transcript in self._assistant_transcripts.items():
            self._async_queue_assistant_speech(key, transcript, self._response_id)
        self._assistant_transcripts.clear()
        while not self._content.empty():
            content = self._content.get_nowait()
            if isinstance(content, _UserSpeech):
                self._async_add_user_speech(content)
            elif isinstance(content, _AssistantSpeech) and content.transcript:
                self._chat_log.async_add_assistant_content_without_tools(
                    conversation.AssistantContent(
                        agent_id=self._agent_id, content=content.transcript
                    )
                )


def _heard_transcript(transcript: str, heard: float) -> str:
    """Return the part of a transcript that the user heard.

    The API does not give that part, so this takes the same part of the words
    as of the audio.
    """
    if heard == 1:
        return transcript
    words = transcript.split()
    return " ".join(words[: int(len(words) * heard)])


def _format_live_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> RealtimeFunctionToolParam:
    """Format the specification of a tool for the realtime API."""
    spec = _format_tool(tool, custom_serializer)["function"]
    return RealtimeFunctionToolParam(
        type="function",
        name=spec["name"],
        description=spec.get("description") or "",
        parameters=spec.get("parameters") or {},
    )


async def _async_one_delta(
    delta: conversation.AssistantContentDeltaDict,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """Yield one assistant message as chat log deltas."""
    yield {"role": "assistant"}
    yield delta


def _user_text_item(text: str) -> ConversationItemParam:
    """Return text input for the model.

    Not all models take a system message or instructions for one response, so
    input that the user did not say is also text input.
    """
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
    }


def _history_items(contents: list[conversation.Content]) -> list[ConversationItemParam]:
    """Convert the chat log to text items for the realtime API."""
    items: list[ConversationItemParam] = []
    for content in contents:
        if isinstance(content, conversation.UserContent) and content.content:
            items.append(_user_text_item(content.content))
        elif isinstance(content, conversation.AssistantContent) and content.content:
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content.content}],
                }
            )
    return items


class OpenRouterLiveSessionMixin(OpenRouterEntity):
    """Live sessions with a realtime model, for a conversation entity."""

    async def async_handle_live_session(
        self, session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session on one connection to the realtime API."""
        options = self.subentry.data
        apis: list[str | llm.API] = [*options.get(CONF_LLM_HASS_API, [])]
        apis.append(session.get_llm_api(self.hass))

        try:
            await chat_log.async_provide_llm_data(
                session.as_llm_context(DOMAIN),
                apis,
                options.get(CONF_PROMPT),
                session.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="live_session_not_started",
                translation_placeholders={"error": str(err)},
            ) from err

        live_session = OpenRouterLiveSession(
            self.hass,
            chat_log,
            self.entity_id,
            session,
            self.model,
            options.get(CONF_VOICE),
        )
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                connection = await self.entry.runtime_data.realtime.connect(
                    model=self.model
                ).enter()
        except (openai.OpenAIError, OSError, TimeoutError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error connecting to the realtime API: %r", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="live_session_error"
            ) from err

        try:
            await live_session.async_run(connection)
        except (openai.OpenAIError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error in the realtime session: %r", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="live_session_error"
            ) from err
        finally:
            # The caller does not wait until the API confirms that the
            # connection closes
            self.entry.async_create_background_task(
                self.hass, _async_close(connection), "open_router_live_close"
            )


async def _async_close(connection: AsyncRealtimeConnection) -> None:
    """Close the connection of a live session that ended."""
    with suppress(openai.OpenAIError, OSError, WebSocketException):
        await connection.close()
