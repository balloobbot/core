"""Test the audio stream of live sessions."""

import asyncio
from collections.abc import AsyncGenerator
from http import HTTPStatus
import io
import wave

import pytest
from pytest_homeassistant.typing import ClientSessionGenerator

from homeassistant.components import assist_pipeline, tts
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

PCM_FORMAT = tts.PcmFormat(sample_rate=24000, sample_width=2, channels=1)


async def _async_audio() -> AsyncGenerator[bytes]:
    yield b"\x01\x02" * 4
    yield b"\x03\x04" * 4


@pytest.mark.usefixtures("init_components")
async def test_stream_result(hass: HomeAssistant) -> None:
    """Test that the stream is WAV in the format of the audio without options."""
    stream = assist_pipeline.LiveAudioStream(hass, {})
    assert assist_pipeline.async_get_live_audio_stream(hass, stream.token) is stream

    stream.async_set_audio_stream(PCM_FORMAT, _async_audio())
    chunks = [chunk async for chunk in stream.async_stream_result()]

    with wave.open(io.BytesIO(chunks[0]), "rb") as wav_file:
        assert wav_file.getframerate() == 24000
        assert wav_file.getsampwidth() == 2
        assert wav_file.getnchannels() == 1
    assert chunks[1:] == [b"\x01\x02" * 4, b"\x03\x04" * 4]

    # The stream has one consumer
    assert assist_pipeline.async_get_live_audio_stream(hass, stream.token) is None
    with pytest.raises(HomeAssistantError):
        await anext(stream.async_stream_result())


@pytest.mark.usefixtures("init_components")
async def test_stream_result_preferred_format(hass: HomeAssistant) -> None:
    """Test that the stream has the preferred format of the options."""

    async def audio() -> AsyncGenerator[bytes]:
        # 100 ms
        yield b"\x01\x02" * 2400

    stream = assist_pipeline.LiveAudioStream(
        hass,
        {
            tts.ATTR_PREFERRED_FORMAT: "wav",
            tts.ATTR_PREFERRED_SAMPLE_RATE: 16000,
            tts.ATTR_PREFERRED_SAMPLE_CHANNELS: 1,
            tts.ATTR_PREFERRED_SAMPLE_BYTES: 2,
        },
    )
    assert stream.token.endswith(".wav")
    assert stream.content_type in ("audio/wav", "audio/x-wav")
    stream.async_set_audio_stream(PCM_FORMAT, audio())

    data = b"".join([chunk async for chunk in stream.async_stream_result()])

    with wave.open(io.BytesIO(data), "rb") as wav_file:
        assert wav_file.getframerate() == 16000
        assert wav_file.getsampwidth() == 2
        assert wav_file.getnchannels() == 1
    # 100 ms of samples after the header
    assert len(data) - data.index(b"data") - 8 == pytest.approx(3200, abs=64)


@pytest.mark.usefixtures("init_components")
async def test_stream_without_audio(hass: HomeAssistant) -> None:
    """Test that a deleted stream ends for the consumer that waits."""
    stream = assist_pipeline.LiveAudioStream(hass, {})

    async def consume() -> list[bytes]:
        return [chunk async for chunk in stream.async_stream_result()]

    consumer = hass.async_create_background_task(consume(), "consume")
    await asyncio.sleep(0)
    assert not consumer.done()

    stream.delete()

    assert await consumer == []
    assert assist_pipeline.async_get_live_audio_stream(hass, stream.token) is None


@pytest.mark.usefixtures("init_components")
async def test_view(hass: HomeAssistant, hass_client: ClientSessionGenerator) -> None:
    """Test that the URL of the stream serves the audio once."""
    client = await hass_client()
    stream = assist_pipeline.LiveAudioStream(hass, {})
    stream.async_set_audio_stream(PCM_FORMAT, _async_audio())

    response = await client.get(stream.url)
    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == stream.content_type
    assert (await response.read())[44:] == b"\x01\x02" * 4 + b"\x03\x04" * 4

    response = await client.get(stream.url)
    assert response.status == HTTPStatus.NOT_FOUND
