"""Audio of the conversation entity in a live session."""

import asyncio
from collections.abc import AsyncGenerator
from http import HTTPStatus
import secrets
import struct

from aiohttp import web

from homeassistant.components.http import KEY_HASS, HomeAssistantView
from homeassistant.components.tts import PcmFormat
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

DATA_LIVE_AUDIO_STREAMS: HassKey[dict[str, LiveAudioStream]] = HassKey(
    f"{DOMAIN}.live_audio_streams"
)


class LiveAudioStream:
    """Audio of the conversation entity in a live session.

    A satellite uses it like a text-to-speech result stream: by token, URL and
    async_stream_result. The audio is WAV in the format of the conversation
    entity. It is not stored, and it has one consumer.
    """

    content_type = "audio/wav"

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the stream and serve it."""
        self.hass = hass
        self.token = secrets.token_urlsafe(16)
        self.url = f"/api/assist_pipeline/live_audio/{self.token}"
        self._source: asyncio.Future[tuple[PcmFormat, AsyncGenerator[bytes]] | None] = (
            hass.loop.create_future()
        )
        self._consumed = False
        hass.data.setdefault(DATA_LIVE_AUDIO_STREAMS, {})[self.token] = self

    @callback
    def async_set_audio_stream(
        self, pcm_format: PcmFormat, audio_stream: AsyncGenerator[bytes]
    ) -> None:
        """Set the raw PCM audio. Each chunk must hold whole samples."""
        if not self._source.done():
            self._source.set_result((pcm_format, audio_stream))

    async def async_stream_result(self) -> AsyncGenerator[bytes]:
        """Get the audio as it arrives.

        The first chunk is the WAV header. Each later chunk holds whole samples.
        """
        if self._consumed:
            raise HomeAssistantError("A live audio stream has one consumer")
        self._consumed = True
        self.hass.data[DATA_LIVE_AUDIO_STREAMS].pop(self.token, None)

        if (source := await self._source) is None:
            return
        pcm_format, audio_stream = source
        yield _wav_header(pcm_format)
        try:
            async for chunk in audio_stream:
                yield chunk
        finally:
            await audio_stream.aclose()

    @callback
    def delete(self) -> None:
        """Stop serving the stream.

        A stream without audio ends for the consumer that waits for it.
        """
        self.hass.data[DATA_LIVE_AUDIO_STREAMS].pop(self.token, None)
        if not self._source.done():
            self._source.set_result(None)


@callback
def async_get_live_audio_stream(
    hass: HomeAssistant, token: str
) -> LiveAudioStream | None:
    """Return the live audio stream of a token, until it has a consumer."""
    return hass.data.get(DATA_LIVE_AUDIO_STREAMS, {}).get(token)


def _wav_header(pcm_format: PcmFormat) -> bytes:
    """Return the header of a WAV stream that has no known length."""
    bytes_per_frame = pcm_format.sample_width * pcm_format.channels
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        0xFFFFFFFF,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        pcm_format.channels,
        pcm_format.sample_rate,
        pcm_format.sample_rate * bytes_per_frame,
        bytes_per_frame,
        pcm_format.sample_width * 8,
        b"data",
        0xFFFFFFFF,
    )


class LiveAudioView(HomeAssistantView):
    """Serve the audio of live sessions."""

    requires_auth = False
    url = "/api/assist_pipeline/live_audio/{token}"
    name = "api:assist_pipeline:live_audio"

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        """Stream the audio of a live session."""
        stream = async_get_live_audio_stream(request.app[KEY_HASS], token)
        if stream is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)

        response = web.StreamResponse(headers={"Content-Type": stream.content_type})
        await response.prepare(request)
        async for chunk in stream.async_stream_result():
            await response.write(chunk)
        return response
