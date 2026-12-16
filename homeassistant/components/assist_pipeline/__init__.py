"""The Assist pipeline integration."""

from collections.abc import AsyncIterable
from typing import Any

import probatio

from homeassistant.components import stt
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_DEBUG_RECORDING_DIR,
    DATA_CONFIG,
    DATA_LAST_WAKE_UP,
    DOMAIN,
    EVENT_RECORDING,
    OPTION_PREFERRED,
    SAMPLE_CHANNELS,
    SAMPLE_RATE,
    SAMPLE_WIDTH,
    SAMPLES_PER_CHUNK,
    SATELLITE_ABORT,
)
from .error import PipelineNotFound
from .live_audio import LiveAudioStream, LiveAudioView, async_get_live_audio_stream
from .live_session import LiveRun, async_is_live_conversation_entity
from .models import (
    AudioSettings,
    Pipeline,
    PipelineEvent,
    PipelineEventCallback,
    PipelineEventType,
    PipelineStage,
    WakeWordSettings,
)
from .pipeline import (
    async_create_default_pipeline,
    async_get_pipeline,
    async_get_pipelines,
    async_setup_pipeline_store,
    async_update_pipeline,
)
from .run import PipelineInput, PipelineRun
from .select import (
    AssistPipelineSelect,
    VadSensitivitySelect,
    async_get_selected_pipeline_id,
    indexed_select_key,
)
from .vad import VadSensitivity
from .websocket_api import async_register_websocket_api

__all__ = (
    "DOMAIN",
    "EVENT_RECORDING",
    "OPTION_PREFERRED",
    "SAMPLES_PER_CHUNK",
    "SAMPLE_CHANNELS",
    "SAMPLE_RATE",
    "SAMPLE_WIDTH",
    "SATELLITE_ABORT",
    "AssistPipelineSelect",
    "AudioSettings",
    "LiveAudioStream",
    "Pipeline",
    "PipelineEvent",
    "PipelineEventType",
    "PipelineNotFound",
    "PipelineStage",
    "VadSensitivity",
    "VadSensitivitySelect",
    "WakeWordSettings",
    "async_create_default_pipeline",
    "async_get_live_audio_stream",
    "async_get_pipeline",
    "async_get_pipelines",
    "async_get_selected_pipeline_id",
    "async_is_live_conversation_entity",
    "async_live_session_from_audio_stream",
    "async_pipeline_from_audio_stream",
    "async_setup_pipeline_store",
    "async_update_pipeline",
    "indexed_select_key",
)

CONFIG_SCHEMA = probatio.Schema(
    {
        DOMAIN: probatio.Schema(
            {
                probatio.Optional(CONF_DEBUG_RECORDING_DIR): str,
            },
        )
    },
    extra=probatio.ALLOW_EXTRA,
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Assist pipeline integration."""
    hass.data[DATA_CONFIG] = config.get(DOMAIN, {})

    # wake_word_id -> timestamp of last detection (monotonic_ns)
    hass.data[DATA_LAST_WAKE_UP] = {}

    await async_setup_pipeline_store(hass)
    async_register_websocket_api(hass)
    hass.http.register_view(LiveAudioView)

    return True


async def async_pipeline_from_audio_stream(
    hass: HomeAssistant,
    *,
    context: Context,
    event_callback: PipelineEventCallback,
    stt_metadata: stt.SpeechMetadata,
    stt_stream: AsyncIterable[bytes],
    wake_word_phrase: str | None = None,
    wake_word_audio_ms: int | None = None,
    pipeline_id: str | None = None,
    conversation_id: str | None = None,
    tts_audio_output: str | dict[str, Any] | None = None,
    wake_word_settings: WakeWordSettings | None = None,
    audio_settings: AudioSettings | None = None,
    device_id: str | None = None,
    satellite_id: str | None = None,
    start_stage: PipelineStage = PipelineStage.STT,
    end_stage: PipelineStage = PipelineStage.TTS,
    conversation_extra_system_prompt: str | None = None,
) -> None:
    """Create an audio pipeline from an audio stream.

    Raises PipelineNotFound if no pipeline is found.
    """
    # The intent stage checks the owner with the input of the user.
    with chat_session.async_get_chat_session(
        hass, conversation_id, context=None
    ) as session:
        pipeline_input = PipelineInput(
            session=session,
            device_id=device_id,
            satellite_id=satellite_id,
            stt_metadata=stt_metadata,
            stt_stream=stt_stream,
            wake_word_phrase=wake_word_phrase,
            wake_word_audio_ms=wake_word_audio_ms,
            conversation_extra_system_prompt=conversation_extra_system_prompt,
            run=PipelineRun(
                hass,
                context=context,
                pipeline=async_get_pipeline(hass, pipeline_id=pipeline_id),
                start_stage=start_stage,
                end_stage=end_stage,
                event_callback=event_callback,
                tts_audio_output=tts_audio_output,
                wake_word_settings=wake_word_settings,
                audio_settings=audio_settings or AudioSettings(),
            ),
        )
        await pipeline_input.execute(validate=True)


async def async_live_session_from_audio_stream(
    hass: HomeAssistant,
    *,
    context: Context,
    event_callback: PipelineEventCallback,
    audio_stream: AsyncIterable[bytes],
    entity_id: str,
    wake_word_phrase: str | None = None,
    wake_word_audio_ms: int | None = None,
    conversation_id: str | None = None,
    start_message: str | None = None,
    single_command: bool = False,
    extra_system_prompt: str | None = None,
    audio_output_options: dict[str, Any] | None = None,
    audio_settings: AudioSettings | None = None,
    device_id: str | None = None,
    satellite_id: str | None = None,
) -> None:
    """Hold a live session of a live conversation entity with an audio stream.

    The live conversation entity says start_message first. With
    single_command, the session is for one command of the user.
    """
    await LiveRun(
        hass,
        context=context,
        entity_id=entity_id,
        event_callback=event_callback,
        start_message=start_message,
        single_command=single_command,
        extra_system_prompt=extra_system_prompt,
        audio_output_options=audio_output_options,
        audio_settings=audio_settings,
        device_id=device_id,
        satellite_id=satellite_id,
    ).async_run(
        audio_stream,
        conversation_id=conversation_id,
        wake_word_phrase=wake_word_phrase,
        wake_word_audio_ms=wake_word_audio_ms,
    )
