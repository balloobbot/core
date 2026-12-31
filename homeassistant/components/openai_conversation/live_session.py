"""Live sessions on the OpenAI Live API."""

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, replace
import json
import re
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import audioop  # pylint: disable=deprecated-module
from openai.resources.live.live import AsyncLiveConnection
from openai.types.live import (
    ErrorEvent,
    FunctionToolParam,
    InitialItemParam,
    InputTranscriptDeltaEvent,
    OutputAudioDeltaEvent,
    OutputTranscriptDeltaEvent,
    ResponseEvent,
    ServerEvent,
    SessionClosedEvent,
    SessionConfigParam,
    SessionStartedEvent,
)
from openai.types.live.responses_delegation_config_param import (
    ResponsesDelegationConfigParam,
)

from homeassistant.components import conversation, tts
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.json import json_dumps

from .const import CONNECT_TIMEOUT, ERROR_TALKING_TO_OPENAI, LOGGER
from .entity import _format_tool

# The audio of a session, in both directions: PCM at 24 kHz, 16-bit mono
LIVE_SAMPLE_RATE: Final = 24000
LIVE_SAMPLE_WIDTH = 2
LIVE_OUTPUT_FORMAT = tts.PcmFormat(
    sample_rate=LIVE_SAMPLE_RATE, sample_width=LIVE_SAMPLE_WIDTH, channels=1
)

# Audio of the user in one event to the API. The pipeline sends chunks of 10 ms.
MS_PER_AUDIO_CHUNK = 40

# The live model speaks and has no tools. It gets the prompt of the user, and
# not the prompt of the LLM APIs: the backend model has that one.
LIVE_INSTRUCTIONS = """{prompt}

You are in a live voice call with the user. Keep your answers short, as in a spoken conversation.

Backchannel policy: Do not make listening sounds while the user speaks.

Interruption policy: Stop speaking when the user interrupts. Listen to what they say. The call continues.

Delegation policy:
You cannot call tools yourself. The backend has these tools:
{tools}

Delegate to the backend when:
- The request is about the home of the user, the date or the time, or it needs a tool of the backend.
- An instruction tells you to call a tool. The backend calls it for you.
- The call must end: the user says goodbye or asks to end the call, or you end the call for another reason, such as silence. Delegate at once, before you say goodbye. Only the backend can end the call.

Do not delegate when:
- You can answer from the conversation or from general knowledge.
- You need a brief clarification to understand the request.

Delegate to the backend before giving an answer that depends on backend work.
Do not guess the result while waiting."""

# Added to the system prompt of the chat log for the backend model
BACKEND_INSTRUCTIONS = (
    "You work behind a voice model that speaks with the user in this call. "
    "The voice model gives you the requests that need your tools. It says your "
    "answer to the user in its own words: answer with the facts in one or two "
    "short sentences. The voice model says goodbye itself: after the "
    "conversation__hang_up tool, answer with an empty message."
)

# The default of the API is medium, which makes a tool call slower
BACKEND_REASONING_EFFORT: Final = "low"

# Instructions that make the model speak first in a live session
LIVE_START_MESSAGE_PROMPT = (
    "The call has started. Say this to the user now, word for word, and say "
    "nothing else: <say>{message}</say> Then listen."
)

# The API takes 128 messages and 8192 tokens of history. One message is for
# the start message. A character is at most about two tokens.
HISTORY_MAX_MESSAGES = 127
HISTORY_MAX_CHARACTERS = 4000

# The API sends audio all the time, also when the model does not speak.
# Silence is zeros or noise with an RMS below 40. Speech is above 100, but for
# its first and last 100 ms.
SPEECH_RMS = 50
# Seconds of audio after speech that the audio output gets, for the end of a word
SPEECH_TAIL_SECONDS = 0.3

# The API has no event for the end of a turn. A transcript goes to the chat
# log when it did not grow for this number of seconds, or before tool calls.
TRANSCRIPT_IDLE_SECONDS = 1.5
# The first text of the user arrives this number of seconds after the user
# starts to speak: 1.0 to 1.7, and 1.3 in the middle. The text of the model
# arrives 0.3 seconds before its audio.
USER_TRANSCRIPT_DELAY = 1.3
# The marks that end a sentence in a transcript
SENTENCE_END = re.compile(r"[.!?…。！？।]+")

# The API has no event for the end of a response. After a hang up, the model
# starts its last words up to 1.8 seconds after the tool call.
HANG_UP_QUIET_SECONDS = 2.0
# Seconds after which a session ends when the model still speaks after a hang up
HANG_UP_TIMEOUT = 15

# The API reports an error in a command with the ID of that command
SESSION_START_EVENT_ID = "session_start"
# Seconds that the API gets to confirm that the session closed. It takes 0.7.
SESSION_CLOSE_TIMEOUT = 5

type _Role = Literal["user", "assistant"]


@dataclass(slots=True)
class _Filler:
    """What the model says while the backend model works, such as "Let me check"."""

    transcript: str
    answered: bool = False
    """True when the backend model gave its answer."""
    content: conversation.AssistantContent | None = None
    """Its content in the chat log."""


class OpenAILiveSession:
    """A conversation without turns, on one connection to the Live API.

    The live model hears and speaks. A backend model calls the tools.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        chat_log: conversation.ChatLog,
        agent_id: str,
        session: conversation.LiveSession,
        model: str,
        backend_model: str,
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
        self._model = model
        self._backend_model = backend_model
        self._voice = voice
        self._input_ended = asyncio.Event()
        # Time of the last speech of the model, and of the hang up
        self._speech_at = 0.0
        self._hung_up_at = 0.0
        # The last audio without speech. It can have the start of a word.
        self._quiet_chunk: bytes | None = None
        # What each side says now. When both speak, the chat log gets the user first.
        self._transcripts: dict[_Role, str] = {}
        self._transcript_timers: dict[_Role, asyncio.TimerHandle] = {}
        # Time of the first text of what the model says now
        self._transcript_started_at = 0.0
        # Transcripts of the model that ended while the user speaks
        self._after_user: list[str] = []
        # Tool calls of the response of the backend model that runs now
        self._tool_calls: list[llm.ToolInput] = []
        # What the model said before the last tool calls, while it can grow
        self._filler: _Filler | None = None
        # Content for the chat log, in the order of the conversation
        self._content: asyncio.Queue[
            conversation.UserContent | conversation.AssistantContent | _Filler
        ] = asyncio.Queue()
        self._content_count = 0
        # Set while the chat log has all content
        self._written = asyncio.Event()
        self._written.set()

    async def async_run(self, connection: AsyncLiveConnection) -> None:
        """Hold the session until the audio of the user ends."""
        await self._async_start(connection)
        self._session.audio_output.async_start(LIVE_OUTPUT_FORMAT)

        sender = self._hass.async_create_task(
            self._async_send_audio(connection), "openai_live_audio"
        )
        receiver = self._hass.async_create_task(
            self._async_receive(connection), "openai_live_receive"
        )
        writer = self._hass.async_create_task(
            self._async_write_chat_log(connection), "openai_live_chat_log"
        )
        notifier = self._hass.async_create_task(
            self._async_send_system_messages(connection), "openai_live_system_messages"
        )
        tasks = (sender, receiver, writer, notifier)
        try:
            # The system messages can end before the session does
            await asyncio.wait(
                (sender, receiver, writer), return_when=asyncio.FIRST_COMPLETED
            )
            if self._input_ended.is_set() and not (receiver.done() or writer.done()):
                ended = self._hass.async_create_task(self._async_wait_for_end())
                try:
                    await asyncio.wait(
                        (receiver, writer, ended), return_when=asyncio.FIRST_COMPLETED
                    )
                finally:
                    ended.cancel()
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
            self._async_add_remaining_content()

    async def _async_start(self, connection: AsyncLiveConnection) -> None:
        """Start the session of the API. It takes no audio before that."""
        await connection.session.start(
            session=self._session_config(), event_id=SESSION_START_EVENT_ID
        )
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                while not isinstance(
                    event := await connection.recv(), SessionStartedEvent
                ):
                    if isinstance(event, ErrorEvent):
                        raise HomeAssistantError(
                            f"{ERROR_TALKING_TO_OPENAI}: {event.error.message}"
                        )
        except TimeoutError as err:
            raise HomeAssistantError(ERROR_TALKING_TO_OPENAI) from err

    def _session_config(self) -> SessionConfigParam:
        """Create the configuration of the Live API session."""
        prompt = ""
        if isinstance(content := self._chat_log.content[0], conversation.SystemContent):
            prompt = content.content
        backend = ResponsesDelegationConfigParam(
            model=self._backend_model,
            instructions=f"{prompt}\n{BACKEND_INSTRUCTIONS}",
        )
        if self._backend_model.startswith(("o", "gpt-5", "gpt-6")):
            backend["reasoning"] = {"effort": BACKEND_REASONING_EFFORT}
        tools: list[llm.Tool] = []
        if llm_api := self._chat_log.llm_api:
            tools = llm_api.tools
            backend["tools"] = [
                _format_backend_tool(tool, llm_api.custom_serializer) for tool in tools
            ]
            backend["tool_choice"] = "auto"
            if llm_api.api_prompt:
                # The system prompt starts with the prompt of the user. The
                # prompt of the LLM APIs follows it.
                prompt = prompt.partition(llm_api.api_prompt)[0]
        instructions = LIVE_INSTRUCTIONS.format(
            prompt=prompt.strip(),
            tools="\n".join(
                f"- {tool.name}: {(tool.description or '').partition('\n')[0]}"
                for tool in tools
            ),
        )
        if extra_system_prompt := self._chat_log.extra_system_prompt:
            instructions = f"{instructions}\n\n{extra_system_prompt}"

        history = _history_items(self._chat_log.content[1:])
        if start_message := self._session.start_message:
            history.append(
                {
                    "type": "message",
                    "role": "developer",
                    "content": [
                        {
                            "type": "input_text",
                            "text": LIVE_START_MESSAGE_PROMPT.format(
                                message=start_message
                            ),
                        }
                    ],
                }
            )
        return SessionConfigParam(
            model=self._model,
            instructions=instructions,
            audio={
                "format": {"type": "audio/pcm", "rate": LIVE_SAMPLE_RATE},
                "output": {"voice": self._voice},
            },
            input=history,
            delegation={"type": "responses", "responses": backend},
        )

    async def _async_wait_for_end(self) -> None:
        """Wait until the session can end, after the audio of the user ended."""
        # A tool call can still be on its way to the chat log
        await self._written.wait()
        if not self._session.audio_output.hung_up:
            # The user closed the session. Nobody hears the model.
            return
        loop = self._hass.loop
        timeout = loop.time() + HANG_UP_TIMEOUT
        while (now := loop.time()) < timeout:
            quiet_at = max(self._speech_at, self._hung_up_at) + HANG_UP_QUIET_SECONDS
            if now >= quiet_at:
                return
            await asyncio.sleep(min(quiet_at, timeout) - now)

    async def _async_send_audio(self, connection: AsyncLiveConnection) -> None:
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
                await connection.session.input_audio.append(
                    audio=base64.b64encode(buffer[:bytes_per_chunk]).decode()
                )
                del buffer[:bytes_per_chunk]
        self._input_ended.set()

    async def _async_send_system_messages(
        self, connection: AsyncLiveConnection
    ) -> None:
        """Give the system messages of the session to the live model."""
        if self._session.system_messages is None:
            return
        async for message in self._session.system_messages:
            # The model reacts to this event in about one second. It reacts
            # to an appended instruction after several seconds.
            await connection.session.thinking.append(
                content=message, delegation_id=None
            )

    async def _async_receive(self, connection: AsyncLiveConnection) -> None:
        """Handle the events of the API until the connection closes."""
        async for event in connection:
            self._async_handle_event(event)

    @callback
    def _async_handle_event(self, event: ServerEvent) -> None:
        """Handle an event of the API."""
        if isinstance(event, ErrorEvent):
            if event.error.client_event_id == SESSION_START_EVENT_ID:
                # The API checks the settings of the backend model after the
                # start. Without them the session has no tools.
                raise HomeAssistantError(
                    f"{ERROR_TALKING_TO_OPENAI}: {event.error.message}"
                )
            # The session stays open after other errors
            LOGGER.warning("Error from the Live API: %s", event.error.message)
            return
        if self._input_ended.is_set() and not self._session.audio_output.hung_up:
            # Nobody hears what the model does after the user closed the session
            return
        if isinstance(event, OutputAudioDeltaEvent):
            self._async_write_audio(base64.b64decode(event.delta))
            return
        LOGGER.debug("Received event: %s", event.type)
        if isinstance(event, InputTranscriptDeltaEvent):
            self._async_add_transcript("user", event.delta)
        elif isinstance(event, OutputTranscriptDeltaEvent):
            self._async_add_transcript("assistant", event.delta)
        elif isinstance(event, ResponseEvent):
            self._async_handle_backend_event(cast(dict[str, Any], event.event))
        elif isinstance(event, SessionClosedEvent):
            LOGGER.warning("The Live API closed the session: %s", event.reason)

    @callback
    def _async_write_audio(self, chunk: bytes) -> None:
        """Send the audio of the model to the audio output when it has speech.

        The audio output counts its queued audio as speech of the entity, so
        it must not get the silence of the API.
        """
        if not chunk:
            return
        now = self._hass.loop.time()
        if audioop.rms(chunk, LIVE_SAMPLE_WIDTH) >= SPEECH_RMS:
            self._speech_at = now
            if self._quiet_chunk is not None:
                self._session.audio_output.async_write(self._quiet_chunk)
                self._quiet_chunk = None
            self._session.audio_output.async_write(chunk)
        elif now - self._speech_at < SPEECH_TAIL_SECONDS:
            self._session.audio_output.async_write(chunk)
        else:
            self._quiet_chunk = chunk

    @callback
    def _async_handle_backend_event(self, event: dict[str, Any]) -> None:
        """Handle an event of a response of the backend model."""
        event_type = event.get("type")
        if event_type == "response.output_item.done":
            item = event["item"]
            if item["type"] == "function_call":
                self._tool_calls.append(
                    llm.ToolInput(
                        id=item["call_id"],
                        tool_name=item["name"],
                        tool_args=json.loads(item["arguments"] or "{}"),
                    )
                )
        elif event_type == "response.completed":
            if usage := event["response"].get("usage"):
                self._chat_log.async_trace(
                    {
                        "stats": {
                            "input_tokens": usage["input_tokens"],
                            "cached_input_tokens": usage.get(
                                "input_tokens_details", {}
                            ).get("cached_tokens", 0),
                            "output_tokens": usage["output_tokens"],
                        }
                    }
                )
            if tool_calls := self._tool_calls:
                self._tool_calls = []
                # The user said and heard this before the tool calls
                self._async_queue_transcript("user")
                self._async_queue_filler()
                self._async_queue_content(
                    conversation.AssistantContent(
                        agent_id=self._agent_id, tool_calls=tool_calls
                    )
                )
            elif (filler := self._filler) is not None:
                # The live model has the answer now. It ends its sentence
                # before it says the answer.
                filler.answered = True
                if SENTENCE_END.search(filler.transcript.rstrip()[-1:]):
                    self._filler = None
        elif event_type in ("response.failed", "response.incomplete", "error"):
            LOGGER.warning("The backend model did not respond: %s", event)
            self._tool_calls = []
            self._filler = None

    @callback
    def _async_add_transcript(self, role: _Role, delta: str) -> None:
        """Add a piece of what the user or the model says."""
        if timer := self._transcript_timers.pop(role, None):
            timer.cancel()
        self._transcript_timers[role] = self._hass.loop.call_later(
            TRANSCRIPT_IDLE_SECONDS, self._async_queue_transcript, role
        )
        filler = self._filler if role == "assistant" else None
        said = self._transcripts.get(role, "") if filler is None else filler.transcript
        if delta[:1].isupper() and SENTENCE_END.fullmatch(said[-1:]):
            # The API starts a new utterance without a space
            delta = f" {delta}"
        if filler is not None:
            delta = self._async_add_to_filler(filler, delta)
        if not delta:
            return
        if role not in self._transcripts:
            if not any(char.isalnum() for char in delta):
                # A mark without a word is the end of text that the chat log
                # already has
                return
            now = self._hass.loop.time()
            if role == "assistant":
                self._transcript_started_at = now
            elif (
                "assistant" in self._transcripts
                and self._transcript_started_at < now - USER_TRANSCRIPT_DELAY
            ):
                # The model spoke before the user did. What it says from now
                # on comes after what the user says.
                self._async_queue_transcript("assistant")
        self._transcripts[role] = self._transcripts.get(role, "") + delta

    @callback
    def _async_queue_filler(self) -> None:
        """Queue what the model says now for the chat log. It can grow there.

        The model says the rest of a filler during the tool calls, so that
        text arrives after the chat log has the filler and the tool calls.
        """
        if not (transcript := self._transcripts.pop("assistant", "")).strip():
            return
        self._filler = _Filler(transcript)
        self._async_queue_content(self._filler)

    @callback
    def _async_add_to_filler(self, filler: _Filler, delta: str) -> str:
        """Add what the model says to its filler. Return the text after the filler."""
        rest = ""
        if filler.answered and (end := SENTENCE_END.search(delta)):
            delta, rest = delta[: end.end()], delta[end.end() :]
            self._filler = None
        filler.transcript += delta
        self._async_update_chat_log(filler)
        return rest

    @callback
    def _async_update_chat_log(self, filler: _Filler) -> None:
        """Give the chat log the text of a filler that it already has."""
        transcript = filler.transcript.strip()
        if (content := filler.content) is None or content.content == transcript:
            return
        log = self._chat_log.content
        for index in reversed(range(len(log))):
            if log[index] is content:
                log[index] = filler.content = replace(content, content=transcript)
                break

    @callback
    def _async_queue_transcript(self, role: _Role) -> None:
        """Queue what the user or the model said for the chat log.

        What the model said waits until the user is quiet.
        """
        if timer := self._transcript_timers.pop(role, None):
            timer.cancel()
        transcript = self._transcripts.pop(role, "").strip()
        if role == "user":
            if transcript:
                self._async_queue_content(conversation.UserContent(content=transcript))
            said, self._after_user = self._after_user, []
        else:
            # The model was quiet, so its filler ended
            self._filler = None
            said = [transcript] if transcript else []
            if "user" in self._transcripts:
                # The chat log gets what the user says now first
                self._after_user += said
                return
        for text in said:
            self._async_queue_content(
                conversation.AssistantContent(agent_id=self._agent_id, content=text)
            )

    @callback
    def _async_queue_content(
        self,
        content: conversation.UserContent | conversation.AssistantContent | _Filler,
    ) -> None:
        """Queue content for the chat log."""
        self._content_count += 1
        self._written.clear()
        self._content.put_nowait(content)

    async def _async_write_chat_log(self, connection: AsyncLiveConnection) -> None:
        """Add the content of the conversation to the chat log, in its order."""
        while True:
            content = await self._content.get()
            if isinstance(content, _Filler):
                await self._async_add_filler(content)
            elif isinstance(content, conversation.UserContent):
                self._chat_log.async_add_user_content(content)
            elif content.tool_calls:
                await self._async_call_tools(connection, content.tool_calls)
            else:
                async for _content in self._chat_log.async_add_delta_content_stream(
                    self._agent_id, _async_one_delta({"content": content.content})
                ):
                    pass
            self._content_count -= 1
            if not self._content_count:
                self._written.set()

    async def _async_add_filler(self, filler: _Filler) -> None:
        """Add a filler to the chat log."""
        async for content in self._chat_log.async_add_delta_content_stream(
            self._agent_id, _async_one_delta({"content": filler.transcript.strip()})
        ):
            if TYPE_CHECKING:
                assert isinstance(content, conversation.AssistantContent)
            filler.content = content
        # The filler can grow while the chat log takes it
        self._async_update_chat_log(filler)

    async def _async_call_tools(
        self, connection: AsyncLiveConnection, tool_calls: list[llm.ToolInput]
    ) -> None:
        """Call the tools that the backend model asks for and send the results."""
        try:
            results = [
                result
                async for result in self._chat_log.async_add_delta_content_stream(
                    self._agent_id, _async_one_delta({"tool_calls": tool_calls})
                )
                if isinstance(result, conversation.ToolResultContent)
            ]
        except asyncio.CancelledError:
            self._async_add_missing_tool_results(tool_calls)
            raise
        if self._session.audio_output.hung_up:
            self._hung_up_at = self._hass.loop.time()
        elif self._input_ended.is_set():
            # The user closed the session
            return
        for result in results:
            await connection.response.item.create(
                item={
                    "type": "function_call_output",
                    "call_id": result.tool_call_id,
                    "output": json_dumps(
                        {"data": result.result.data, "error": result.result.error}
                    ),
                }
            )
        # The backend model only uses the results in a new response. After a
        # hang up, the live model says its last words when that response ends.
        await connection.response.create()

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
        self._async_queue_transcript("user")
        self._async_queue_transcript("assistant")
        while not self._content.empty():
            content = self._content.get_nowait()
            if isinstance(content, _Filler):
                self._chat_log.async_add_assistant_content_without_tools(
                    conversation.AssistantContent(
                        agent_id=self._agent_id, content=content.transcript.strip()
                    )
                )
            elif isinstance(content, conversation.UserContent):
                self._chat_log.async_add_user_content(content)
            elif not content.tool_calls:
                self._chat_log.async_add_assistant_content_without_tools(content)


async def async_close_session(connection: AsyncLiveConnection) -> None:
    """Close the session of the API and wait for its answer, with the usage."""
    await connection.session.close()
    try:
        async with asyncio.timeout(SESSION_CLOSE_TIMEOUT):
            while not isinstance(event := await connection.recv(), SessionClosedEvent):
                pass
    except TimeoutError:
        LOGGER.debug("The Live API did not confirm that the session closed")
        return
    LOGGER.debug(
        "The Live API closed the session (%s) after %.0f seconds",
        event.reason,
        event.usage.seconds,
    )


def _format_backend_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> FunctionToolParam:
    """Format the specification of a tool for the backend model."""
    spec = _format_tool(tool, custom_serializer)
    return FunctionToolParam(
        type="function",
        name=spec["name"],
        description=spec.get("description"),
        parameters=spec["parameters"],
        strict=spec["strict"],
    )


async def _async_one_delta(
    delta: conversation.AssistantContentDeltaDict,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """Yield one assistant message as chat log deltas."""
    yield {"role": "assistant"}
    yield delta


def _history_items(contents: list[conversation.Content]) -> list[InitialItemParam]:
    """Convert the newest text of the chat log to history for the Live API."""
    items: list[InitialItemParam] = []
    characters = 0
    for content in reversed(contents):
        if (
            not isinstance(
                content, (conversation.UserContent, conversation.AssistantContent)
            )
            or not content.content
        ):
            continue
        characters += len(content.content)
        if len(items) == HISTORY_MAX_MESSAGES or characters > HISTORY_MAX_CHARACTERS:
            break
        if content.role == "user":
            items.append(
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": content.content}],
                }
            )
        else:
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": content.content}],
                }
            )
    items.reverse()
    return items
