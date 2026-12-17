"""Live sessions of a live conversation entity with a satellite or an app."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass
import logging
from pathlib import Path
from queue import Queue
from threading import Thread
import time
from typing import TYPE_CHECKING, Any

from homeassistant.components import conversation, tts
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import chat_session
from homeassistant.util import ulid as ulid_util
from homeassistant.util.limited_size_dict import LimitedSizeDict

from .agent_pipeline import _async_stream_until_stopped
from .audio_enhancer import EnhancedAudioChunk
from .audio_input import AudioInput
from .const import (
    CONF_DEBUG_RECORDING_DIR,
    DATA_CONFIG,
    DATA_LAST_WAKE_UP,
    MS_PER_CHUNK,
    SAMPLE_CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    WAKE_WORD_COOLDOWN,
)
from .conversation_helpers import convert_intent_errors
from .error import DuplicateWakeUpDetectedError, PipelineError
from .live_audio import LiveAudioStream
from .models import (
    AudioSettings,
    PipelineEvent,
    PipelineEventCallback,
    PipelineEventType,
    PipelineStage,
)
from .run import STORED_PIPELINE_RUNS, _pipeline_debug_recording_thread_proc
from .runtime import KEY_ASSIST_PIPELINE, PipelineRunDebug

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


@callback
def async_is_live_conversation_entity(
    hass: HomeAssistant, assistant_id: str | None
) -> bool:
    """Return whether the ID of an assistant is a live conversation entity.

    An assistant is a pipeline or a conversation entity. None is the preferred
    pipeline. A live conversation entity is a loaded conversation entity that
    supports live sessions.
    """
    return (
        assistant_id is not None
        and assistant_id.startswith(f"{conversation.DOMAIN}.")
        and (agent_info := conversation.async_get_agent_info(hass, assistant_id))
        is not None
        and agent_info.supports_live
    )


@dataclass(frozen=True)
class _LiveAudioRequest:
    """The audio of the user, as the audio input reads it."""

    stt_stream: AsyncIterable[bytes]
    wake_word_phrase: str | None
    wake_word_audio_ms: int | None


class LiveRun:
    """One live session of a live conversation entity with a satellite or an app.

    The audio of the user and the audio of the entity stay open until the
    entity hangs up or the user closes the connection. The run has no pipeline
    and no stages.
    """

    # The audio of the user starts after the wake word
    start_stage = PipelineStage.STT

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        context: Context,
        entity_id: str,
        event_callback: PipelineEventCallback,
        start_message: str | None = None,
        single_command: bool = False,
        extra_system_prompt: str | None = None,
        audio_output_options: dict[str, Any] | None = None,
        audio_settings: AudioSettings | None = None,
        runner_data: Any | None = None,
        device_id: str | None = None,
        satellite_id: str | None = None,
    ) -> None:
        """Initialize the run.

        The live conversation entity says start_message first. With
        single_command, the session is for one command of the user.
        """
        self.hass = hass
        self.context = context
        self.entity_id = entity_id
        self.audio_settings = audio_settings or AudioSettings()
        self.device_id = device_id
        self.satellite_id = satellite_id
        self.id = ulid_util.ulid_now()
        self.wake_word_verification: str | None = None
        self._event_callback = event_callback
        self._start_message = start_message
        self._single_command = single_command
        self._extra_system_prompt = extra_system_prompt
        self._audio_output_options = audio_output_options or {}
        self._runner_data = runner_data
        self._debug = PipelineRunDebug()
        self._debug_recording_thread: Thread | None = None
        self._debug_recording_queue: Queue[str | bytes | None] | None = None
        self._end_reason: str | None = None
        self._audio_input = AudioInput(self, find_command_end=False, score_speech=True)
        self._response_audio: LiveAudioStream | None = None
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

    @callback
    def process_event(self, event: PipelineEvent) -> None:
        """Send an event to the listener and keep it for the debug view."""
        self._event_callback(event)
        self._debug.events.append(event)

    @callback
    def accept_wake_word(self, wake_word_phrase: str) -> None:
        """Apply the duplicate wake-up policy of Home Assistant."""
        last_wake_up = self.hass.data[DATA_LAST_WAKE_UP].get(wake_word_phrase)
        if (
            last_wake_up is not None
            and (time.monotonic() - last_wake_up) < WAKE_WORD_COOLDOWN
        ):
            _LOGGER.debug("Duplicate wake-up detected for %s", wake_word_phrase)
            raise DuplicateWakeUpDetectedError(wake_word_phrase)
        self.hass.data[DATA_LAST_WAKE_UP][wake_word_phrase] = time.monotonic()

    @callback
    def capture_audio(self, audio_bytes: bytes | None) -> None:
        """Give an audio chunk to the debug recording and the device capture."""
        if self._debug_recording_queue is not None:
            self._debug_recording_queue.put_nowait(audio_bytes)

        if self.device_id is None:
            return
        audio_queue = self.hass.data[KEY_ASSIST_PIPELINE].device_audio_queues.get(
            self.device_id
        )
        if audio_queue is None:
            return
        try:
            audio_queue.queue.put_nowait(audio_bytes)
        except asyncio.QueueFull:
            audio_queue.overflow = True
            _LOGGER.warning("Audio queue full for device %s", self.device_id)

    @callback
    def start_debug_recording(self, name: str) -> None:
        """Start a new debug WAV file if recording is active."""
        if self._debug_recording_queue is not None:
            self._debug_recording_queue.put_nowait(name)

    async def async_run(
        self,
        audio_stream: AsyncIterable[bytes],
        *,
        conversation_id: str | None = None,
        wake_word_phrase: str | None = None,
        wake_word_audio_ms: int | None = None,
    ) -> None:
        """Hold the session and send its events. Return when the session is over.

        audio_stream is 16 kHz, 16-bit, mono PCM audio. With wake_word_audio_ms,
        it starts with the audio of wake_word_phrase.
        """
        request = _LiveAudioRequest(audio_stream, wake_word_phrase, wake_word_audio_ms)
        self._response_audio = LiveAudioStream(self.hass, self._audio_output_options)
        try:
            try:
                # The session checks the owner with the context of the user
                with chat_session.async_get_chat_session(
                    self.hass, conversation_id, context=None
                ) as session:
                    self._start(session.conversation_id)
                    await self._async_hold_session(request, session.conversation_id)
            finally:
                _LOGGER.debug("The live session ended, reason: %s", self._end_reason)
                if self._output is not None:
                    self._output.async_finish()
                self._response_audio.delete()
                await self._audio_input.async_close_run()
        except PipelineError as err:
            self.process_event(
                PipelineEvent(
                    PipelineEventType.ERROR,
                    {"code": err.code, "message": err.message},
                )
            )
        finally:
            await self._async_end()

    def _start(self, conversation_id: str) -> None:
        """Start the debug data and send the run-start event."""
        if TYPE_CHECKING:
            assert self._response_audio is not None
        pipeline_debug = self.hass.data[KEY_ASSIST_PIPELINE].pipeline_debug
        if self.entity_id not in pipeline_debug:
            pipeline_debug[self.entity_id] = LimitedSizeDict(
                size_limit=STORED_PIPELINE_RUNS
            )
        pipeline_debug[self.entity_id][self.id] = self._debug

        if debug_recording_dir := self.hass.data[DATA_CONFIG].get(
            CONF_DEBUG_RECORDING_DIR
        ):
            self._debug_recording_queue = Queue()
            self._debug_recording_thread = Thread(
                target=_pipeline_debug_recording_thread_proc,
                args=(
                    Path(debug_recording_dir, self.device_id or "", self.entity_id)
                    / str(time.monotonic_ns()),
                    self._debug_recording_queue,
                ),
                daemon=True,
            )
            self._debug_recording_thread.start()

        data: dict[str, Any] = {
            "entity_id": self.entity_id,
            "conversation_id": conversation_id,
            "live": True,
            "tts_output": {
                "token": self._response_audio.token,
                "url": self._response_audio.url,
                "mime_type": self._response_audio.content_type,
                "stream_response": True,
            },
        }
        if self.satellite_id is not None:
            data["satellite_id"] = self.satellite_id
        if self._runner_data is not None:
            data["runner_data"] = self._runner_data
        self.process_event(PipelineEvent(PipelineEventType.RUN_START, data))

    async def _async_end(self) -> None:
        """Stop the debug recording and send the run-end event."""
        self.capture_audio(None)
        if self._debug_recording_thread is not None:
            await self.hass.async_add_executor_job(self._debug_recording_thread.join)
            self._debug_recording_queue = None
            self._debug_recording_thread = None
        data: dict[str, Any] = {}
        if self.wake_word_verification is not None:
            data["wake_word_verification"] = self.wake_word_verification
        if self._end_reason is not None:
            data["reason"] = self._end_reason
        self.process_event(PipelineEvent(PipelineEventType.RUN_END, data or None))

    async def _async_hold_session(
        self, request: _LiveAudioRequest, conversation_id: str
    ) -> None:
        """Hold the session until the entity hangs up or the user closes it."""
        if TYPE_CHECKING:
            assert self._response_audio is not None

        audio_stream = await self._audio_input.async_open(request)
        if audio_stream is None:
            # The wake word that starts the audio was refused
            return

        self.start_debug_recording(f"01_live_input-{self.entity_id}")
        self._output = _PacedAudioOutput(self._response_audio, self._async_hang_up)
        session = conversation.LiveSession(
            context=self.context,
            conversation_id=conversation_id,
            device_id=self.device_id,
            satellite_id=self.satellite_id,
            language=self.hass.config.language,
            agent_id=self.entity_id,
            input_format=tts.PcmFormat(
                sample_rate=SAMPLE_RATE,
                sample_width=SAMPLE_WIDTH,
                channels=SAMPLE_CHANNELS,
            ),
            audio_input=self._async_input_audio(audio_stream),
            audio_output=self._output,
            start_message=self._start_message,
            extra_system_prompt=self._extra_system_prompt,
            system_messages=self._async_system_messages(),
        )

        @callback
        def chat_log_delta_listener(
            chat_log: conversation.ChatLog, delta: dict
        ) -> None:
            """Forward a chat log delta."""
            self.process_event(
                PipelineEvent(PipelineEventType.CHAT_LOG_DELTA, {"delta": delta})
            )

        self._end_reason = END_REASON_CLOSED
        try:
            with (
                convert_intent_errors(),
                chat_session.async_get_chat_session(
                    self.hass, conversation_id, context=self.context
                ) as conversation_session,
                conversation.async_get_chat_log(
                    self.hass,
                    conversation_session,
                    chat_log_delta_listener=chat_log_delta_listener,
                ) as chat_log,
            ):
                content_count = len(chat_log.content)
                try:
                    async with asyncio.timeout(None) as close_timeout:
                        self._close_timeout = close_timeout
                        await conversation.async_converse_live(self.hass, session)
                except TimeoutError:
                    if not close_timeout.expired():
                        raise
                    _LOGGER.debug(
                        "Live conversation entity %s did not return after the user "
                        "closed the live session",
                        self.entity_id,
                    )
                if self._listening_message_sent and not self._user_spoke:
                    # An entity that finds its answer to the listening message
                    # in the chat log does not answer the next one
                    del chat_log.content[content_count:]
        except Exception:
            self._end_reason = END_REASON_ERROR
            raise

        if self._user_closed:
            return
        # The run ends after the last speech was sent
        await self._output.async_drain()
        if self._hung_up.is_set():
            self._end_reason = END_REASON_HANG_UP

    async def _async_input_audio(
        self, audio_stream: AsyncIterable[EnhancedAudioChunk]
    ) -> AsyncGenerator[bytes]:
        """Yield the audio of the user until the session must end."""
        async with aclosing(
            _async_stream_until_stopped(audio_stream, self._hung_up)
        ) as stream:
            async for chunk in stream:
                self.capture_audio(chunk.audio)
                yield chunk.audio
                if self._async_silence_limit_reached(chunk):
                    _LOGGER.debug("Ending the live session after silence")
                    self._end_reason = END_REASON_SILENCE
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
                + conversation.LIVE_SESSION_CLOSE_TIMEOUT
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
