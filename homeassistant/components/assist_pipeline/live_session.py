"""Assist pipeline processor for live sessions with a live conversation entity."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import aclosing, suppress
import logging
from typing import TYPE_CHECKING

from homeassistant.components import conversation, live_conversation, tts
from homeassistant.core import callback
from homeassistant.helpers import chat_session

from .agent_pipeline import _async_stream_until_stopped
from .audio_enhancer import EnhancedAudioChunk
from .audio_input import AudioInput, validate_audio_input
from .const import MS_PER_CHUNK, SAMPLE_CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH
from .controller import PipelineController
from .conversation_helpers import convert_intent_errors, intent_input_language
from .error import PipelineRunValidationError
from .live_audio import LiveAudioStream
from .models import PipelineEvent, PipelineEventType, PipelineStage
from .pipeline import async_pipeline_supports_live
from .response_audio import tts_options

if TYPE_CHECKING:
    from .run import PipelineInput

_LOGGER = logging.getLogger(__name__)

END_REASON_HANG_UP = "hang_up"
END_REASON_CLOSED = "closed"
END_REASON_SILENCE = "silence"
END_REASON_ERROR = "error"

_OUTPUT_CHUNK_MS = 20
# Speech that the output sends ahead of real time, to absorb timing jitter.
# Speech that was sent cannot be dropped when the user interrupts.
_OUTPUT_LOOKAHEAD = 0.1
# Speech that waits for a consumer that never reads
_OUTPUT_MAX_QUEUED_SECONDS = 120
# Seconds that the last speech can take longer than its length to be sent
_OUTPUT_DRAIN_MARGIN = 2

# Seconds without speech at the start of a session for one command, after which
# the entity shows that it listens
_LISTENING_MESSAGE_SECONDS = 1
_LISTENING_MESSAGE = (
    "The user started a new session now and did not speak yet. "
    'Say only "Hm?" as a short question with a rising tone, as a person does '
    "who waits to hear what someone wants. "
    "Do not call a tool. Then wait for the user."
)
# Seconds without speech after which the entity gets a system message
_SILENCE_MESSAGE_SECONDS = 7
# Seconds without speech after the system message, after which the session ends
_SILENCE_CLOSE_SECONDS = 7
_SILENCE_MESSAGE = (
    f"Nobody spoke for {_SILENCE_MESSAGE_SECONDS} seconds. Ask if the user is "
    "still there, or say goodbye and end the call."
)
# Seconds after a hang up in which the user can still speak, in a session that
# shows that it listens. Speech of the user keeps the session open.
_FOLLOW_UP_SECONDS = 2
_SPEECH_THRESHOLD = 0.5
# Seconds of speech of the user that end a silence
_SPEECH_SECONDS = 0.5
# Seconds without speech after which speech of the user starts from zero
_SPEECH_GAP_SECONDS = 0.3


class _PacedAudioOutput:
    """Speech of a live session, as one audio stream at real time.

    The stream has silence when there is no speech. A player and an audio
    converter then never wait for data, and speech that is still queued can be
    dropped when the user interrupts.
    """

    def __init__(
        self, response_audio: LiveAudioStream, hang_up: Callable[[], None]
    ) -> None:
        """Initialize the output."""
        self._response_audio = response_audio
        self._hang_up = hang_up
        self.hung_up = False
        self._queue = bytearray()
        self._bytes_per_second = 0
        self._bytes_per_chunk = 0
        self._chunk_seconds = 0.0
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
        bytes_per_frame = pcm_format.sample_width * pcm_format.channels
        bytes_per_second = pcm_format.sample_rate * bytes_per_frame
        self._bytes_per_second = bytes_per_second
        # Whole samples in each chunk
        self._bytes_per_chunk = (
            pcm_format.sample_rate * _OUTPUT_CHUNK_MS // 1000
        ) * bytes_per_frame
        self._chunk_seconds = self._bytes_per_chunk / bytes_per_second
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
    def async_clear(self) -> int:
        """Drop the queued speech. Return the number of bytes dropped."""
        dropped = len(self._queue)
        self._queue.clear()
        self._empty.set()
        return dropped

    @property
    def speaking(self) -> bool:
        """Return if speech is queued."""
        return bool(self._queue)

    @callback
    def async_hang_up(self) -> None:
        """End the session. The queued speech is still sent."""
        self.hung_up = True
        self._hang_up()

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

            next_chunk_at += self._chunk_seconds
            delay = next_chunk_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            elif delay < -_OUTPUT_LOOKAHEAD:
                # The consumer did not read for a time. Do not send the missed
                # time as a burst.
                next_chunk_at = loop.time() - _OUTPUT_LOOKAHEAD


class _LiveSessionProcessor:
    """Process a run that is one live session with a live conversation entity.

    The audio of the user and the audio of the entity stay open until the
    entity hangs up or the user closes the connection.
    """

    def __init__(
        self, host: PipelineController, start_message: str | None, single_command: bool
    ) -> None:
        """Initialize the processor."""
        self.host = host
        self._start_message = start_message
        self._single_command = single_command
        self.response_audio: LiveAudioStream | None = None
        self._agent_id: str | None = None
        self._audio_input = AudioInput(host, find_command_end=False, score_speech=True)
        self._output: _PacedAudioOutput | None = None
        self._hung_up = asyncio.Event()
        # The entity hung up, and the user can still speak
        self._hang_up_pending = False
        self._user_closed = False
        self._system_messages: asyncio.Queue[str | None] = asyncio.Queue()
        # Whole milliseconds, so the sums are exact
        self._silence_ms = 0
        self._speech_ms = 0
        self._speech_gap_ms = 0
        self._silence_message_sent = False
        self._listening_message_sent = False
        # Someone spoke in this session
        self._spoken = False
        self._user_spoke = False
        self._close_timeout: asyncio.Timeout | None = None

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
        pipeline_id = self.host.pipeline.id
        if not async_pipeline_supports_live(self.host.hass, pipeline_id):
            raise PipelineRunValidationError(
                "the pipeline does not support live sessions"
            )
        # The ID of the pipeline of a live conversation entity is the entity ID
        self._agent_id = pipeline_id
        validate_audio_input(request)

        self.response_audio = LiveAudioStream(
            self.host.hass, tts_options(self.host, None)
        )

    async def async_execute(self, request: PipelineInput) -> None:
        """Hold the session."""
        try:
            await self._async_hold_session(request)
        finally:
            _LOGGER.debug("The live session ended, reason: %s", self.host.end_reason)
            self.cleanup()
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
        self._output = _PacedAudioOutput(self.response_audio, self._async_hang_up)
        session = live_conversation.LiveSession(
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
            start_message=self._start_message,
            extra_system_prompt=request.conversation_extra_system_prompt,
            system_messages=self._async_system_messages(),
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
                ) as chat_log,
            ):
                content_count = len(chat_log.content)
                try:
                    async with asyncio.timeout(None) as close_timeout:
                        self._close_timeout = close_timeout
                        await live_conversation.async_converse(self.host.hass, session)
                except TimeoutError:
                    if not close_timeout.expired():
                        raise
                    _LOGGER.debug(
                        "Live conversation entity %s did not return after the user "
                        "closed the live session",
                        self._agent_id,
                    )
                if self._listening_message_sent and not self._user_spoke:
                    # An entity that finds its answer to the listening message
                    # in the chat log does not answer the next one
                    del chat_log.content[content_count:]
        except Exception:
            self.host.end_reason = END_REASON_ERROR
            raise

        if self._user_closed:
            return
        # The run ends after the last speech was sent
        await self._output.async_drain()
        if self._hung_up.is_set():
            self.host.end_reason = END_REASON_HANG_UP

    async def _async_input_audio(
        self, audio_stream: AsyncIterable[EnhancedAudioChunk]
    ) -> AsyncGenerator[bytes]:
        """Yield the audio of the user until the session must end."""
        async with aclosing(
            _async_stream_until_stopped(audio_stream, self._hung_up)
        ) as stream:
            async for chunk in stream:
                self.host.capture_audio(chunk.audio)
                yield chunk.audio
                if self._async_silence_limit_reached(chunk):
                    _LOGGER.debug("Ending the live session after silence")
                    self.host.end_reason = END_REASON_SILENCE
                    break
        self._system_messages.put_nowait(None)
        if self._hung_up.is_set():
            return
        # The session is closed. Nobody hears the speech that is left.
        self._user_closed = True
        if self._output is not None:
            self._output.async_clear()
            self._output.async_finish()
        if self._close_timeout is not None:
            self._close_timeout.reschedule(
                asyncio.get_running_loop().time()
                + live_conversation.LIVE_SESSION_CLOSE_TIMEOUT
            )

    @callback
    def _async_silence_limit_reached(self, chunk: EnhancedAudioChunk) -> bool:
        """Count the silence and send a system message. Return if the session must end."""
        if TYPE_CHECKING:
            assert self._output is not None
        if self._output.speaking:
            self._spoken = True
            self._silence_ms = 0
            self._speech_ms = 0
            return False
        if (chunk.speech_probability or 0.0) > _SPEECH_THRESHOLD:
            self._speech_ms += MS_PER_CHUNK
            self._speech_gap_ms = 0
            if self._speech_ms >= _SPEECH_SECONDS * 1000:
                self._spoken = True
                self._user_spoke = True
                self._silence_ms = 0
                self._silence_message_sent = False
                if self._hang_up_pending:
                    # The user is not done
                    self._hang_up_pending = False
                    self._output.hung_up = False
            return False
        self._silence_ms += MS_PER_CHUNK
        self._speech_gap_ms += MS_PER_CHUNK
        if self._speech_gap_ms >= _SPEECH_GAP_SECONDS * 1000:
            # Short sounds that are far apart are not speech
            self._speech_ms = 0
        if self._speech_ms:
            # The user can be in the middle of a word
            return False
        if self._hang_up_pending:
            if self._silence_ms >= _FOLLOW_UP_SECONDS * 1000:
                self._hung_up.set()
            return False
        if self._silence_message_sent:
            return self._silence_ms >= _SILENCE_CLOSE_SECONDS * 1000
        message, seconds = _SILENCE_MESSAGE, _SILENCE_MESSAGE_SECONDS
        if self._single_command:
            if self._spoken:
                # The entity asks no question in a session for one command.
                # The session ends without a sound.
                return self._silence_ms >= (seconds + _SILENCE_CLOSE_SECONDS) * 1000
            message, seconds = _LISTENING_MESSAGE, _LISTENING_MESSAGE_SECONDS
        if self._silence_ms >= seconds * 1000:
            self._silence_message_sent = True
            self._listening_message_sent = self._single_command
            self._silence_ms = 0
            _LOGGER.debug(
                "Sending a system message after %s seconds of silence", seconds
            )
            self._system_messages.put_nowait(message)
        return False

    async def _async_system_messages(self) -> AsyncGenerator[str]:
        """Yield the system messages for the entity until the audio of the user ends."""
        while (message := await self._system_messages.get()) is not None:
            yield message

    @callback
    def _async_hang_up(self) -> None:
        """End the input. The entity finishes its response and returns."""
        if not self._single_command:
            self._hung_up.set()
            return
        # The input ends when the user says nothing after the speech of the entity
        self._hang_up_pending = True
        self._silence_ms = 0
