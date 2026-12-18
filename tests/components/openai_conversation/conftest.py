"""Tests helpers."""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from openai.types import ResponseFormatText
from openai.types.audio import Transcription
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseError,
    ResponseErrorEvent,
    ResponseFailedEvent,
    ResponseIncompleteEvent,
    ResponseInProgressEvent,
    ResponseOutputItemDoneEvent,
    ResponseTextConfig,
)
from openai.types.responses.response import IncompleteDetails
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components import conversation
from homeassistant.components.openai_conversation.const import (
    CONF_BACKEND_MODEL,
    CONF_CHAT_MODEL,
    CONF_VOICE,
    DEFAULT_AI_TASK_NAME,
    DEFAULT_CONVERSATION_NAME,
    DEFAULT_EVALUATION_NAME,
    DEFAULT_LIVE_NAME,
    DEFAULT_STT_NAME,
    DEFAULT_TTS_NAME,
    DOMAIN,
    RECOMMENDED_AI_TASK_OPTIONS,
    RECOMMENDED_EVALUATION_OPTIONS,
    RECOMMENDED_STT_OPTIONS,
    RECOMMENDED_TTS_OPTIONS,
)
from homeassistant.components.tts import PcmFormat
from homeassistant.config_entries import ConfigSubentry, ConfigSubentryData
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session, llm
from homeassistant.setup import async_setup_component

AGENT_ID = "conversation.openai_live"
CONVERSATION_ID = "mock-conversation-id"
LIVE_MODEL = "gpt-live-1.2"
INPUT_FORMAT = PcmFormat(sample_rate=16000, sample_width=2, channels=1)
OUTPUT_FORMAT = PcmFormat(sample_rate=24000, sample_width=2, channels=1)


class MockAudioInput:
    """Audio of the user, which the test sends and ends."""

    def __init__(self) -> None:
        """Initialize the audio input."""
        self._chunks: asyncio.Queue[bytes | None] = asyncio.Queue()

    def send(self, chunk: bytes) -> None:
        """Send audio of the user."""
        self._chunks.put_nowait(chunk)

    def end(self) -> None:
        """End the audio of the user."""
        self._chunks.put_nowait(None)

    async def __aiter__(self) -> AsyncGenerator[bytes]:
        """Yield the audio until it ends."""
        while (chunk := await self._chunks.get()) is not None:
            yield chunk


class WeatherTool(llm.Tool):
    """Tool of the caller of a live session."""

    name = "get_weather"
    description = "Get the weather"
    parameters = probatio.Schema({probatio.Required("location"): str})
    integration = "test"

    def __init__(self) -> None:
        """Initialize the tool."""
        self.release = asyncio.Event()
        self.release.set()
        self.called = asyncio.Event()

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Return the weather."""
        self.called.set()
        await self.release.wait()
        return llm.ToolResult(data={"weather": "sunny"})


@pytest.fixture
def mock_conversation_subentry_data() -> dict[str, Any]:
    """Mock subentry data."""
    return {}


@pytest.fixture
def mock_stt_subentry_data(request: pytest.FixtureRequest) -> dict[str, Any]:
    """Mock speech-to-text subentry data."""
    return getattr(request, "param", RECOMMENDED_STT_OPTIONS)


@pytest.fixture
def mock_config_entry(
    hass: HomeAssistant,
    mock_conversation_subentry_data: dict[str, Any],
    mock_stt_subentry_data: dict[str, Any],
) -> MockConfigEntry:
    """Mock a config entry."""
    entry = MockConfigEntry(
        title="OpenAI",
        domain=DOMAIN,
        data={
            "api_key": "bla",
        },
        version=2,
        minor_version=8,
        subentries_data=[
            ConfigSubentryData(
                data=mock_conversation_subentry_data,
                subentry_type="conversation",
                title=DEFAULT_CONVERSATION_NAME,
                unique_id=None,
            ),
            ConfigSubentryData(
                data=RECOMMENDED_AI_TASK_OPTIONS,
                subentry_type="ai_task_data",
                title=DEFAULT_AI_TASK_NAME,
                unique_id=None,
            ),
            ConfigSubentryData(
                data=RECOMMENDED_EVALUATION_OPTIONS,
                subentry_type="ai_task_evaluate",
                title=DEFAULT_EVALUATION_NAME,
                unique_id=None,
            ),
            ConfigSubentryData(
                data=mock_stt_subentry_data,
                subentry_type="stt",
                title=DEFAULT_STT_NAME,
                unique_id=None,
            ),
            ConfigSubentryData(
                data=RECOMMENDED_TTS_OPTIONS,
                subentry_type="tts",
                title=DEFAULT_TTS_NAME,
                unique_id=None,
            ),
        ],
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def mock_config_entry_with_assist(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Mock a config entry with assist."""
    hass.config_entries.async_update_subentry(
        mock_config_entry,
        next(iter(mock_config_entry.subentries.values())),
        data={CONF_LLM_HASS_API: llm.LLM_API_ASSIST},
    )
    await hass.async_block_till_done()
    return mock_config_entry


@pytest.fixture
async def mock_config_entry_with_reasoning_model(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Mock a config entry with assist."""
    hass.config_entries.async_update_subentry(
        mock_config_entry,
        next(iter(mock_config_entry.subentries.values())),
        data={CONF_LLM_HASS_API: llm.LLM_API_ASSIST, CONF_CHAT_MODEL: "gpt-5-mini"},
    )
    await hass.async_block_till_done()
    return mock_config_entry


@pytest.fixture
async def mock_init_component(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry
) -> AsyncGenerator[None]:
    """Initialize integration."""
    with patch(
        "openai.resources.models.AsyncModels.list",
        new_callable=AsyncMock,
    ):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
        yield
        # A subentry flow reloads the entry in the background; let the reload
        # finish while the model list is still mocked.
        await hass.async_block_till_done()


@pytest.fixture(autouse=True)
async def setup_ha(hass: HomeAssistant) -> None:
    """Set up Home Assistant."""
    assert await async_setup_component(hass, "homeassistant", {})


@pytest.fixture
def mock_create_stream() -> Generator[AsyncMock]:
    """Mock stream response."""

    async def mock_generator(events, **kwargs):
        if isinstance(events, Exception):
            raise events
        response = Response(
            id="resp_A",
            created_at=1700000000,
            error=None,
            incomplete_details=None,
            instructions=kwargs.get("instructions"),
            metadata=kwargs.get("metadata", {}),
            model=kwargs.get("model", "gpt-4o-mini"),
            object="response",
            output=[],
            parallel_tool_calls=kwargs.get("parallel_tool_calls", True),
            temperature=kwargs.get("temperature", 1.0),
            tool_choice=kwargs.get("tool_choice", "auto"),
            tools=kwargs.get("tools", []),
            top_p=kwargs.get("top_p", 1.0),
            max_output_tokens=kwargs.get("max_output_tokens", 100000),
            previous_response_id=kwargs.get("previous_response_id"),
            reasoning=kwargs.get("reasoning"),
            status="in_progress",
            text=kwargs.get(
                "text", ResponseTextConfig(format=ResponseFormatText(type="text"))
            ),
            truncation=kwargs.get("truncation", "disabled"),
            usage=None,
            safety_identifier=kwargs.get("safety_identifier"),
            store=kwargs.get("store", True),
        )
        yield ResponseCreatedEvent(
            response=response,
            sequence_number=0,
            type="response.created",
        )
        yield ResponseInProgressEvent(
            response=response,
            sequence_number=1,
            type="response.in_progress",
        )
        sequence_number = 2
        response.status = "completed"

        for value in events:
            if isinstance(value, ResponseOutputItemDoneEvent):
                response.output.append(value.item)
            elif isinstance(value, IncompleteDetails):
                response.status = "incomplete"
                response.incomplete_details = value
                break
            if isinstance(value, ResponseError):
                response.status = "failed"
                response.error = value
                break

            value.sequence_number = sequence_number
            sequence_number += 1
            yield value

            if isinstance(value, ResponseErrorEvent):
                return

        if response.status == "incomplete":
            yield ResponseIncompleteEvent(
                response=response,
                sequence_number=sequence_number,
                type="response.incomplete",
            )
        elif response.status == "failed":
            yield ResponseFailedEvent(
                response=response,
                sequence_number=sequence_number,
                type="response.failed",
            )
        else:
            yield ResponseCompletedEvent(
                response=response,
                sequence_number=sequence_number,
                type="response.completed",
            )

    with patch(
        "openai.resources.responses.AsyncResponses.create",
        AsyncMock(),
    ) as mock_create:
        mock_create.side_effect = lambda **kwargs: mock_generator(
            mock_create.return_value.pop(0), **kwargs
        )

        yield mock_create


@pytest.fixture
def mock_create_transcription() -> Generator[AsyncMock]:
    """Mock transcription response."""

    with patch(
        "openai.resources.audio.transcriptions.AsyncTranscriptions.create",
        AsyncMock(return_value=""),
    ) as mock_create:
        mock_create.side_effect = lambda *args, **kwargs: (
            Transcription(text=mock_create.return_value)
            if isinstance(mock_create.return_value, str)
            else mock_create.return_value
        )
        yield mock_create


@pytest.fixture
def mock_create_speech() -> Generator[MagicMock]:
    """Mock stream response."""

    class AsyncIterBytesHelper:
        def __init__(self, chunks) -> None:
            self.chunks = chunks
            self.index = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.index >= len(self.chunks):
                raise StopAsyncIteration
            chunk = self.chunks[self.index]
            self.index += 1
            return chunk

    mock_response = MagicMock()
    mock_cm = AsyncMock()
    mock_cm.__aenter__.return_value = mock_response
    mock_create = MagicMock(side_effect=lambda **kwargs: mock_cm)
    with patch(
        "openai.resources.audio.speech.async_to_custom_streamed_response_wrapper",
        return_value=mock_create,
    ):
        mock_response.iter_bytes.side_effect = lambda **kwargs: AsyncIterBytesHelper(
            mock_create.return_value
        )
        yield mock_create


@pytest.fixture
def live_subentry_data() -> dict[str, Any]:
    """Return the options of the live conversation entity."""
    return {
        CONF_CHAT_MODEL: LIVE_MODEL,
        CONF_BACKEND_MODEL: "gpt-4.1",
        CONF_VOICE: "cedar",
    }


@pytest.fixture
async def mock_init_live_component(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    live_subentry_data: dict[str, Any],
) -> None:
    """Set up the integration with a live conversation entity."""
    hass.config_entries.async_add_subentry(
        mock_config_entry,
        ConfigSubentry(
            data=MappingProxyType(live_subentry_data),
            subentry_type="live",
            title=DEFAULT_LIVE_NAME,
            subentry_id="ulid-live",
            unique_id=None,
        ),
    )
    with patch("openai.resources.models.AsyncModels.list", new_callable=AsyncMock):
        assert await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()


@pytest.fixture
async def chat_log(hass: HomeAssistant) -> AsyncGenerator[conversation.ChatLog]:
    """Return the chat log of the live session."""
    with (
        chat_session.async_get_chat_session(
            hass, CONVERSATION_ID, context=None
        ) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
    ):
        yield chat_log


@pytest.fixture
def audio_input() -> MockAudioInput:
    """Return the audio of the user."""
    return MockAudioInput()


@pytest.fixture
def audio_output(audio_input: MockAudioInput) -> Mock:
    """Return the audio output of the caller. A hang-up ends the audio of the user."""
    output = Mock(
        spec=["hung_up", "async_start", "async_write", "async_clear", "async_hang_up"]
    )
    output.hung_up = False

    def hang_up() -> None:
        output.hung_up = True
        audio_input.end()

    output.async_hang_up.side_effect = hang_up
    return output


@pytest.fixture
def live_session(
    audio_input: MockAudioInput, audio_output: Mock
) -> conversation.LiveSession:
    """Return a live session."""
    return conversation.LiveSession(
        context=Context(),
        conversation_id=CONVERSATION_ID,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio_input,
        audio_output=audio_output,
    )


async def _async_wait_for(condition: Callable[[], bool]) -> None:
    """Wait until the session reaches a state."""
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0)


def _chat_log_content(chat_log: conversation.ChatLog) -> list[tuple[Any, ...]]:
    """Return the content of the chat log after the prompt."""
    content: list[tuple[Any, ...]] = []
    for item in chat_log.content[1:]:
        if isinstance(item, conversation.UserContent):
            content.append(("user", item.content))
        elif isinstance(item, conversation.ToolResultContent):
            content.append(("tool_result", item.tool_name, item.result.data))
        elif item.tool_calls:
            content.append(
                (
                    "tool_calls",
                    [(tool.tool_name, tool.tool_args) for tool in item.tool_calls],
                )
            )
        else:
            content.append(("assistant", item.content))
    return content
