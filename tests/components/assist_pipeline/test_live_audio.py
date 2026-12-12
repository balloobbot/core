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
    """Test that the stream is WAV in the format of the audio."""
    stream = assist_pipeline.LiveAudioStream(hass)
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
async def test_stream_without_audio(hass: HomeAssistant) -> None:
    """Test that a deleted stream ends for the consumer that waits."""
    stream = assist_pipeline.LiveAudioStream(hass)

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
    stream = assist_pipeline.LiveAudioStream(hass)
    stream.async_set_audio_stream(PCM_FORMAT, _async_audio())

    response = await client.get(stream.url)
    assert response.status == HTTPStatus.OK
    assert response.headers["Content-Type"] == "audio/wav"
    assert (await response.read())[44:] == b"\x01\x02" * 4 + b"\x03\x04" * 4

    response = await client.get(stream.url)
    assert response.status == HTTPStatus.NOT_FOUND
