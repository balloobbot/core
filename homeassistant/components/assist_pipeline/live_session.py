"""Assist pipeline processor for live sessions with a conversation entity."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import suppress
import logging
from typing import TYPE_CHECKING, override

import probatio

from homeassistant.components import conversation, tts
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import chat_session, llm
from homeassistant.util.ulid import ulid_now

from .agent_pipeline import _async_stream_until_stopped
from .audio_enhancer import EnhancedAudioChunk
from .audio_input import AudioInput, validate_audio_input
from .const import DOMAIN, SAMPLE_CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH
from .controller import PipelineController
from .conversation_helpers import convert_intent_errors, intent_input_language
from .error import PipelineRunValidationError, TextToSpeechError
from .models import PipelineEvent, PipelineEventType, PipelineStage
from .response_audio import tts_options

if TYPE_CHECKING:
    from .run import PipelineInput

_LOGGER = logging.getLogger(__name__)

END_REASON_HANG_UP = "hang_up"
END_REASON_CLOSED = "closed"
END_REASON_ERROR = "error"

LIVE_SESSION_PROMPT = (
    "You are in a live voice call with the user. "
    "Keep your answers short, as in a spoken conversation. "
    "The user can interrupt you. Then stop and listen, the call continues. "
    "Call the hang_up tool only after the user says goodbye or asks to end the "
    "call. Say goodbye before you call it."
)

_OUTPUT_CHUNK_MS = 20
# Speech that the output sends ahead of real time, to absorb timing jitter.
# Speech that was sent cannot be dropped when the user interrupts.
_OUTPUT_LOOKAHEAD = 0.1
# Speech that waits for a consumer that never reads
_OUTPUT_MAX_QUEUED_SECONDS = 120
# Seconds that the last speech can take longer than its length to be sent
_OUTPUT_DRAIN_MARGIN = 2


class _HangUpTool(llm.Tool):
    """Tool to end a live session."""

    name = "hang_up"
    description = (
        "End the voice call. Use it only after the user says goodbye or asks "
        "to end the call."
    )
    parameters = probatio.Schema({})
    integration = DOMAIN

    def __init__(self, hang_up: Callable[[], None]) -> None:
        """Initialize the tool."""
        self._hang_up = hang_up

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """End the session."""
        self._hang_up()
        return llm.ToolResult(data={"success": True})


class LiveSessionAPI(llm.API):
    """LLM API of one live session.

    Each session has its own ID, so a chat log gets a new instance for a new
    session.
    """

    def __init__(self, hass: HomeAssistant, hang_up: Callable[[], None]) -> None:
        """Initialize the API."""
        super().__init__(
            hass=hass, id=f"live_session_{ulid_now()}", name="Live session"
        )
        self._hang_up = hang_up

    @override
    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return the instance of the API."""
        return llm.APIInstance(
            api=self,
            api_prompt=LIVE_SESSION_PROMPT,
            llm_context=llm_context,
            tools=[_HangUpTool(self._hang_up)],
        )


class _PacedAudioOutput:
    """Speech of a live session, as one audio stream at real time.

    The stream has silence when there is no speech. A player and an audio
    converter then never wait for data, and speech that is still queued can be
    dropped when the user interrupts.
    """

    def __init__(self, response_audio: tts.AudioStream) -> None:
        """Initialize the output."""
        self._response_audio = response_audio
        self._queue = bytearray()
        self._bytes_per_second = 0
        self._bytes_per_chunk = 0
        self._max_queued = 0
        self._started = False
        self._finished = False
        self._empty = asyncio.Event()
        self._empty.set()

    @callback
    def async_start(self, pcm_format: tts.PcmFormat) -> None:
        """Set the format of the raw PCM audio."""
        if self._started:
            raise RuntimeError("The audio output of this session already started")
        self._started = True
        bytes_per_second = (
            pcm_format.sample_rate * pcm_format.sample_width * pcm_format.channels
        )
        self._bytes_per_second = bytes_per_second
        self._bytes_per_chunk = bytes_per_second * _OUTPUT_CHUNK_MS // 1000
        self._max_queued = bytes_per_second * _OUTPUT_MAX_QUEUED_SECONDS
        self._response_audio.async_set_audio_stream(pcm_format, self._async_stream())

    @callback
    def async_write(self, chunk: bytes) -> None:
        """Queue speech."""
        if not self._started:
            raise RuntimeError("The audio output of this session did not start")
        if self._finished or len(self._queue) > self._max_queued:
            return
        self._queue += chunk
        self._empty.clear()

    @callback
    def async_clear(self) -> None:
        """Drop the queued speech."""
        self._queue.clear()
        self._empty.set()

    async def async_drain(self) -> None:
        """Wait until the queued speech was sent, or should have been sent."""
        if not self._started:
            return
        queued_seconds = len(self._queue) / self._bytes_per_second
        with suppress(TimeoutError):
            async with asyncio.timeout(queued_seconds + _OUTPUT_DRAIN_MARGIN):
                await self._empty.wait()

    @callback
    def async_finish(self) -> None:
        """End the stream."""
        self._finished = True
        if not self._started:
            # Nothing was said. End the stream for a consumer that waits.
            self._response_audio.delete()

    async def _async_stream(self) -> AsyncGenerator[bytes]:
        """Yield the speech at real time, and silence between speech."""
        loop = asyncio.get_running_loop()
        size = self._bytes_per_chunk
        silence = bytes(size)
        next_chunk_at = loop.time() - _OUTPUT_LOOKAHEAD
        while not self._finished:
            if len(self._queue) >= size:
                chunk = bytes(self._queue[:size])
                del self._queue[:size]
            elif self._queue:
                chunk = bytes(self._queue) + bytes(size - len(self._queue))
                self._queue.clear()
            else:
                chunk = silence
                self._empty.set()
            yield chunk

            next_chunk_at += _OUTPUT_CHUNK_MS / 1000
            delay = next_chunk_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -_OUTPUT_LOOKAHEAD:
                # The consumer did not read for a time. Do not send the missed
                # time as a burst.
                next_chunk_at = loop.time() - _OUTPUT_LOOKAHEAD


class _LiveSessionProcessor:
    """Process a run that is one live session with a conversation entity.

    The audio of the user and the audio of the entity stay open until the
    entity hangs up or the user closes the connection.
    """

    def __init__(self, host: PipelineController) -> None:
        """Initialize the processor."""
        self.host = host
        self.response_audio: tts.AudioStream | None = None
        self._agent_id: str | None = None
        self._audio_input = AudioInput(host, find_command_end=False)
        self._output: _PacedAudioOutput | None = None
        self._hung_up = asyncio.Event()

    @property
    def supports_streaming_response(self) -> bool | None:
        """Return whether response audio can be streamed."""
        return True

    @callback
    def invalidate(self) -> None:
        """Invalidate this processor's active input."""

    @callback
    def cleanup(self) -> None:
        """Clean up resources when a run stops early."""
        if self._output is not None:
            self._output.async_finish()
        if self.response_audio is not None:
            self.response_audio.delete()
            self.response_audio = None

    async def async_validate(self, request: PipelineInput) -> None:
        """Validate the run input and prepare the audio output."""
        if (
            self.host.start_stage != PipelineStage.STT
            or self.host.end_stage != PipelineStage.TTS
        ):
            raise PipelineRunValidationError(
                "a live session starts with speech-to-text and ends with text-to-speech"
            )
        agent_info = conversation.async_get_agent_info(
            self.host.hass,
            self.host.pipeline.conversation_engine or conversation.HOME_ASSISTANT_AGENT,
        )
        if agent_info is None or not agent_info.supports_live:
            raise PipelineRunValidationError(
                "the pipeline does not support live sessions"
            )
        self._agent_id = agent_info.id
        validate_audio_input(request)

        options = tts_options(self.host, None)
        try:
            self.response_audio = tts.async_create_audio_stream(
                self.host.hass, options=options, live=True
            )
        except HomeAssistantError as err:
            raise TextToSpeechError(
                code="tts-not-supported",
                message=f"Response audio does not support options {options}: {err}",
            ) from err

    async def async_execute(self, request: PipelineInput) -> None:
        """Hold the session."""
        try:
            await self._async_hold_session(request)
        finally:
            if self._output is not None:
                self._output.async_finish()
            await self._audio_input.async_close_run()

    async def _async_hold_session(self, request: PipelineInput) -> None:
        """Hold the session until the entity hangs up or the user closes it."""
        if TYPE_CHECKING:
            assert self.response_audio is not None
            assert self._agent_id is not None

        audio_stream = await self._audio_input.async_open(request)
        if audio_stream is None:
            # The wake word that starts the audio was refused
            self.cleanup()
            return

        self.host.start_debug_recording(f"01_live_input-{self._agent_id}")
        self._output = _PacedAudioOutput(self.response_audio)
        session = conversation.LiveSession(
            context=self.host.context,
            conversation_id=request.session.conversation_id,
            device_id=self.host.device_id,
            satellite_id=self.host.satellite_id,
            language=intent_input_language(self.host.pipeline),
            agent_id=self._agent_id,
            input_format=tts.PcmFormat(
                sample_rate=SAMPLE_RATE,
                sample_width=SAMPLE_WIDTH,
                channels=SAMPLE_CHANNELS,
            ),
            audio_input=self._async_input_audio(audio_stream),
            audio_output=self._output,
            llm_api=LiveSessionAPI(self.host.hass, self._async_hang_up),
            extra_system_prompt=request.conversation_extra_system_prompt,
            async_turn_start=self._async_turn_start,
            async_turn_end=self._async_turn_end,
        )

        @callback
        def chat_log_delta_listener(
            chat_log: conversation.ChatLog, delta: dict
        ) -> None:
            """Forward a chat log delta."""
            self.host.process_event(
                PipelineEvent(PipelineEventType.CHAT_LOG_DELTA, {"delta": delta})
            )

        self.host.end_reason = END_REASON_CLOSED
        try:
            with (
                convert_intent_errors(),
                chat_session.async_get_chat_session(
                    self.host.hass,
                    request.session.conversation_id,
                    context=self.host.context,
                ) as conversation_session,
                conversation.async_get_chat_log(
                    self.host.hass,
                    conversation_session,
                    chat_log_delta_listener=chat_log_delta_listener,
                ),
            ):
                await conversation.async_converse_live(self.host.hass, session)
        except Exception:
            self.host.end_reason = END_REASON_ERROR
            raise

        # The run ends after the last speech was sent
        await self._output.async_drain()
        if self._hung_up.is_set():
            self.host.end_reason = END_REASON_HANG_UP

    async def _async_input_audio(
        self, audio_stream: AsyncIterable[EnhancedAudioChunk]
    ) -> AsyncGenerator[bytes]:
        """Yield the audio of the user until the session must end."""
        async for chunk in _async_stream_until_stopped(audio_stream, self._hung_up):
            self.host.capture_audio(chunk.audio)
            yield chunk.audio

    @callback
    def _async_hang_up(self) -> None:
        """End the input. The entity finishes its response and returns."""
        self._hung_up.set()

    @callback
    def _async_turn_start(self, role: conversation.LiveTurnRole) -> None:
        """Forward the start of a turn."""
        self.host.process_event(
            PipelineEvent(PipelineEventType.TURN_START, {"role": role})
        )

    @callback
    def _async_turn_end(self, role: conversation.LiveTurnRole) -> None:
        """Forward the end of a turn."""
        self.host.process_event(
            PipelineEvent(PipelineEventType.TURN_END, {"role": role})
        )
