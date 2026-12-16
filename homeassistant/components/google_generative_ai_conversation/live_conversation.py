"""Live conversation support for the Google Generative AI Conversation integration."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, suppress
import os
from typing import TYPE_CHECKING, override

from google.genai.errors import APIError
from google.genai.live import AsyncSession
from google.genai.types import (
    AudioTranscriptionConfig,
    Blob,
    Content,
    FunctionResponse,
    LiveConnectConfig,
    LiveServerMessage,
    Modality,
    Part,
    PrebuiltVoiceConfig,
    SpeechConfig,
    VoiceConfig,
)
from websockets.exceptions import WebSocketException

from homeassistant.components import conversation, live_conversation, tts
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util.ulid import ulid_now

from . import GoogleGenerativeAIConfigEntry
from .const import CONF_VOICE, DOMAIN, LIVE_MODEL, LOGGER, TIMEOUT_MILLIS
from .conversation import LIVE_OUTPUT_FORMAT, MS_PER_AUDIO_CHUNK
from .entity import (
    ERROR_GETTING_RESPONSE,
    GoogleGenerativeAILLMBaseEntity,
    _format_tool,
    _validate_tool_results,
)

# Input that makes the model speak first in a live session
LIVE_START_MESSAGE_PROMPT = (
    "The call has started. Say this message to the user, word for word, and "
    "say nothing else:\n{message}"
)

# Input that gives the model a system message of the session
LIVE_SYSTEM_MESSAGE_PROMPT = "Notice, not said by the user: {message}"

# Input that makes the model say a message again. The model sometimes gives a
# message as text only, mostly after text input. The user then hears nothing.
LIVE_REPEAT_PROMPT = "The user did not hear your last message. Say it again."

# Times in a row that a live session asks the model to say a message again
LIVE_MAX_REPEATS = 2

# Start of the chat log of earlier sessions in the system prompt. The model
# sometimes answers its first input without audio when it gets them as turns.
LIVE_HISTORY_PROMPT = "This is the conversation with the user in earlier sessions:"

# Seconds of soft noise that a live session sends before the audio of the user.
# Without it, the model does not find speech that is in the audio from its start,
# such as a command right after a wake word. Digital silence does not help.
LIVE_LEAD_IN_SECONDS = 1

# Highest level of a sample of that noise
LIVE_LEAD_IN_LEVEL = 50

# Seconds a live session waits for the model to finish after a hang up
LIVE_FINISH_TIMEOUT = 20


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: GoogleGenerativeAIConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up live conversation entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "live":
            continue

        async_add_entities(
            [GoogleGenerativeAILiveSessionEntity(config_entry, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class GoogleGenerativeAILiveSessionEntity(
    live_conversation.LiveConversationEntity, GoogleGenerativeAILLMBaseEntity
):
    """Google Generative AI entity that holds live sessions with the Live API."""

    def __init__(
        self, entry: GoogleGenerativeAIConfigEntry, subentry: ConfigSubentry
    ) -> None:
        """Initialize the entity."""
        super().__init__(entry, subentry, LIVE_MODEL)

    @override
    async def async_handle_live_session(
        self, session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session on one connection to the Live API."""
        options = self.subentry.data
        apis: list[str | llm.API] = []
        if user_apis := options.get(CONF_LLM_HASS_API):
            apis.extend([user_apis] if isinstance(user_apis, str) else user_apis)
        apis.append(session.get_llm_api(self.hass))

        try:
            await chat_log.async_provide_llm_data(
                session.as_llm_context(DOMAIN),
                apis,
                options.get(CONF_PROMPT),
                session.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            raise HomeAssistantError(str(err)) from err

        live_session = _LiveSession(self.hass, chat_log, self.entity_id, session)
        async with AsyncExitStack() as stack:
            try:
                async with asyncio.timeout(TIMEOUT_MILLIS / 1000):
                    connection = await stack.enter_async_context(
                        self._genai_client.aio.live.connect(
                            model=LIVE_MODEL,
                            config=self._create_live_config(chat_log),
                        )
                    )
            except (APIError, OSError, WebSocketException) as err:
                # pylint: disable-next=home-assistant-log-and-raise
                LOGGER.error("Error connecting to the Live API: %r", err)
                raise HomeAssistantError(ERROR_GETTING_RESPONSE) from err

            try:
                await live_session.async_run(connection)
            except (APIError, WebSocketException) as err:
                # pylint: disable-next=home-assistant-log-and-raise
                LOGGER.error("Error in the Live session: %r", err)
                raise HomeAssistantError(ERROR_GETTING_RESPONSE) from err

    def _create_live_config(self, chat_log: conversation.ChatLog) -> LiveConnectConfig:
        """Create the configuration of a Live session."""
        config = LiveConnectConfig(
            # Native audio models only respond with audio; the text of the
            # response is the transcription of their speech
            response_modalities=[Modality.AUDIO],
            input_audio_transcription=AudioTranscriptionConfig(),
            output_audio_transcription=AudioTranscriptionConfig(),
            speech_config=SpeechConfig(
                voice_config=VoiceConfig(
                    prebuilt_voice_config=PrebuiltVoiceConfig(
                        voice_name=self.subentry.data[CONF_VOICE]
                    )
                )
            ),
        )
        if isinstance(prompt := chat_log.content[0], conversation.SystemContent):
            config.system_instruction = prompt.content + _history_prompt(
                chat_log.content[1:]
            )
        if chat_log.llm_api:
            config.tools = [
                _format_tool(tool, chat_log.llm_api.custom_serializer)
                for tool in chat_log.llm_api.tools
            ]
        return config


class _LiveSession:
    """A conversation without turns, on one connection to the Live API."""

    def __init__(
        self,
        hass: HomeAssistant,
        chat_log: conversation.ChatLog,
        agent_id: str,
        session: live_conversation.LiveSession,
    ) -> None:
        """Initialize the session."""
        self._hass = hass
        self._chat_log = chat_log
        self._agent_id = agent_id
        self._session = session
        self._input_ended = asyncio.Event()
        # Set while the model does not respond
        self._idle = asyncio.Event()
        self._idle.set()
        self._speaking = False
        self._turn_has_audio = False
        self._repeats = 0
        # Tool results that the model gets at the end of its turn, after a hang up
        self._held_results: list[FunctionResponse] = []
        self._user_transcript = ""
        self._assistant_transcript = ""

    async def async_run(self, connection: AsyncSession) -> None:
        """Hold the session until the input ends and the model is done."""
        self._session.audio_output.async_start(LIVE_OUTPUT_FORMAT)
        if start_message := self._session.start_message:
            # The model only speaks after input
            await connection.send_client_content(
                turns=Content(
                    role="user",
                    parts=[
                        Part(
                            text=LIVE_START_MESSAGE_PROMPT.format(message=start_message)
                        )
                    ],
                ),
                turn_complete=True,
            )

        sender = self._hass.async_create_task(
            self._async_send_audio(connection), "google_generative_ai_live_audio"
        )
        receiver = self._hass.async_create_task(
            self._async_receive(connection), "google_generative_ai_live_receive"
        )
        notifier = self._hass.async_create_task(
            self._async_send_system_messages(connection),
            "google_generative_ai_live_system_messages",
        )
        try:
            await asyncio.wait((receiver, sender), return_when=asyncio.FIRST_COMPLETED)
            if sender.done():
                # Raise its error: the connection failed, the input did not end
                sender.result()
            if not receiver.done() and self._session.audio_output.hung_up:
                # The model can still say goodbye
                with suppress(TimeoutError):
                    async with asyncio.timeout(LIVE_FINISH_TIMEOUT):
                        idle = self._hass.async_create_task(self._idle.wait())
                        try:
                            await asyncio.wait(
                                (receiver, idle), return_when=asyncio.FIRST_COMPLETED
                            )
                        finally:
                            idle.cancel()
            if receiver.done():
                # Raise its error. The connection closed without one otherwise
                receiver.result()
                if not self._input_ended.is_set():
                    raise HomeAssistantError(ERROR_GETTING_RESPONSE)
        finally:
            for task in (sender, receiver, notifier):
                task.cancel()
            for task in (sender, receiver, notifier):
                with suppress(asyncio.CancelledError, APIError, WebSocketException):
                    await task
            await self._async_add_transcripts()

    async def _async_send_audio(self, connection: AsyncSession) -> None:
        """Send the audio of the user until it ends."""
        pcm_format = self._session.input_format
        mime_type = f"audio/pcm;rate={pcm_format.sample_rate}"
        bytes_per_chunk = (
            pcm_format.sample_rate
            * pcm_format.sample_width
            * pcm_format.channels
            * MS_PER_AUDIO_CHUNK
            // 1000
        )
        buffer = bytearray(_lead_in_noise(pcm_format))
        try:
            async for chunk in self._session.audio_input:
                buffer += chunk
                while len(buffer) >= bytes_per_chunk:
                    await connection.send_realtime_input(
                        audio=Blob(
                            data=bytes(buffer[:bytes_per_chunk]), mime_type=mime_type
                        )
                    )
                    del buffer[:bytes_per_chunk]
        finally:
            self._input_ended.set()

    async def _async_send_system_messages(self, connection: AsyncSession) -> None:
        """Send the system messages of the session to the model."""
        if self._session.system_messages is None:
            return
        async for message in self._session.system_messages:
            await connection.send_client_content(
                turns=Content(
                    role="user",
                    parts=[
                        Part(text=LIVE_SYSTEM_MESSAGE_PROMPT.format(message=message))
                    ],
                ),
                turn_complete=True,
            )

    async def _async_receive(self, connection: AsyncSession) -> None:
        """Handle the messages of the model until the connection closes."""
        while True:
            received = False
            async for message in connection.receive():
                received = True
                await self._async_handle_message(connection, message)
            if not received:
                return

    async def _async_handle_message(
        self, connection: AsyncSession, message: LiveServerMessage
    ) -> None:
        """Handle a message of the model."""
        if (usage := message.usage_metadata) is not None:
            self._chat_log.async_trace(
                {
                    "stats": {
                        "input_tokens": usage.prompt_token_count,
                        "cached_input_tokens": usage.cached_content_token_count or 0,
                        "output_tokens": usage.response_token_count,
                    }
                }
            )

        if message.go_away is not None:
            LOGGER.warning(
                "The Live API closes the session in %s", message.go_away.time_left
            )

        if (content := message.server_content) is not None:
            if content.interrupted:
                # The user talks over the model
                LOGGER.debug("The user interrupted the model")
                self._session.audio_output.async_clear()
                self._held_results = []
                self._turn_has_audio = False
                await self._async_end_response()
            if content.input_transcription and content.input_transcription.text:
                self._user_transcript += content.input_transcription.text
            if content.model_turn:
                for part in content.model_turn.parts or []:
                    if part.inline_data and part.inline_data.data:
                        await self._async_start_response()
                        self._turn_has_audio = True
                        self._session.audio_output.async_write(part.inline_data.data)
            if content.output_transcription and content.output_transcription.text:
                await self._async_start_response()
                self._assistant_transcript += content.output_transcription.text
            if content.generation_complete and self._turn_has_audio:
                await self._async_add_transcripts()
            if content.turn_complete:
                repeated = await self._async_repeat_unheard(connection)
                held, self._held_results = self._held_results, []
                # The model hung up before it spoke. It speaks after the results
                unspoken = bool(held) and not self._turn_has_audio
                if unspoken:
                    # The user did not hear it
                    self._assistant_transcript = ""
                # The session ends when the model is idle after a hang up
                await self._async_end_response(idle=not (repeated or unspoken))
                if unspoken:
                    await connection.send_tool_response(function_responses=held)
                self._turn_has_audio = False

        if message.tool_call is not None:
            await self._async_start_response()
            await self._async_call_tools(connection, message)

    async def _async_start_response(self) -> None:
        """Mark that the model responds."""
        self._idle.clear()
        if self._speaking:
            return
        self._speaking = True
        # The user spoke before the model responds
        await self._async_add_user_transcript()

    async def _async_end_response(self, idle: bool = True) -> None:
        """Mark that the model is done or was interrupted."""
        await self._async_add_transcripts()
        self._speaking = False
        if idle:
            self._idle.set()

    async def _async_repeat_unheard(self, connection: AsyncSession) -> bool:
        """Ask the model to say again a message that it gave without audio."""
        if self._turn_has_audio:
            self._repeats = 0
            return False
        if (
            not self._assistant_transcript
            or self._held_results
            or self._repeats >= LIVE_MAX_REPEATS
        ):
            return False
        LOGGER.debug(
            "The model gave a message without audio, asking again: %s",
            self._assistant_transcript,
        )
        self._repeats += 1
        # The chat log gets the message when the user hears it. This transcript
        # can be a part of the message.
        self._assistant_transcript = ""
        await connection.send_client_content(
            turns=Content(role="user", parts=[Part(text=LIVE_REPEAT_PROMPT)]),
            turn_complete=True,
        )
        return True

    async def _async_call_tools(
        self, connection: AsyncSession, message: LiveServerMessage
    ) -> None:
        """Call the tools that the model asks for and send the results."""
        if TYPE_CHECKING:
            assert message.tool_call is not None
        await self._async_add_transcripts()
        tool_calls = [
            llm.ToolInput(
                id=call.id or ulid_now(),
                tool_name=call.name or "",
                tool_args=call.args or {},
            )
            for call in message.tool_call.function_calls or []
        ]
        results = [
            content
            async for content in self._chat_log.async_add_delta_content_stream(
                self._agent_id, _async_one_delta({"tool_calls": tool_calls})
            )
            if isinstance(content, conversation.ToolResultContent)
        ]
        responses = [
            FunctionResponse(
                id=result.tool_call_id,
                name=result.tool_name,
                response=_validate_tool_results(
                    {"data": result.result.data, "error": result.result.error}
                ),
            )
            for result in results
        ]
        if self._session.audio_output.hung_up:
            # The model speaks again when it gets the result of a hang up
            self._held_results += responses
            return
        await connection.send_tool_response(function_responses=responses)

    async def _async_add_user_transcript(self) -> None:
        """Add what the user said to the chat log."""
        if transcript := self._user_transcript.strip():
            self._user_transcript = ""
            self._chat_log.async_add_user_content(
                conversation.UserContent(content=transcript)
            )

    async def _async_add_transcripts(self) -> None:
        """Add what the user and the model said to the chat log."""
        await self._async_add_user_transcript()
        if transcript := self._assistant_transcript.strip():
            self._assistant_transcript = ""
            async for _content in self._chat_log.async_add_delta_content_stream(
                self._agent_id, _async_one_delta({"content": transcript})
            ):
                pass


async def _async_one_delta(
    delta: conversation.AssistantContentDeltaDict,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """Yield one assistant message as chat log deltas."""
    yield {"role": "assistant"}
    yield delta


def _history_prompt(contents: list[conversation.Content]) -> str:
    """Return the chat log of earlier sessions as text for the system prompt."""
    lines = [
        f"{'User' if content.role == 'user' else 'Assistant'}: {content.content}"
        for content in contents
        if content.role in ("user", "assistant") and content.content
    ]
    if not lines:
        return ""
    return "\n".join(("", LIVE_HISTORY_PROMPT, *lines))


def _lead_in_noise(pcm_format: tts.PcmFormat) -> bytes:
    """Return soft noise of 16 bit samples in the format of the audio of the user."""
    return b"".join(
        (value % (2 * LIVE_LEAD_IN_LEVEL + 1) - LIVE_LEAD_IN_LEVEL).to_bytes(
            2, "little", signed=True
        )
        for value in os.urandom(
            pcm_format.sample_rate * pcm_format.channels * LIVE_LEAD_IN_SECONDS
        )
    )
