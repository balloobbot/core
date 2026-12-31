"""Tests for the live conversation entity of OpenRouter."""

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import audioop  # pylint: disable=deprecated-module
import httpx
from openai import APIConnectionError
from openai._models import construct_type_unchecked
from openai.types.realtime import RealtimeServerEvent
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry
from websockets.exceptions import ConnectionClosedError

from homeassistant.components import conversation
from homeassistant.components.open_router.const import (
    CONF_VOICE,
    RECOMMENDED_LIVE_OPTIONS,
)
from homeassistant.components.open_router.live_session import (
    LIVE_START_MESSAGE_PROMPT,
    LIVE_SYSTEM_MESSAGE_PROMPT,
)
from homeassistant.components.tts import PcmFormat
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import ATTR_SUPPORTED_FEATURES, CONF_LLM_HASS_API, CONF_MODEL
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import chat_session, entity_registry as er, llm

from . import setup_integration

AGENT_ID = "conversation.openrouter_live"
# A model that transcribes the audio of the user
MODEL = "x-ai/grok-voice"
CONVERSATION_ID = "mock-conversation-id"
INPUT_FORMAT = PcmFormat(sample_rate=16000, sample_width=2, channels=1)
OUTPUT_FORMAT = PcmFormat(sample_rate=24000, sample_width=2, channels=1)
LIVE_SESSION = "homeassistant.components.open_router.live_session"


class MockRealtimeConnection:
    """Connection to the realtime API that gives the events of a test."""

    def __init__(self) -> None:
        """Initialize the connection."""
        self._events: asyncio.Queue[dict[str, Any] | Exception | None] = asyncio.Queue()
        self.connect_error: Exception | None = None
        self.closed = False
        self.session = Mock(update=AsyncMock())
        self.input_audio_buffer = Mock(append=AsyncMock())
        self.conversation = Mock(item=Mock(create=AsyncMock(), truncate=AsyncMock()))
        self.response = Mock(create=AsyncMock())

    async def close(self) -> None:
        """Close the connection from the side of the entity."""
        self.closed = True

    def receive(self, *events: dict[str, Any] | Exception) -> None:
        """Give events of the API to the session. An exception breaks the connection."""
        for event in events:
            self._events.put_nowait(event)

    def disconnect(self) -> None:
        """Close the connection from the side of the API."""
        self._events.put_nowait(None)

    async def async_wait_received(self) -> None:
        """Wait until the session handled the events."""
        await self._events.join()

    async def __aiter__(self) -> AsyncIterator[RealtimeServerEvent]:
        """Yield the events until the connection closes."""
        while (event := await self._events.get()) is not None:
            if isinstance(event, Exception):
                raise event
            yield construct_type_unchecked(value=event, type_=RealtimeServerEvent)
            self._events.task_done()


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

    name = "test__get_weather"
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
def live_subentry_data() -> dict[str, Any]:
    """Return the options of the live conversation entity."""
    return {CONF_MODEL: MODEL, CONF_VOICE: "cedar"}


@pytest.fixture
async def mock_init_live_component(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_openai_client: AsyncMock,
    live_subentry_data: dict[str, Any],
) -> None:
    """Set up the integration with a live conversation entity."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_add_subentry(
        mock_config_entry,
        ConfigSubentry(
            data=MappingProxyType(live_subentry_data),
            subentry_type="live",
            title="OpenRouter Live",
            subentry_id="ulid-live",
            unique_id=None,
        ),
    )
    await setup_integration(hass, mock_config_entry)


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
def mock_connection() -> MockRealtimeConnection:
    """Return the connection of the live session."""
    return MockRealtimeConnection()


@pytest.fixture
def mock_connect(
    mock_openai_client: AsyncMock, mock_connection: MockRealtimeConnection
) -> MagicMock:
    """Mock connecting to the realtime API."""

    async def enter() -> MockRealtimeConnection:
        if mock_connection.connect_error is not None:
            raise mock_connection.connect_error
        return mock_connection

    def connect(**kwargs: Any) -> Mock:
        return Mock(enter=enter)

    mock_openai_client.realtime.connect = MagicMock(side_effect=connect)
    return mock_openai_client.realtime.connect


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
    output.async_clear.return_value = 0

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


def _speech_started(item_id: str) -> dict[str, Any]:
    """Return the event that the user started to speak."""
    return {
        "type": "input_audio_buffer.speech_started",
        "event_id": "event",
        "audio_start_ms": 0,
        "item_id": item_id,
    }


def _committed(item_id: str) -> dict[str, Any]:
    """Return the event that the user ended a turn."""
    return {
        "type": "input_audio_buffer.committed",
        "event_id": "event",
        "item_id": item_id,
        "previous_item_id": None,
    }


def _user_transcript(item_id: str, transcript: str) -> dict[str, Any]:
    """Return the transcript of a turn of the user."""
    return {
        "type": "conversation.item.input_audio_transcription.completed",
        "event_id": "event",
        "item_id": item_id,
        "content_index": 0,
        "transcript": transcript,
        "usage": {"type": "duration", "seconds": 1},
    }


def _response_created(response_id: str) -> dict[str, Any]:
    """Return the event that the model started a response."""
    return {
        "type": "response.created",
        "event_id": "event",
        "response": {
            "id": response_id,
            "object": "realtime.response",
            "status": "in_progress",
        },
    }


def _audio(response_id: str, item_id: str, audio: bytes) -> dict[str, Any]:
    """Return a piece of the speech of the model."""
    return {
        "type": "response.output_audio.delta",
        "event_id": "event",
        "response_id": response_id,
        "item_id": item_id,
        "output_index": 0,
        "content_index": 0,
        "delta": base64.b64encode(audio).decode(),
    }


def _transcript_delta(response_id: str, item_id: str, delta: str) -> dict[str, Any]:
    """Return a piece of the transcript of the speech of the model."""
    return {
        "type": "response.output_audio_transcript.delta",
        "event_id": "event",
        "response_id": response_id,
        "item_id": item_id,
        "output_index": 0,
        "content_index": 0,
        "delta": delta,
    }


def _transcript_done(response_id: str, item_id: str, transcript: str) -> dict[str, Any]:
    """Return the transcript of the speech of the model."""
    return {
        "type": "response.output_audio_transcript.done",
        "event_id": "event",
        "response_id": response_id,
        "item_id": item_id,
        "output_index": 0,
        "content_index": 0,
        "transcript": transcript,
    }


def _message(item_id: str, transcript: str) -> dict[str, Any]:
    """Return a spoken message in the output of a response."""
    return {
        "id": item_id,
        "type": "message",
        "object": "realtime.item",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_audio", "transcript": transcript}],
    }


def _function_call(
    item_id: str, call_id: str, name: str, arguments: str
) -> dict[str, Any]:
    """Return a tool call in the output of a response."""
    return {
        "id": item_id,
        "type": "function_call",
        "object": "realtime.item",
        "status": "completed",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
    }


def _response_done(
    response_id: str, *output: dict[str, Any], status: str = "completed"
) -> dict[str, Any]:
    """Return the event that the model ended a response."""
    return {
        "type": "response.done",
        "event_id": "event",
        "response": {
            "id": response_id,
            "object": "realtime.response",
            "status": status,
            "output": list(output),
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "input_token_details": {"cached_tokens": 40},
            },
        },
    }


def _error(message: str, event_id: str | None = None) -> dict[str, Any]:
    """Return an error of the API, for the command with the event ID."""
    return {
        "type": "error",
        "event_id": "event",
        "error": {
            "type": "invalid_request_error",
            "message": message,
            "event_id": event_id,
        },
    }


@pytest.mark.usefixtures("mock_init_live_component")
@pytest.mark.parametrize(
    "live_subentry_data", [{**RECOMMENDED_LIVE_OPTIONS, CONF_MODEL: MODEL}]
)
async def test_speech_in_both_directions(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    mock_connect: MagicMock,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user speaks and the model answers with speech."""
    chat_log.async_add_user_content(
        conversation.UserContent(content="What time is it?")
    )
    chat_log.async_add_assistant_content_without_tools(
        conversation.AssistantContent(agent_id=AGENT_ID, content="4:24 PM")
    )
    live_session.extra_system_prompt = "The user is at the front door."
    user_audio = bytes(range(256)) * 25

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    audio_input.send(user_audio[:3200])
    audio_input.send(user_audio[3200:])
    mock_connection.receive(
        _speech_started("user_1"),
        _committed("user_1"),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"audio1"),
        _transcript_delta("resp_1", "item_1", "Why did the chicken"),
        _audio("resp_1", "item_1", b"audio2"),
        _transcript_delta("resp_1", "item_1", " cross the road?"),
        _transcript_done("resp_1", "item_1", "Why did the chicken cross the road?"),
        # The transcript of the user comes from another model, later
        _user_transcript("user_1", "Tell me a joke.\n"),
        _response_done(
            "resp_1", _message("item_1", "Why did the chicken cross the road?")
        ),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 2)
    audio_input.end()
    await task

    mock_connect.assert_called_once_with(model=MODEL)
    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    mock_connection.session.update.assert_awaited_once()
    assert mock_connection.session.update.call_args.kwargs["event_id"] == (
        "session_update"
    )
    config = mock_connection.session.update.call_args.kwargs["session"]
    instructions = config.pop("instructions")
    assert conversation.LIVE_SESSION_PROMPT in instructions
    assert "The user is at the front door." in instructions
    tools = config.pop("tools")
    assert "conversation__hang_up" in [tool["name"] for tool in tools]
    assert len(tools) > 1
    assert config == {
        "type": "realtime",
        "output_modalities": ["audio"],
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": 24000},
                "transcription": {},
                "turn_detection": {
                    "type": "server_vad",
                    "create_response": True,
                    "interrupt_response": True,
                },
            },
            # Without a voice in the options, the model uses its default voice
            "output": {"format": {"type": "audio/pcm", "rate": 24000}},
        },
        "tool_choice": "auto",
    }

    # Earlier content of the conversation is sent as text
    assert mock_connection.conversation.item.create.await_args_list == [
        call(
            item={
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "What time is it?"}],
            }
        ),
        call(
            item={
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "4:24 PM"}],
            }
        ),
    ]

    # The audio of the user is sent at 24 kHz, in chunks of 40 ms
    sent = [
        base64.b64decode(sent_call.kwargs["audio"])
        for sent_call in mock_connection.input_audio_buffer.append.await_args_list
    ]
    assert sent
    assert all(len(chunk) == 1920 for chunk in sent)
    expected = audioop.ratecv(user_audio, 2, 1, 16000, 24000, None)[0]
    assert b"".join(sent) == expected[: len(sent) * 1920]
    assert len(expected) - len(sent) * 1920 < 1920

    audio_output.async_start.assert_called_once_with(OUTPUT_FORMAT)
    assert audio_output.async_write.call_args_list == [call(b"audio1"), call(b"audio2")]
    audio_output.async_clear.assert_not_called()
    mock_connection.conversation.item.truncate.assert_not_called()
    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "What time is it?"),
        ("assistant", "4:24 PM"),
        ("user", "Tell me a joke."),
        ("assistant", "Why did the chicken cross the road?"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_start_message(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the model says the start message before the user speaks."""
    live_session.start_message = "Hello, you are at the front door."

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"hello"),
        _transcript_done("resp_1", "item_1", "Hello, you are at the front door."),
        _response_done(
            "resp_1", _message("item_1", "Hello, you are at the front door.")
        ),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    # The start message is text input: not all models take instructions for
    # one response
    mock_connection.conversation.item.create.assert_awaited_once_with(
        item={
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": LIVE_START_MESSAGE_PROMPT.format(
                        message="Hello, you are at the front door."
                    ),
                }
            ],
        }
    )
    mock_connection.response.create.assert_awaited_once_with()
    # Without selected LLM APIs, the model can still hang up
    config = mock_connection.session.update.call_args.kwargs["session"]
    assert [tool["name"] for tool in config["tools"]] == ["conversation__hang_up"]
    assert config["audio"]["output"]["voice"] == "cedar"
    audio_output.async_write.assert_called_once_with(b"hello")
    assert _chat_log_content(chat_log) == [
        ("assistant", "Hello, you are at the front door.")
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("dropped", "truncate_calls", "heard"),
    [
        pytest.param(
            # 1.25 of the 1.5 seconds: all of the second message, half of the first
            60000,
            [
                call(item_id="item_2", content_index=0, audio_end_ms=0),
                call(item_id="item_1", content_index=0, audio_end_ms=250),
            ],
            [("assistant", "Once upon")],
            id="during_first_message",
        ),
        pytest.param(
            24000,
            [call(item_id="item_2", content_index=0, audio_end_ms=500)],
            [
                ("assistant", "Once upon a time"),
                ("assistant", "there was a dragon."),
            ],
            id="during_second_message",
        ),
        pytest.param(
            0,
            [],
            [
                ("assistant", "Once upon a time"),
                ("assistant", "there was a dragon. It learned to bake."),
            ],
            id="after_speech",
        ),
    ],
)
async def test_interrupt(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
    dropped: int,
    truncate_calls: list[Any],
    heard: list[tuple[str, str]],
) -> None:
    """Test the user talks over a response of the model."""
    audio_output.async_clear.return_value = dropped
    half_second = bytes(24000)
    one_second = bytes(48000)

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Tell me a story."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", half_second),
        _transcript_delta("resp_1", "item_1", "Once upon a time"),
        _audio("resp_1", "item_2", one_second),
        _transcript_delta(
            "resp_1", "item_2", "there was a dragon. It learned to bake."
        ),
        _speech_started("user_2"),
        # The server sent this before it cancelled the response
        _audio("resp_1", "item_2", b"late audio"),
        _transcript_done("resp_1", "item_1", "Once upon a time"),
        _transcript_done("resp_1", "item_2", "there was a dragon. It learned to bake."),
        _audio("resp_1", "item_3", b"late audio"),
        _transcript_done("resp_1", "item_3", "Its bread was black."),
        _response_done(
            "resp_1",
            _message("item_1", "Once upon a time"),
            _message("item_2", "there was a dragon. It learned to bake."),
            _message("item_3", "Its bread was black."),
            status="cancelled",
        ),
        _committed("user_2"),
        _user_transcript("user_2", "Stop."),
        _response_created("resp_2"),
        _audio("resp_2", "item_3", b"okay"),
        _transcript_done("resp_2", "item_3", "Okay."),
        _response_done("resp_2", _message("item_3", "Okay.")),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 3)
    audio_input.end()
    await task

    audio_output.async_clear.assert_called_once_with()
    assert mock_connection.conversation.item.truncate.await_args_list == truncate_calls
    assert audio_output.async_write.call_args_list == [
        call(half_second),
        call(one_second),
        call(b"okay"),
    ]
    # The chat log has the part of the response that the user heard
    assert _chat_log_content(chat_log) == [
        ("user", "Tell me a story."),
        *heard,
        ("user", "Stop."),
        ("assistant", "Okay."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize("live_subentry_data", [{CONF_MODEL: "google/gemini-3.8-live"}])
async def test_interrupt_without_truncate(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user talks over a model that cannot shorten its speech."""
    audio_output.async_clear.return_value = 24000

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _response_created("resp_1"),
        _audio("resp_1", "item_1", bytes(48000)),
        _transcript_delta("resp_1", "item_1", "Once upon a time"),
        _speech_started("user_2"),
        _transcript_done("resp_1", "item_1", "Once upon a time"),
        _response_done(
            "resp_1", _message("item_1", "Once upon a time"), status="cancelled"
        ),
    )
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    audio_output.async_clear.assert_called_once_with()
    mock_connection.conversation.item.truncate.assert_not_called()
    # The chat log has the part of the response that the user heard
    assert _chat_log_content(chat_log) == [("assistant", "Once upon")]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize("live_subentry_data", [RECOMMENDED_LIVE_OPTIONS])
async def test_model_without_user_transcripts(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test a model that does not transcribe the user."""
    # The response must not wait for a transcript of the user
    with patch(f"{LIVE_SESSION}.TRANSCRIPT_TIMEOUT", 60):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _speech_started("user_1"),
            _committed("user_1"),
            _response_created("resp_1"),
            _audio("resp_1", "item_1", b"audio1"),
            _transcript_done("resp_1", "item_1", "Why did the chicken cross the road?"),
            _response_done(
                "resp_1", _message("item_1", "Why did the chicken cross the road?")
            ),
        )
        await _async_wait_for(lambda: len(_chat_log_content(chat_log)) == 1)
        audio_input.end()
        await task

    # The realtime API ends the session when this model gets a transcription
    # setting
    config = mock_connection.session.update.call_args.kwargs["session"]
    assert config["audio"] == {
        "input": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "turn_detection": {
                "type": "server_vad",
                "create_response": True,
                "interrupt_response": True,
            },
        },
        "output": {"format": {"type": "audio/pcm", "rate": 24000}},
    }
    assert _chat_log_content(chat_log) == [
        ("assistant", "Why did the chicken cross the road?")
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_interrupt_after_response(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user talks over a response that waits for the chat log."""
    audio_output.async_clear.return_value = 12000

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Tell me a story."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", bytes(48000)),
        _transcript_done("resp_1", "item_1", "Once upon a time"),
        _response_done("resp_1", _message("item_1", "Once upon a time")),
        _speech_started("user_2"),
        # Nothing is queued when the user speaks again
        _speech_started("user_3"),
    )
    await _async_wait_for(
        lambda: mock_connection.conversation.item.truncate.await_count == 1
    )
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    audio_output.async_clear.assert_called_once_with()
    mock_connection.conversation.item.truncate.assert_awaited_once_with(
        item_id="item_1", content_index=0, audio_end_ms=750
    )
    # The chat log has the part of the response that the user heard
    assert _chat_log_content(chat_log) == [
        ("user", "Tell me a story."),
        ("assistant", "Once upon a"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_interrupt_response_in_chat_log(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user talks over a response that the chat log already has."""
    story = "Once upon a time there was a dragon that learned to bake."
    # The model sent 10 seconds of speech, the user heard 2 seconds
    audio_output.async_clear.return_value = 384000

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Tell me a story."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", bytes(480000)),
        _transcript_done("resp_1", "item_1", story),
        _response_done("resp_1", _message("item_1", story)),
    )
    await _async_wait_for(lambda: len(_chat_log_content(chat_log)) == 2)
    assert _chat_log_content(chat_log)[1] == ("assistant", story)

    mock_connection.receive(
        _speech_started("user_2"),
        _committed("user_2"),
        _user_transcript("user_2", "Stop."),
        _response_created("resp_2"),
        _audio("resp_2", "item_2", b"okay"),
        _transcript_done("resp_2", "item_2", "Okay."),
        _response_done("resp_2", _message("item_2", "Okay.")),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 2)
    audio_input.end()
    await task

    audio_output.async_clear.assert_called_once_with()
    mock_connection.conversation.item.truncate.assert_awaited_once_with(
        item_id="item_1", content_index=0, audio_end_ms=2000
    )
    assert _chat_log_content(chat_log) == [
        ("user", "Tell me a story."),
        ("assistant", "Once upon"),
        ("user", "Stop."),
        ("assistant", "Okay."),
    ]
    assert chat_log.content[2].agent_id == AGENT_ID


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    "live_subentry_data", [{**RECOMMENDED_LIVE_OPTIONS, CONF_MODEL: MODEL}]
)
async def test_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the model calls a tool of the caller and speaks about the result."""
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), WeatherTool()],
    )

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "What is the weather in Paris?"),
        _response_created("resp_1"),
        _response_done(
            "resp_1",
            _function_call(
                "item_1", "call_1", "test__get_weather", '{"location":"Paris"}'
            ),
        ),
    )
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(
        _response_created("resp_2"),
        _audio("resp_2", "item_2", b"sunny"),
        _transcript_done("resp_2", "item_2", "It is sunny in Paris."),
        _response_done("resp_2", _message("item_2", "It is sunny in Paris.")),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    config = mock_connection.session.update.call_args.kwargs["session"]
    tool_names = [tool["name"] for tool in config["tools"]]
    assert "conversation__hang_up" in tool_names
    assert "test__get_weather" in tool_names
    # The tools of the LLM API that the user selected
    assert len(tool_names) > 2
    assert "You answer the door." in config["instructions"]
    mock_connection.conversation.item.create.assert_awaited_once_with(
        item={
            "type": "function_call_output",
            "call_id": "call_1",
            "output": '{"data":{"weather":"sunny"},"error":false}',
        }
    )
    mock_connection.response.create.assert_awaited_once_with()
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("assistant", "It is sunny in Paris."),
    ]
    assert chat_log.content[-1].agent_id == AGENT_ID


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_user_speaks_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the server already responds to the user when a tool returns."""
    tool = WeatherTool()
    tool.release.clear()
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), tool],
    )

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "What is the weather in Paris?"),
        _response_created("resp_1"),
        _response_done(
            "resp_1",
            _function_call(
                "item_1", "call_1", "test__get_weather", '{"location":"Paris"}'
            ),
        ),
    )
    await tool.called.wait()
    mock_connection.receive(_committed("user_2"), _user_transcript("user_2", "Hello?"))
    await mock_connection.async_wait_received()
    tool.release.set()
    await _async_wait_for(
        lambda: mock_connection.conversation.item.create.await_count == 1
    )
    mock_connection.receive(
        _response_created("resp_2"),
        _audio("resp_2", "item_2", b"sunny"),
        _transcript_done("resp_2", "item_2", "It is sunny in Paris."),
        _response_done("resp_2", _message("item_2", "It is sunny in Paris.")),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("user", "Hello?"),
        ("assistant", "It is sunny in Paris."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_system_message(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the model gets a system message of the session and responds to it."""
    messages: asyncio.Queue[str] = asyncio.Queue()

    async def async_system_messages() -> AsyncGenerator[str]:
        while True:
            yield await messages.get()

    live_session.system_messages = async_system_messages()
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    messages.put_nowait("Nobody spoke.")
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"there"),
        _transcript_done("resp_1", "item_1", "Are you still there?"),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    # The model still speaks, so it does not get a second response
    messages.put_nowait("Nobody spoke again.")
    await _async_wait_for(
        lambda: mock_connection.conversation.item.create.await_count == 2
    )
    mock_connection.receive(
        _response_done("resp_1", _message("item_1", "Are you still there?"))
    )
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    assert mock_connection.conversation.item.create.await_args_list == [
        call(
            item={
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": LIVE_SYSTEM_MESSAGE_PROMPT.format(message=message),
                    }
                ],
            }
        )
        for message in ("Nobody spoke.", "Nobody spoke again.")
    ]
    mock_connection.response.create.assert_awaited_once_with()
    # A system message is not something the user said
    assert _chat_log_content(chat_log) == [("assistant", "Are you still there?")]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up_after_goodbye(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the model says goodbye and hangs up in one response."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Bye."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"goodbye"),
        _transcript_done("resp_1", "item_1", "Goodbye!"),
        _response_done(
            "resp_1",
            _message("item_1", "Goodbye!"),
            _function_call("item_2", "call_1", "conversation__hang_up", "{}"),
        ),
    )
    # The hang-up ends the audio of the user, which ends the session
    await task

    audio_output.async_hang_up.assert_called_once_with()
    audio_output.async_write.assert_called_once_with(b"goodbye")
    audio_output.async_clear.assert_not_called()
    mock_connection.conversation.item.create.assert_awaited_once_with(
        item={
            "type": "function_call_output",
            "call_id": "call_1",
            "output": '{"data":{"success":true},"error":false}',
        }
    )
    # The session ended, so the model does not respond to the result
    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "Bye."),
        ("assistant", "Goodbye!"),
        ("tool_calls", [("conversation__hang_up", {})]),
        ("tool_result", "conversation__hang_up", {"success": True}),
    ]


@pytest.mark.parametrize(
    ("output", "responses"),
    [
        # The model said its last words before it hung up
        (
            (
                _message("item_1", "It is 10."),
                _function_call("item_2", "call_1", "conversation__hang_up", "{}"),
            ),
            0,
        ),
        # The model says its last words after the result
        ((_function_call("item_1", "call_1", "conversation__hang_up", "{}"),), 1),
    ],
)
@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up_before_input_ends(
    hass: HomeAssistant,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
    output: tuple[dict[str, Any], ...],
    responses: int,
) -> None:
    """Test a hang-up while the audio still runs.

    The model only responds to the result when it did not speak yet.
    """

    def hang_up() -> None:
        audio_output.hung_up = True

    audio_output.async_hang_up.side_effect = hang_up
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "What is 5 + 5?"),
        _response_created("resp_1"),
        _response_done("resp_1", *output),
    )
    await _async_wait_for(
        lambda: mock_connection.conversation.item.create.await_count == 1
    )
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    assert mock_connection.response.create.await_count == responses

    audio_input.end()
    await task

    assert mock_connection.response.create.await_count == responses


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up_without_speech(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the model hangs up before its last words. The session ends."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Bye."),
        _response_created("resp_1"),
        _response_done(
            "resp_1", _function_call("item_1", "call_1", "conversation__hang_up", "{}")
        ),
    )
    await task

    audio_output.async_hang_up.assert_called_once_with()
    audio_output.async_write.assert_not_called()
    # The entity asks for the last words. The hang-up ended the audio of the
    # user, so nobody hears them.
    mock_connection.response.create.assert_awaited_once_with()
    assert _chat_log_content(chat_log) == [
        ("user", "Bye."),
        ("tool_calls", [("conversation__hang_up", {})]),
        ("tool_result", "conversation__hang_up", {"success": True}),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_without_speech(
    hass: HomeAssistant,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the session ends when the audio of the user ends."""
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    audio_output.async_start.assert_called_once_with(OUTPUT_FORMAT)
    audio_output.async_write.assert_not_called()
    mock_connection.response.create.assert_not_called()
    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_during_response(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the session does not wait for a response that nobody hears."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Tell me a joke."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"audio1"),
        _transcript_delta("resp_1", "item_1", "Why did the"),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    audio_output.async_write.assert_called_once_with(b"audio1")
    # The chat log has what the model said until then
    assert _chat_log_content(chat_log) == [
        ("user", "Tell me a joke."),
        ("assistant", "Why did the"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_before_user_transcript(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the session waits for the transcript of what the user said last."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(_committed("user_1"))
    await mock_connection.async_wait_received()
    audio_input.end()
    mock_connection.receive(
        # The model responds to nobody
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"audio1"),
        _transcript_done("resp_1", "item_1", "Why did the chicken cross the road?"),
        _response_done(
            "resp_1",
            _message("item_1", "Why did the chicken cross the road?"),
            _function_call("item_2", "call_1", "conversation__hang_up", "{}"),
        ),
    )
    await mock_connection.async_wait_received()
    assert not task.done()

    mock_connection.receive(_user_transcript("user_1", "Tell me a joke."))
    await task

    audio_output.async_write.assert_not_called()
    audio_output.async_hang_up.assert_not_called()
    assert _chat_log_content(chat_log) == [("user", "Tell me a joke.")]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the session waits for a tool call, and not for a response to it."""
    tool = WeatherTool()
    tool.release.clear()
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), tool],
    )

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "What is the weather in Paris?"),
        _response_created("resp_1"),
        _response_done(
            "resp_1",
            _function_call(
                "item_1", "call_1", "test__get_weather", '{"location":"Paris"}'
            ),
        ),
    )
    await tool.called.wait()
    audio_input.end()
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()

    tool.release.set()
    await task

    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_late_user_transcript(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the response does not wait forever for the transcript of the user."""
    with patch(f"{LIVE_SESSION}.TRANSCRIPT_TIMEOUT", 0):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _committed("user_1"),
            _response_created("resp_1"),
            _audio("resp_1", "item_1", b"audio1"),
            _transcript_done("resp_1", "item_1", "Why did the chicken cross the road?"),
            _response_done(
                "resp_1", _message("item_1", "Why did the chicken cross the road?")
            ),
            # A turn without a transcript
            _committed("user_2"),
            {
                "type": "conversation.item.input_audio_transcription.failed",
                "event_id": "event",
                "item_id": "user_2",
                "content_index": 0,
                "error": {"message": "No speech"},
            },
            _response_created("resp_2"),
            _response_done("resp_2"),
        )
        await _async_wait_for(lambda: len(_chat_log_content(chat_log)) == 1)
        mock_connection.receive(_user_transcript("user_1", "Tell me a joke."))
        await _async_wait_for(lambda: len(_chat_log_content(chat_log)) == 2)
        audio_input.end()
        await task

    assert _chat_log_content(chat_log) == [
        ("assistant", "Why did the chicken cross the road?"),
        ("user", "Tell me a joke."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_connect_error(
    hass: HomeAssistant,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the API refuses the connection."""
    mock_connection.connect_error = APIConnectionError(
        request=httpx.Request(method="GET", url="wss://test")
    )

    with pytest.raises(HomeAssistantError, match="Error talking to OpenRouter"):
        await conversation.async_converse_live(hass, live_session)

    audio_output.async_start.assert_not_called()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("events", "message"),
    [
        pytest.param([None], "Error talking to OpenRouter", id="connection_closed"),
        pytest.param(
            [ConnectionClosedError(None, None)],
            "Error talking to OpenRouter",
            id="connection_lost",
        ),
        pytest.param(
            [_error("Invalid voice", "session_update")],
            "Error communicating with the OpenRouter API: Invalid voice",
            id="session_refused",
        ),
        pytest.param(
            [
                _response_created("resp_1"),
                {
                    "type": "response.done",
                    "event_id": "event",
                    "response": {
                        "id": "resp_1",
                        "object": "realtime.response",
                        "status": "failed",
                        "status_details": {
                            "type": "failed",
                            "error": {
                                "type": "server_error",
                                "code": "server_error",
                                "message": "The model is overloaded",
                            },
                        },
                    },
                },
            ],
            "Error communicating with the OpenRouter API: The model is overloaded",
            id="response_failed",
        ),
    ],
)
async def test_api_error(
    hass: HomeAssistant,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    events: list[dict[str, Any] | Exception | None],
    message: str,
) -> None:
    """Test an error of the API ends the session with an error."""
    for event in events:
        if event is None:
            mock_connection.disconnect()
        else:
            mock_connection.receive(event)

    with pytest.raises(HomeAssistantError, match=f"^{message}$"):
        await conversation.async_converse_live(hass, live_session)

    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    # The session did not wait for the audio of the user to end
    audio_input.end()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_recoverable_api_error(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the session continues after an error that the API recovers from."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _error("Audio content of 400ms is already shorter than 500ms"),
        _committed("user_1"),
        _user_transcript("user_1", "Hello."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"hello"),
        _transcript_done("resp_1", "item_1", "Hello!"),
        _response_done("resp_1", _message("item_1", "Hello!")),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    assert "Audio content of 400ms is already shorter than 500ms" in caplog.text
    assert _chat_log_content(chat_log) == [("user", "Hello."), ("assistant", "Hello!")]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_cancel(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the caller cancels the session, which closes the connection at once."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "Tell me a joke."),
        _response_created("resp_1"),
        _audio("resp_1", "item_1", b"audio1"),
        _transcript_delta("resp_1", "item_1", "Why did the"),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    assert _chat_log_content(chat_log)[:2] == [
        ("user", "Tell me a joke."),
        ("assistant", "Why did the"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_cancel_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockRealtimeConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test a cancel after the user ended the session, while a tool runs."""
    tool = WeatherTool()
    tool.release.clear()
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), tool],
    )

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _committed("user_1"),
        _user_transcript("user_1", "What is the weather in Paris?"),
        _response_created("resp_1"),
        _response_done(
            "resp_1",
            _function_call(
                "item_1", "call_1", "test__get_weather", '{"location":"Paris"}'
            ),
        ),
        _committed("user_2"),
        _user_transcript("user_2", "Never mind."),
    )
    await tool.called.wait()
    await mock_connection.async_wait_received()
    audio_input.end()
    for _ in range(10):
        await asyncio.sleep(0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Each tool call has a result, and the chat log has all that was said
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"error": "The session ended"}),
        ("user", "Never mind."),
    ]


@pytest.mark.usefixtures("mock_init_live_component")
@pytest.mark.parametrize(
    "live_subentry_data", [{CONF_MODEL: MODEL, CONF_LLM_HASS_API: ["gone"]}]
)
async def test_unknown_llm_api(
    hass: HomeAssistant,
    mock_connect: MagicMock,
    live_session: conversation.LiveSession,
) -> None:
    """Test an LLM API that the user selected and that no longer exists."""
    with pytest.raises(HomeAssistantError, match="gone"):
        await conversation.async_converse_live(hass, live_session)

    mock_connect.assert_not_called()


@pytest.mark.usefixtures("mock_init_live_component")
async def test_unsupported_input_format(
    hass: HomeAssistant,
    mock_connect: MagicMock,
    live_session: conversation.LiveSession,
) -> None:
    """Test audio of the user that the entity cannot convert."""
    live_session.input_format = PcmFormat(sample_rate=16000, sample_width=1, channels=1)

    with pytest.raises(HomeAssistantError, match="16-bit mono PCM"):
        await conversation.async_converse_live(hass, live_session)

    mock_connect.assert_not_called()


@pytest.mark.usefixtures("mock_init_live_component")
async def test_entity(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> None:
    """Test a live subentry has a live conversation entity and no other entity."""
    entry = entity_registry.async_get(AGENT_ID)
    assert entry is not None
    assert entry.unique_id == "ulid-live"
    assert entry.config_subentry_id == "ulid-live"
    state = hass.states.get(AGENT_ID)
    assert state is not None
    assert state.attributes[ATTR_SUPPORTED_FEATURES] == (
        conversation.ConversationEntityFeature.LIVE
        | conversation.ConversationEntityFeature.NO_TEXT
    )
    assert [
        entity.entity_id
        for entity in entity_registry.entities.values()
        if entity.config_subentry_id == "ulid-live"
    ] == [AGENT_ID]
