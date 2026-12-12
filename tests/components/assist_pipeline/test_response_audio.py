"""Test the response audio streams of Assist pipelines."""

from collections.abc import AsyncGenerator
from http import HTTPStatus
import io
from pathlib import Path
import tempfile
from unittest.mock import patch
import wave

import pytest
from pytest_homeassistant.typing import ClientSessionGenerator

from homeassistant.components import tts
from homeassistant.components.assist_pipeline.response_audio import AudioStream
from homeassistant.components.tts import TextToSpeechCommonOption
from homeassistant.core import HomeAssistant

from tests.components.tts.common import MockTTSEntity

_PCM_FORMAT = tts.PcmFormat(sample_rate=16000, sample_width=2, channels=1)
_PCM_WAV_OPTIONS = {
    TextToSpeechCommonOption.PREFERRED_FORMAT: "wav",
    TextToSpeechCommonOption.PREFERRED_SAMPLE_RATE: 16000,
    TextToSpeechCommonOption.PREFERRED_SAMPLE_CHANNELS: 1,
    TextToSpeechCommonOption.PREFERRED_SAMPLE_BYTES: 2,
}


async def _async_chunks(*chunks: bytes) -> AsyncGenerator[bytes]:
    """Yield audio chunks."""
    for chunk in chunks:
        yield chunk


def _read_frames(data: bytes) -> bytes:
    """Return the frames of WAV data."""
    with io.BytesIO(data) as wav_io, wave.open(wav_io, "rb") as wav_reader:
        return wav_reader.readframes(wav_reader.getnframes())


@pytest.mark.usefixtures("init_components")
async def test_audio_stream(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """Test the stream serves raw PCM audio in the preferred format."""
    stream = AudioStream(hass, _PCM_WAV_OPTIONS)
    assert stream.extension == "wav"
    assert tts.async_get_stream(hass, stream.token) is stream

    with patch("asyncio.create_subprocess_exec") as mock_create_subprocess_exec:
        stream.async_set_audio_stream(
            _PCM_FORMAT, _async_chunks(b"\x01\x02", b"\x03\x04")
        )

        client = await hass_client()
        response = await client.get(stream.url)
        assert response.status == HTTPStatus.OK
        assert response.content_type == stream.content_type
        result_data = await response.read()

    mock_create_subprocess_exec.assert_not_called()
    assert _read_frames(result_data) == b"\x01\x02\x03\x04"

    # The audio can be streamed again
    result_data = b"".join([chunk async for chunk in stream.async_stream_result()])
    assert _read_frames(result_data) == b"\x01\x02\x03\x04"

    # Audio of a conversation entity is never on disk
    assert stream.async_get_media_path() is None


@pytest.mark.usefixtures("init_components")
async def test_audio_stream_error(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Test an error in the audio is raised to the consumers of the stream."""

    async def failing_audio_stream() -> AsyncGenerator[bytes]:
        yield b"\x01\x02"
        raise ValueError("Boom!")

    stream = AudioStream(hass, _PCM_WAV_OPTIONS)
    stream.async_set_audio_stream(_PCM_FORMAT, failing_audio_stream())

    with pytest.raises(ValueError, match="Boom!"):
        async for _chunk in stream.async_stream_result():
            pass

    await hass.async_block_till_done()
    assert "Error getting audio from stream: Boom!" in caplog.text


@pytest.mark.usefixtures("init_components")
async def test_audio_stream_first_source_is_used(
    hass: HomeAssistant, mock_tts_entity: MockTTSEntity
) -> None:
    """Test the stream uses whatever sets its audio first."""
    stream = AudioStream(hass, _PCM_WAV_OPTIONS)
    stream.async_set_audio_stream(_PCM_FORMAT, _async_chunks(b"\x01\x02"))

    result_stream = tts.async_create_stream(
        hass, mock_tts_entity.entity_id, language="en_US", options=_PCM_WAV_OPTIONS
    )
    stream.async_set_result_stream(result_stream)
    stream.async_set_audio_stream(_PCM_FORMAT, _async_chunks(b"\x03\x04"))

    result_data = b"".join([chunk async for chunk in stream.async_stream_result()])
    assert _read_frames(result_data) == b"\x01\x02"


@pytest.mark.usefixtures("init_components")
async def test_audio_stream_result_stream(
    hass: HomeAssistant, mock_tts_entity: MockTTSEntity
) -> None:
    """Test the stream can serve the speech of a text-to-speech engine."""
    stream = AudioStream(hass)
    result_stream = tts.async_create_stream(
        hass, mock_tts_entity.entity_id, language="en_US"
    )
    result_stream.async_set_message("beer")
    stream.async_set_result_stream(result_stream)

    assert b"".join([chunk async for chunk in stream.async_stream_result()]) == (
        b"".join([chunk async for chunk in result_stream.async_stream_result()])
    )


@pytest.mark.usefixtures("init_components")
async def test_audio_stream_media_path(
    hass: HomeAssistant, mock_tts_entity: MockTTSEntity
) -> None:
    """Test the stream has the media path of its text-to-speech result."""
    stream = AudioStream(hass)
    assert stream.async_get_media_path() is None

    result_stream = tts.async_create_stream(
        hass, mock_tts_entity.entity_id, language="en_US"
    )
    with tempfile.NamedTemporaryFile(suffix=".mp3") as media_file:
        result_stream.async_override_result(media_file.name)
        stream.async_set_result_stream(result_stream)

        assert stream.async_get_media_path() == Path(media_file.name)
