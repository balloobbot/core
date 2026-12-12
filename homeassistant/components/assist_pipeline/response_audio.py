"""Response audio streams and text-to-speech for Assist pipelines."""

import asyncio
from collections.abc import AsyncGenerator
import logging
from pathlib import Path
from time import monotonic
from typing import Any, override

from homeassistant.components import tts
from homeassistant.components.tts import TextToSpeechCommonOption
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import language as language_util

from .const import SAMPLE_CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH
from .controller import PipelineController
from .error import TextToSpeechError
from .models import PipelineEvent, PipelineEventType

_LOGGER = logging.getLogger(__name__)


class AudioStream(tts.Stream):
    """Stream of response audio that does not come from a text-to-speech engine.

    Satellites use it like a tts.ResultStream.
    """

    def __init__(self, hass: HomeAssistant, options: dict | None = None) -> None:
        """Create the stream."""
        super().__init__(hass, options)
        self._source: asyncio.Future[tts.TTSCache | tts.ResultStream] = (
            hass.loop.create_future()
        )

    @callback
    def async_set_audio_stream(
        self, pcm_format: tts.PcmFormat, audio_stream: AsyncGenerator[bytes]
    ) -> None:
        """Set the raw PCM audio. It is converted to the preferred format."""
        if self._source.done():
            return
        self.async_mark_used()
        cache = tts.TTSCache(
            cache_key=self.token,
            extension=self.extension,
            data_gen=tts.async_convert_pcm_audio(
                self.hass, pcm_format, audio_stream, self.options
            ),
        )
        self._source.set_result(cache)
        self.hass.async_create_background_task(
            self._async_load_cache(cache), "assist_pipeline_load_audio_stream"
        )

    @callback
    def async_set_result_stream(self, result_stream: tts.ResultStream) -> None:
        """Use the speech of a text-to-speech result instead.

        The result must have the preferred format of this stream.
        """
        if self._source.done():
            return
        self.async_mark_used()
        self._source.set_result(result_stream)

    async def _async_load_cache(self, cache: tts.TTSCache) -> None:
        """Load the audio, so that it can be streamed more than once."""
        try:
            await cache.async_load_data()
        except Exception as err:  # pylint: disable=broad-except  # noqa: BLE001
            _LOGGER.error("Error getting audio from stream: %s", err)

    @override
    async def async_stream_result(self) -> AsyncGenerator[bytes]:
        source = await self._source
        if isinstance(source, tts.TTSCache):
            stream = source.async_stream_data()
        else:
            stream = source.async_stream_result()

        async for chunk in stream:
            self.last_used = monotonic()
            yield chunk

    @callback
    @override
    def async_get_media_path(self) -> Path | None:
        """Return the path to the audio on disk, if available.

        Only the speech of a text-to-speech result can be on disk.
        """
        if self._source.done() and isinstance(
            source := self._source.result(), tts.ResultStream
        ):
            return source.async_get_media_path()
        return None


@callback
def async_resolve_tts_engine_language_voice(
    hass: HomeAssistant, language: str, engine_id: str | None = None
) -> tuple[str, str, str | None] | None:
    """Return a TTS engine, the default one if not given, its language and voice."""
    if engine_id is None and (engine_id := tts.async_default_engine(hass)) is None:
        return None
    if (engine := tts.get_engine_instance(hass, engine_id)) is None:
        return None

    if languages := language_util.matches(
        language, engine.supported_languages, country=hass.config.country
    ):
        voices = engine.async_get_supported_voices(languages[0])
        return (engine_id, languages[0], voices[0].voice_id if voices else None)

    _LOGGER.debug(
        "Text-to-speech engine '%s' does not support language '%s'",
        engine_id,
        language,
    )
    return None


@callback
def tts_options(host: PipelineController, voice: str | None) -> dict[str, Any]:
    """Return the options of the response audio."""
    options: dict[str, Any] = {}
    if voice is not None:
        options[TextToSpeechCommonOption.VOICE] = voice

    if isinstance(host.tts_audio_output, dict):
        options.update(host.tts_audio_output)
    elif isinstance(host.tts_audio_output, str):
        options[TextToSpeechCommonOption.PREFERRED_FORMAT] = host.tts_audio_output
        if host.tts_audio_output == "wav":
            # 16 Khz, 16-bit mono
            options[TextToSpeechCommonOption.PREFERRED_SAMPLE_RATE] = SAMPLE_RATE
            options[TextToSpeechCommonOption.PREFERRED_SAMPLE_CHANNELS] = (
                SAMPLE_CHANNELS
            )
            options[TextToSpeechCommonOption.PREFERRED_SAMPLE_BYTES] = SAMPLE_WIDTH
    return options


@callback
def async_create_tts_stream(
    host: PipelineController, engine: str, language: str | None, voice: str | None
) -> tts.ResultStream:
    """Create the stream of the response audio of a text-to-speech engine."""
    options = tts_options(host, voice)
    try:
        return tts.async_create_stream(
            hass=host.hass,
            engine=engine,
            language=language,
            options=options,
        )
    except HomeAssistantError as err:
        raise TextToSpeechError(
            code="tts-not-supported",
            message=(
                f"Text-to-speech engine {engine} "
                f"does not support language {language}"
                f" or options {options}:"
                f" {err}"
            ),
        ) from err


@callback
def async_text_to_speech(
    host: PipelineController,
    tts_stream: tts.ResultStream | AudioStream,
    tts_input: str,
    *,
    engine: str | None,
    streamed: bool,
    override_media_path: Path | None = None,
) -> None:
    """Speak the response, unless it already streams into the response audio."""
    host.process_event(
        PipelineEvent(
            PipelineEventType.TTS_START,
            {
                "engine": engine,
                "language": host.pipeline.tts_language,
                "voice": host.pipeline.tts_voice,
                "tts_input": tts_input,
                "acknowledge_override": override_media_path is not None,
            },
        )
    )

    if isinstance(tts_stream, tts.ResultStream):
        if override_media_path:
            tts_stream.async_override_result(override_media_path)
        elif not streamed:
            tts_stream.async_set_message(tts_input)

    tts_output = {
        "media_id": tts_stream.media_source_id,
        "token": tts_stream.token,
        "url": tts_stream.url,
        "mime_type": tts_stream.content_type,
    }

    host.process_event(
        PipelineEvent(PipelineEventType.TTS_END, {"tts_output": tts_output})
    )
