"""Tests for the Live API sessions of the live conversation entity of OpenAI."""

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator, Generator
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import audioop  # pylint: disable=deprecated-module
from freezegun.api import FrozenDateTimeFactory
import httpx
from openai import APIConnectionError
from openai._models import construct_type_unchecked
from openai.types.live import ServerEvent
import pytest
from pytest_homeassistant.common import async_fire_time_changed
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from homeassistant.components import conversation
from homeassistant.components.openai_conversation.const import (
    CONF_CHAT_MODEL,
    RECOMMENDED_LIVE_OPTIONS,
)
from homeassistant.components.openai_conversation.live_session import (
    BACKEND_INSTRUCTIONS,
    LIVE_START_MESSAGE_PROMPT,
)
from homeassistant.components.tts import PcmFormat
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, llm

from .conftest import (
    AGENT_ID,
    LIVE_MODEL,
    OUTPUT_FORMAT,
    MockAudioInput,
    WeatherTool,
    _async_wait_for,
    _chat_log_content,
)

LIVE_SESSION = "homeassistant.components.openai_conversation.live_session"

# 100 ms of audio of the model, as the API sends it all the time
SPEECH = b"\x00\x10" * 2400
SILENCE = bytes(4800)
NOISE = b"\x14\x00" * 2400

STARTED = {
    "type": "session.started",
    "event_id": "event",
    "client_event_id": "session_start",
    "session": {"id": "live_1", "model": LIVE_MODEL, "status": "active"},
}


class MockLiveConnection:
    """Connection to the Live API that gives the events of a test."""

    def __init__(self) -> None:
        """Initialize the connection."""
        self._events: asyncio.Queue[dict[str, Any] | Exception | None] = asyncio.Queue()
        self.connect_error: Exception | None = None
        self.closed = False
        self.session = Mock(
            start=AsyncMock(),
            close=AsyncMock(side_effect=self._close_session),
            input_audio=Mock(append=AsyncMock()),
            thinking=Mock(append=AsyncMock()),
        )
        self.response = Mock(create=AsyncMock(), item=Mock(create=AsyncMock()))

    def _close_session(self) -> None:
        """Close the session, as the API does when the entity asks for it."""
        self.receive(_audio(SILENCE), _session_closed("close_requested", 62))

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

    async def recv(self) -> ServerEvent:
        """Return the next event."""
        event = await self._events.get()
        self._events.task_done()
        if event is None:
            raise ConnectionClosedOK(None, None)
        if isinstance(event, Exception):
            raise event
        return construct_type_unchecked(value=event, type_=ServerEvent)

    async def __aiter__(self) -> AsyncIterator[ServerEvent]:
        """Yield the events until the connection closes."""
        while (event := await self._events.get()) is not None:
            if isinstance(event, Exception):
                raise event
            yield construct_type_unchecked(value=event, type_=ServerEvent)
            self._events.task_done()


@pytest.fixture
def session_started() -> bool:
    """Return if the API starts the session."""
    return True


@pytest.fixture
def mock_connection(session_started: bool) -> MockLiveConnection:
    """Return the connection of the live session."""
    connection = MockLiveConnection()
    if session_started:
        connection.receive(STARTED)
    return connection


@pytest.fixture
def mock_connect(mock_connection: MockLiveConnection) -> Generator[MagicMock]:
    """Mock connecting to the Live API."""

    async def enter() -> MockLiveConnection:
        if mock_connection.connect_error is not None:
            raise mock_connection.connect_error
        return mock_connection

    def connect(**kwargs: Any) -> Mock:
        return Mock(enter=enter)

    with patch(
        "openai.resources.live.live.AsyncLive.connect",
        MagicMock(side_effect=connect),
    ) as mock:
        yield mock


def _audio(audio: bytes) -> dict[str, Any]:
    """Return 100 ms of the audio of the model."""
    return {
        "type": "session.output_audio.delta",
        "delta": base64.b64encode(audio).decode(),
    }


def _user_transcript(delta: str) -> dict[str, Any]:
    """Return a piece of the transcript of the user."""
    return {
        "type": "session.input_transcript.delta",
        "event_id": "event",
        "start_ms": 0,
        "end_ms": 200,
        "delta": delta,
    }


def _transcript(delta: str) -> dict[str, Any]:
    """Return a piece of the transcript of the speech of the model."""
    return {
        "type": "session.output_transcript.delta",
        "event_id": "event",
        "start_ms": 0,
        "end_ms": 200,
        "delta": delta,
    }


async def _async_receive_at_times(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    mock_connection: MockLiveConnection,
    events: list[tuple[float, dict[str, Any]]],
) -> None:
    """Give events to the session, each at its time in seconds.

    The time passes in steps, so the timers of the session fire in their order.
    """
    now = events[0][0]
    # Two seconds after the last event, both sides were quiet for long enough
    for at, event in (*events, (events[-1][0] + 2, None)):
        while now < at:
            step = min(at - now, 0.1)
            freezer.tick(step)
            async_fire_time_changed(hass)
            now += step
        if event is not None:
            mock_connection.receive(event)
            await mock_connection.async_wait_received()


def _backend(event: dict[str, Any]) -> dict[str, Any]:
    """Return an event of a response of the backend model."""
    return {
        "type": "response.event",
        "event_id": "event",
        "delegation_id": "item_1",
        "event": event,
    }


def _function_call(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    """Return a tool call of the backend model."""
    return _backend(
        {
            "type": "response.output_item.done",
            "sequence_number": 1,
            "output_index": 0,
            "item": {
                "type": "function_call",
                "id": f"fc_{call_id}",
                "call_id": call_id,
                "name": name,
                "arguments": arguments,
                "status": "completed",
            },
        }
    )


def _delegation_created() -> dict[str, Any]:
    """Return the start of the work of the backend model."""
    return {
        "type": "session.delegation.created",
        "event_id": "event",
        "offset_ms": 9000,
        "delegation": {
            "id": "item_1",
            "type": "delegation",
            "response_id": "resp_1",
            "target": "responses",
        },
    }


def _backend_message(text: str) -> dict[str, Any]:
    """Return the answer of the backend model. The live model says it."""
    return _backend(
        {
            "type": "response.output_item.done",
            "sequence_number": 1,
            "output_index": 0,
            "item": {
                "type": "message",
                "id": "msg_1",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            },
        }
    )


def _response_completed() -> dict[str, Any]:
    """Return the end of a response of the backend model."""
    return _backend(
        {
            "type": "response.completed",
            "sequence_number": 2,
            "response": {
                "id": "resp_1",
                "status": "completed",
                "output": [],
                "usage": {
                    "input_tokens": 100,
                    "input_tokens_details": {"cached_tokens": 40},
                    "output_tokens": 20,
                    "total_tokens": 120,
                },
            },
        }
    )


def _error(message: str, client_event_id: str | None = None) -> dict[str, Any]:
    """Return an error of the API, for the command with the event ID."""
    return {
        "type": "error",
        "event_id": "event",
        "error": {
            "type": "invalid_request_error",
            "code": "invalid_value",
            "message": message,
            "client_event_id": client_event_id,
        },
    }


def _session_closed(reason: str, seconds: int) -> dict[str, Any]:
    """Return the end of the session of the API, with its usage."""
    return {
        "type": "session.closed",
        "event_id": "event",
        "reason": reason,
        "session": STARTED["session"],
        "usage": {"seconds": seconds},
    }


def _session_config(mock_connection: MockLiveConnection) -> dict[str, Any]:
    """Return the configuration that the entity started the session with."""
    mock_connection.session.start.assert_awaited_once()
    assert mock_connection.session.start.call_args.kwargs["event_id"] == "session_start"
    return mock_connection.session.start.call_args.kwargs["session"]


def _text_message(role: str, text: str) -> dict[str, Any]:
    """Return a text message of the history of a session."""
    return {
        "type": "message",
        "role": role,
        "content": [
            {
                "type": "output_text" if role == "assistant" else "input_text",
                "text": text,
            }
        ],
    }


@pytest.mark.usefixtures("mock_init_live_component")
async def test_entity(hass: HomeAssistant, entity_registry: er.EntityRegistry) -> None:
    """Test a live subentry has a live conversation entity and no other entity."""
    entries = [
        entry
        for entry in entity_registry.entities.values()
        if entry.config_subentry_id == "ulid-live"
    ]
    assert [(entry.entity_id, entry.unique_id) for entry in entries] == [
        (AGENT_ID, "ulid-live")
    ]
    agent_info = conversation.async_get_agent_info(hass, AGENT_ID)
    assert agent_info is not None
    assert agent_info.supports_live
    assert not agent_info.supports_text


@pytest.mark.usefixtures("mock_init_live_component")
@pytest.mark.parametrize("live_subentry_data", [RECOMMENDED_LIVE_OPTIONS])
async def test_speech_in_both_directions(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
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
        _audio(SILENCE),
        _user_transcript(" Tell me"),
        _user_transcript(" a joke."),
        _audio(SPEECH),
        _transcript(" Why did the chicken"),
        _audio(SPEECH),
        _transcript(" cross the road?"),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 3)
    audio_input.end()
    await task

    mock_connect.assert_called_once_with()
    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    config = _session_config(mock_connection)

    # The live model gets the prompt of the user and the names of the tools
    instructions = config.pop("instructions")
    assert instructions.startswith("You are a voice assistant for Home Assistant.")
    assert "You are in a live voice call with the user." in instructions
    assert (
        "- conversation__hang_up: End the voice call. Speak your last words before you call it."
        in instructions
    )
    assert instructions.endswith("\n\nThe user is at the front door.")
    assert conversation.LIVE_SESSION_PROMPT not in instructions

    # The backend model gets the prompt of the chat log and the tools
    backend = config["delegation"]["responses"]
    backend_instructions = backend.pop("instructions")
    assert conversation.LIVE_SESSION_PROMPT in backend_instructions
    assert "The user is at the front door." in backend_instructions
    assert backend_instructions.endswith(BACKEND_INSTRUCTIONS)
    tools = backend.pop("tools")
    assert "conversation__hang_up" in [tool["name"] for tool in tools]
    assert len(tools) > 1
    assert config == {
        "model": LIVE_MODEL,
        "audio": {
            "format": {"type": "audio/pcm", "rate": 24000},
            "output": {"voice": "marin"},
        },
        # Earlier content of the conversation is sent as text
        "input": [
            _text_message("user", "What time is it?"),
            _text_message("assistant", "4:24 PM"),
        ],
        "delegation": {
            "type": "responses",
            "responses": {
                "model": "gpt-6-luna",
                "reasoning": {"effort": "low"},
                "tool_choice": "auto",
            },
        },
    }

    # The audio of the user is sent at 24 kHz, in chunks of 40 ms
    sent = [
        base64.b64decode(sent_call.kwargs["audio"])
        for sent_call in mock_connection.session.input_audio.append.await_args_list
    ]
    assert sent
    assert all(len(chunk) == 1920 for chunk in sent)
    expected = audioop.ratecv(user_audio, 2, 1, 16000, 24000, None)[0]
    assert b"".join(sent) == expected[: len(sent) * 1920]
    assert len(expected) - len(sent) * 1920 < 1920

    audio_output.async_start.assert_called_once_with(OUTPUT_FORMAT)
    # The audio before the speech can have the start of a word
    assert audio_output.async_write.call_args_list == [
        call(SILENCE),
        call(SPEECH),
        call(SPEECH),
    ]
    # The API stops the model itself when the user interrupts
    audio_output.async_clear.assert_not_called()
    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "What time is it?"),
        ("assistant", "4:24 PM"),
        ("user", "Tell me a joke."),
        ("assistant", "Why did the chicken cross the road?"),
    ]
    assert chat_log.content[-1].agent_id == AGENT_ID


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_start_message(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test the session starts with the instruction to say the start message."""
    live_session.start_message = "Hello, you are at the front door."
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    config = _session_config(mock_connection)
    assert config["input"] == [
        _text_message(
            "developer",
            LIVE_START_MESSAGE_PROMPT.format(
                message="Hello, you are at the front door."
            ),
        )
    ]
    assert config["audio"]["output"] == {"voice": "cedar"}
    backend = config["delegation"]["responses"]
    assert backend["model"] == "gpt-4.1"
    # The backend model of the options has no reasoning
    assert "reasoning" not in backend


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("live_subentry_data", "model"),
    [
        pytest.param({}, LIVE_MODEL, id="no_model"),
        pytest.param(
            {CONF_CHAT_MODEL: "gpt-realtime-2.1"}, LIVE_MODEL, id="model_of_other_api"
        ),
        pytest.param(
            {CONF_CHAT_MODEL: "gpt-live-1.1"}, "gpt-live-1.1", id="live_api_model"
        ),
    ],
)
async def test_model(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    model: str,
) -> None:
    """Test the session uses the model of the options when the Live API has it."""
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    config = _session_config(mock_connection)
    assert config["model"] == model
    assert config["delegation"]["responses"]["model"] == "gpt-6-luna"


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param([f"Message {index}" for index in range(200)], 127, id="count"),
        pytest.param(["a" * 1500, "b" * 1500, "c" * 1500], 2, id="size"),
    ],
)
async def test_history_limit(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    messages: list[str],
    expected: int,
) -> None:
    """Test the session only gets the newest content that the API takes."""
    for message in messages:
        chat_log.async_add_user_content(conversation.UserContent(content=message))
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    assert _session_config(mock_connection)["input"] == [
        _text_message("user", message) for message in messages[-expected:]
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("tail_seconds", "written"),
    [
        # The audio output gets no silence, so it knows when the model speaks
        pytest.param(0, [NOISE, SPEECH, NOISE, SPEECH], id="no_tail"),
        # The end of a word can be quiet
        pytest.param(
            60, [NOISE, SPEECH, SILENCE, SILENCE, NOISE, SPEECH, SILENCE], id="tail"
        ),
    ],
)
async def test_silence_of_the_api(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
    tail_seconds: float,
    written: list[bytes],
) -> None:
    """Test the audio output only gets the audio of the API that has speech."""
    with patch(f"{LIVE_SESSION}.SPEECH_TAIL_SECONDS", tail_seconds):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _audio(SILENCE),
            _audio(SILENCE),
            _audio(NOISE),
            _audio(SPEECH),
            _audio(SILENCE),
            _audio(SILENCE),
            _audio(NOISE),
            _audio(SPEECH),
            _audio(SILENCE),
        )
        await mock_connection.async_wait_received()
        audio_input.end()
        await task

    assert audio_output.async_write.call_args_list == [call(chunk) for chunk in written]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the backend model calls tools and the live model says the result."""
    tool = WeatherTool()
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), tool],
    )

    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _user_transcript(" What is the weather"),
        _user_transcript(" in Paris and London?"),
        _audio(SPEECH),
        _transcript(" Let me check."),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _function_call("call_2", "test__get_weather", '{"location":"London"}'),
    )
    await mock_connection.async_wait_received()
    # The response of the backend model can have more tool calls
    assert not tool.called.is_set()

    mock_connection.receive(_response_completed())
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(
        _backend_message("It is sunny in both cities."),
        _response_completed(),
        _audio(SPEECH),
        _transcript(" Both are sunny."),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 2)
    audio_input.end()
    await task

    config = _session_config(mock_connection)
    backend = config["delegation"]["responses"]
    assert [spec["name"] for spec in backend["tools"]] == [
        "conversation__hang_up",
        "test__get_weather",
    ]
    assert backend["tools"][1] == {
        "type": "function",
        "name": "test__get_weather",
        "description": "Get the weather",
        "parameters": {
            "type": "object",
            "properties": {"location": {"type": "string"}},
            "required": ["location"],
            "additionalProperties": False,
        },
        "strict": False,
    }
    assert "You answer the door." in backend["instructions"]
    assert "You answer the door." not in config["instructions"]
    assert "- test__get_weather: Get the weather" in config["instructions"]
    assert mock_connection.response.item.create.await_args_list == [
        call(
            item={
                "type": "function_call_output",
                "call_id": call_id,
                "output": '{"data":{"weather":"sunny"},"error":false}',
            }
        )
        for call_id in ("call_1", "call_2")
    ]
    # One response of the backend model has the results of all its tool calls
    mock_connection.response.create.assert_awaited_once_with()
    # The text of the backend model is not what the user heard
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris and London?"),
        ("assistant", "Let me check."),
        (
            "tool_calls",
            [
                ("test__get_weather", {"location": "Paris"}),
                ("test__get_weather", {"location": "London"}),
            ],
        ),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("assistant", "Both are sunny."),
    ]


@pytest.fixture
def weather_api(
    hass: HomeAssistant, live_session: conversation.LiveSession, audio_output: Mock
) -> None:
    """Give the session an API with a tool that returns the weather."""
    live_session.llm_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt="You answer the door.",
        tools=[conversation.LiveHangUpTool(audio_output), WeatherTool()],
    )


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect", "weather_api")
async def test_speech_before_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test the chat log has what the model said before a tool call before it.

    The events have the order of the weather request in a real session.
    """
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _user_transcript(" What is the weather"),
        _user_transcript(" in Paris right now"),
        _delegation_created(),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _audio(SPEECH),
        _transcript(" Let me"),
        _response_completed(),
        _transcript(" check"),
    )
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    # The model says the rest of its sentence while the backend model answers
    mock_connection.receive(
        _transcript(" that"),
        _transcript(" real"),
        _backend_message("It is sunny in Paris."),
        _transcript(" quick"),
        _response_completed(),
        _transcript("."),
        _transcript(" It's sunny"),
        _transcript(" in Paris right now."),
    )
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris right now"),
        ("assistant", "Let me check that real quick."),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("assistant", "It's sunny in Paris right now."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect", "weather_api")
@pytest.mark.parametrize(
    ("events", "before_tool_call", "after_tool_result"),
    [
        pytest.param(
            [
                _backend_message("It is sunny."),
                _response_completed(),
                _transcript(". It's sunny."),
            ],
            "Let me check.",
            "It's sunny.",
            id="sentence_ends_in_first_text_of_answer",
        ),
        pytest.param(
            [
                _backend({"type": "response.failed", "response": {"id": "resp_1"}}),
                _transcript(" Sorry, that did not work."),
            ],
            "Let me check",
            "Sorry, that did not work.",
            id="backend_failed",
        ),
    ],
)
async def test_speech_after_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    events: list[dict[str, Any]],
    before_tool_call: str,
    after_tool_result: str,
) -> None:
    """Test what the model says after the backend model answered is after the result."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _user_transcript(" What is the weather in Paris?"),
        _transcript(" Let me check"),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _response_completed(),
    )
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(*events)
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("assistant", before_tool_call),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("assistant", after_tool_result),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect", "weather_api")
async def test_speech_long_after_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test what the model says after it was quiet is after the tool result."""
    with patch(f"{LIVE_SESSION}.TRANSCRIPT_IDLE_SECONDS", 0.01):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _user_transcript(" What is the weather in Paris?"),
            _transcript(" One moment"),
            _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
            _response_completed(),
        )
        await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
        await asyncio.sleep(0.05)
        # The backend model did not answer yet
        mock_connection.receive(_transcript(" Still working on it."))
        await mock_connection.async_wait_received()
        audio_input.end()
        await task

    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("assistant", "One moment"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
        ("assistant", "Still working on it."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_user_speaks_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user speaks while a tool runs. The backend model gets the result."""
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
        _user_transcript(" What is the weather in Paris?"),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _response_completed(),
    )
    await tool.called.wait()
    mock_connection.receive(_user_transcript(" Hello?"))
    await mock_connection.async_wait_received()
    tool.release.set()
    await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
    mock_connection.receive(
        _backend_message("It is sunny in Paris."),
        _response_completed(),
        _audio(SPEECH),
        _transcript(" It is sunny in Paris."),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    mock_connection.response.item.create.assert_awaited_once_with(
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
        ("user", "Hello?"),
        ("assistant", "It is sunny in Paris."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_backend_response_failed(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the tools of a response that failed are not called."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _function_call("call_1", "conversation__hang_up", "{}"),
        _backend({"type": "response.failed", "response": {"id": "resp_1"}}),
        _response_completed(),
    )
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    assert "The backend model did not respond" in caplog.text
    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == []


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_system_message(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test the live model gets a system message of the session."""
    messages: asyncio.Queue[str] = asyncio.Queue()

    async def async_system_messages() -> AsyncGenerator[str]:
        while True:
            yield await messages.get()

    live_session.system_messages = async_system_messages()
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    messages.put_nowait("Nobody spoke.")
    await _async_wait_for(
        lambda: mock_connection.session.thinking.append.await_count == 1
    )
    mock_connection.receive(_audio(SPEECH), _transcript(" Are you still there?"))
    await mock_connection.async_wait_received()
    audio_input.end()
    await task

    mock_connection.session.thinking.append.assert_awaited_once_with(
        content="Nobody spoke.", delegation_id=None
    )
    # A system message is not something the user said
    assert _chat_log_content(chat_log) == [("assistant", "Are you still there?")]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_transcript_without_end(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test the chat log gets a transcript when it does not grow anymore."""
    with patch(f"{LIVE_SESSION}.TRANSCRIPT_IDLE_SECONDS", 0.01):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(_user_transcript(" Hello"), _user_transcript(" there."))
        await _async_wait_for(
            lambda: _chat_log_content(chat_log) == [("user", "Hello there.")]
        )
        mock_connection.receive(_transcript(" Hi."))
        await _async_wait_for(lambda: len(chat_log.content) == 3)
        mock_connection.receive(_transcript(" Anything else?"))
        await _async_wait_for(lambda: len(chat_log.content) == 4)
        assert not task.done()
        audio_input.end()
        await task

    assert _chat_log_content(chat_log) == [
        ("user", "Hello there."),
        ("assistant", "Hi."),
        ("assistant", "Anything else?"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_short_answer_after_interruption(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test the chat log has the question of the user before a short answer.

    The events have the order and the times of a real session. The text of the
    user arrives late, so the answer ends before the question does.
    """
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    await _async_receive_at_times(
        hass,
        freezer,
        mock_connection,
        [
            (43.859, _user_transcript("Please")),
            (43.997, _user_transcript(" tell me")),
            (44.650, _user_transcript(" a long")),
            (44.806, _user_transcript(" story")),
            (45.506, _user_transcript(" about a")),
            (45.675, _user_transcript(" dragon")),
            (45.809, _user_transcript(" who learns")),
            (46.475, _user_transcript(" to bake")),
            (46.476, _transcript("In a")),
            (46.630, _user_transcript(" bread")),
            (46.630, _transcript(" cave")),
            (46.790, _transcript(" above")),
            (46.979, _transcript(" a")),
            (47.180, _transcript(" village")),
            (47.336, _transcript(" lived")),
            (47.693, _transcript(" a dragon")),
            (48.073, _transcript(" named")),
            (48.486, _transcript(" Bramble")),
            (48.670, _transcript(".")),
            (49.269, _transcript(" Bramble")),
            (49.655, _transcript(" had a")),
            (50.098, _transcript(" problem")),
            (50.461, _transcript(":")),
            # The user started to interrupt at 49.684
            (51.066, _user_transcript("Stop")),
            (51.864, _user_transcript(", stop")),
            (52.452, _user_transcript("—wait")),
            (52.615, _user_transcript(" a")),
            (53.018, _user_transcript(" moment")),
            (53.692, _user_transcript(". What")),
            (53.862, _user_transcript(" is")),
            (54.149, _user_transcript(" two")),
            (54.299, _transcript("Four")),
            (54.456, _user_transcript(" plus two")),
            (54.457, _transcript(".")),
            (54.608, _user_transcript(" ?")),
        ],
    )
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        ("user", "Please tell me a long story about a dragon who learns to bake bread"),
        (
            "assistant",
            "In a cave above a village lived a dragon named Bramble. "
            "Bramble had a problem:",
        ),
        ("user", "Stop, stop—wait a moment. What is two plus two ?"),
        ("assistant", "Four."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_answer_before_text_of_user(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test a short word of the user comes before the answer to it.

    The text of the word can arrive after the first text of the answer.
    """
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    await _async_receive_at_times(
        hass,
        freezer,
        mock_connection,
        [
            (0, _transcript(" Sure")),
            (0.5, _user_transcript(" Yes.")),
            (0.5, _transcript(", turning it on.")),
        ],
    )
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        ("user", "Yes."),
        ("assistant", "Sure, turning it on."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_mark_without_words_after_interruption(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test a mark without a word does not become an entry of the chat log.

    The events have the order and the times of a real session. The dash of
    the story arrives after the first text of the user ended the story.
    """
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    await _async_receive_at_times(
        hass,
        freezer,
        mock_connection,
        [
            (40.963, _transcript("In a")),
            (41.119, _transcript(" valley")),
            (41.285, _transcript(" where the")),
            (41.443, _transcript(" clouds")),
            (42.013, _transcript(" snag")),
            (42.452, _transcript("ged")),
            (42.654, _transcript(" on")),
            (42.873, _transcript(" pine")),
            (43.030, _transcript(" trees")),
            (43.267, _transcript(",")),
            (43.423, _transcript(" there")),
            (44.083, _transcript(" lived")),
            (44.209, _transcript(" a dragon")),
            (44.640, _transcript(" named")),
            (45.022, _transcript(" Brim")),
            (45.617, _user_transcript("Stop")),
            (45.643, _transcript("—")),
            (46.422, _user_transcript(",")),
            (47.005, _user_transcript(" stop")),
            (47.248, _user_transcript("—wait")),
            (47.608, _user_transcript(" a")),
            (47.749, _user_transcript(" moment")),
            (48.245, _user_transcript(" .")),
            (48.417, _user_transcript(" What is")),
            (48.736, _user_transcript(" two")),
            (48.868, _transcript("Four.")),
            (49.015, _user_transcript(" plus two")),
            (49.173, _user_transcript("?")),
        ],
    )
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        (
            "assistant",
            "In a valley where the clouds snagged on pine trees, "
            "there lived a dragon named Brim",
        ),
        ("user", "Stop, stop—wait a moment . What is two plus two?"),
        ("assistant", "Four."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_new_utterance_without_space(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
) -> None:
    """Test a space is between two utterances of the model in one entry.

    The events have the order and the times of a real session. The API sends
    the start of an utterance and the rest of a word without a space.
    """
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    await _async_receive_at_times(
        hass,
        freezer,
        mock_connection,
        [
            (1.756, _transcript("Hello,")),
            (1.925, _transcript(" this")),
            (2.121, _transcript(" is")),
            (2.279, _transcript(" Home")),
            (2.683, _transcript(" Assistant")),
            (3.089, _transcript(".")),
            (3.545, _transcript(" Do")),
            (3.748, _transcript(" you want")),
            (3.937, _transcript(" to")),
            (4.118, _transcript(" hear a")),
            (4.315, _transcript(" fun")),
            (4.503, _transcript(" fact")),
            (4.713, _transcript(" about")),
            (4.958, _user_transcript("Yes")),
            (5.104, _transcript(" the ocean")),
            (5.476, _transcript("?")),
            (6.129, _transcript("The")),
            (6.365, _transcript(" ocean")),
            (6.721, _transcript(" has")),
            (6.884, _transcript(" underwater")),
            (7.694, _transcript(" lakes")),
            (8.117, _transcript(" and")),
            (8.289, _transcript(" rivers")),
            (8.709, _transcript("—")),
            (9.124, _transcript("extra-s")),
            (9.294, _transcript("alty")),
            (9.719, _transcript(" water")),
            (10.344, _transcript(" can")),
            (10.491, _transcript(" pool")),
            (10.888, _transcript(" on the")),
            (11.334, _transcript(" seaf")),
            (11.523, _transcript("loor")),
            (11.712, _transcript(" and")),
            (12.164, _transcript(" form")),
            (12.306, _transcript(" its own")),
            (12.723, _transcript(" shoreline")),
            (12.894, _transcript(".")),
        ],
    )
    audio_input.end()
    await task

    assert _chat_log_content(chat_log) == [
        (
            "assistant",
            "Hello, this is Home Assistant. Do you want to hear a fun fact about",
        ),
        ("user", "Yes"),
        (
            "assistant",
            "the ocean? The ocean has underwater lakes and rivers—extra-salty "
            "water can pool on the seafloor and form its own shoreline.",
        ),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the model says its last words after the backend model hung up."""
    with patch(f"{LIVE_SESSION}.HANG_UP_QUIET_SECONDS", 0.3):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _user_transcript(" Bye."),
            _audio(SPEECH),
            _transcript(" Sure."),
            _function_call("call_1", "conversation__hang_up", "{}"),
            _response_completed(),
        )
        # The hang-up ends the audio of the user
        await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
        for _ in range(10):
            await asyncio.sleep(0)
        # The API has no event for the end of the speech
        assert not task.done()
        mock_connection.receive(
            _backend_message(""),
            _response_completed(),
            _audio(SILENCE),
            _audio(SPEECH),
            _transcript(" Goodbye"),
            _transcript("."),
        )
        await mock_connection.async_wait_received()
        assert not task.done()
        # The session ends when the model is quiet
        await task

    await _async_wait_for(lambda: mock_connection.closed)
    mock_connection.session.close.assert_awaited_once_with()
    audio_output.async_hang_up.assert_called_once_with()
    assert audio_output.async_write.call_args_list == [
        call(SPEECH),
        call(SILENCE),
        call(SPEECH),
    ]
    audio_output.async_clear.assert_not_called()
    mock_connection.response.item.create.assert_awaited_once_with(
        item={
            "type": "function_call_output",
            "call_id": "call_1",
            "output": '{"data":{"success":true},"error":false}',
        }
    )
    assert _chat_log_content(chat_log) == [
        ("user", "Bye."),
        ("assistant", "Sure."),
        ("tool_calls", [("conversation__hang_up", {})]),
        ("tool_result", "conversation__hang_up", {"success": True}),
        ("assistant", "Goodbye."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up_time_limit(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test a session ends after a hang up when the model does not get quiet."""
    with (
        patch(f"{LIVE_SESSION}.HANG_UP_QUIET_SECONDS", 60),
        patch(f"{LIVE_SESSION}.HANG_UP_TIMEOUT", 0.05),
    ):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _function_call("call_1", "conversation__hang_up", "{}"),
            _response_completed(),
        )
        await task

    audio_output.async_hang_up.assert_called_once_with()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_hang_up_before_input_ends(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test a hang-up while the audio of the user still runs.

    The session goes on until the audio ends.
    """

    def hang_up() -> None:
        audio_output.hung_up = True

    audio_output.async_hang_up.side_effect = hang_up
    with patch(f"{LIVE_SESSION}.HANG_UP_QUIET_SECONDS", 0.01):
        task = hass.async_create_task(
            conversation.async_converse_live(hass, live_session)
        )
        mock_connection.receive(
            _user_transcript(" Bye."),
            _function_call("call_1", "conversation__hang_up", "{}"),
            _response_completed(),
        )
        await _async_wait_for(lambda: mock_connection.response.create.await_count == 1)
        mock_connection.receive(
            _backend_message(""),
            _response_completed(),
            _audio(SPEECH),
            _transcript(" Goodbye."),
        )
        await mock_connection.async_wait_received()
        await asyncio.sleep(0.05)
        # The model is quiet, but the caller did not end the audio of the user
        assert not task.done()

        audio_input.end()
        await task

    audio_output.async_hang_up.assert_called_once_with()
    audio_output.async_write.assert_called_once_with(SPEECH)
    mock_connection.response.create.assert_awaited_once_with()
    assert _chat_log_content(chat_log) == [
        ("user", "Bye."),
        ("tool_calls", [("conversation__hang_up", {})]),
        ("tool_result", "conversation__hang_up", {"success": True}),
        ("assistant", "Goodbye."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_without_speech(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the session ends when the audio of the user ends."""
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    audio_output.async_start.assert_called_once_with(OUTPUT_FORMAT)
    audio_output.async_write.assert_not_called()
    mock_connection.session.thinking.append.assert_not_called()
    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_during_speech(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user ends the session while the model speaks."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(_transcript(" Once upon"), _audio(SPEECH))
    await mock_connection.async_wait_received()
    freezer.tick(2)
    mock_connection.receive(_user_transcript(" Stop."), _transcript(" a time"))
    await mock_connection.async_wait_received()
    audio_input.end()
    # The session does not wait for the model
    await task

    audio_output.async_write.assert_called_once_with(SPEECH)
    audio_output.async_hang_up.assert_not_called()
    # What the model said after the user interrupted comes after the user
    assert _chat_log_content(chat_log) == [
        ("assistant", "Once upon"),
        ("user", "Stop."),
        ("assistant", "a time"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_input_ends_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
) -> None:
    """Test the user ends the session while a tool runs. The chat log gets the result."""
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
        _user_transcript(" What is the weather in Paris?"),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _response_completed(),
    )
    await tool.called.wait()
    audio_input.end()
    for _ in range(10):
        await asyncio.sleep(0)
    assert not task.done()
    # Nobody hears what the model does now
    mock_connection.receive(_audio(SPEECH), _transcript(" One moment."))
    await mock_connection.async_wait_received()

    tool.release.set()
    await task

    audio_output.async_write.assert_not_called()
    # The backend model does not get the result
    mock_connection.response.item.create.assert_not_called()
    mock_connection.response.create.assert_not_called()
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"weather": "sunny"}),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_connect_error(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the API refuses the connection."""
    mock_connection.connect_error = APIConnectionError(
        request=httpx.Request(method="GET", url="wss://test")
    )

    with pytest.raises(HomeAssistantError, match="^Error talking to OpenAI$"):
        await conversation.async_converse_live(hass, live_session)

    audio_output.async_start.assert_not_called()
    mock_connection.session.start.assert_not_called()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    ("session_started", "events", "message"),
    [
        pytest.param(
            False,
            [_error("Session access denied.")],
            "Error talking to OpenAI: Session access denied.",
            id="session_refused",
        ),
        pytest.param(False, [None], "Error talking to OpenAI", id="closed_at_start"),
        pytest.param(True, [None], "Error talking to OpenAI", id="connection_closed"),
        pytest.param(
            True,
            [ConnectionClosedError(None, None)],
            "Error talking to OpenAI",
            id="connection_lost",
        ),
        pytest.param(
            True,
            [_error("The model `gpt-0` does not exist.", "session_start")],
            "Error talking to OpenAI: The model `gpt-0` does not exist.",
            id="backend_refused",
        ),
        pytest.param(
            True,
            [_session_closed("expired", 7200), None],
            "Error talking to OpenAI",
            id="session_closed",
        ),
    ],
)
async def test_api_error(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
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
    mock_connection.session.close.assert_awaited_once_with()
    # The session did not wait for the audio of the user to end
    audio_input.end()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize("session_started", [False])
async def test_session_does_not_start(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the API does not answer the start of the session."""
    with (
        patch(f"{LIVE_SESSION}.CONNECT_TIMEOUT", 0),
        pytest.raises(HomeAssistantError, match="^Error talking to OpenAI$"),
    ):
        await conversation.async_converse_live(hass, live_session)

    audio_output.async_start.assert_not_called()
    await _async_wait_for(lambda: mock_connection.closed)


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_session_close(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the entity closes the session of the API and does not wait for it."""
    caplog.set_level(
        logging.DEBUG, logger="homeassistant.components.openai_conversation"
    )
    mock_connection.session.close.side_effect = None
    audio_input.end()

    await conversation.async_converse_live(hass, live_session)

    await _async_wait_for(lambda: mock_connection.session.close.await_count == 1)
    mock_connection.session.close.assert_awaited_once_with()
    # The connection stays open for the answer of the API
    assert not mock_connection.closed
    mock_connection.receive(_audio(SILENCE), _session_closed("close_requested", 62))
    await _async_wait_for(lambda: mock_connection.closed)
    assert (
        "The Live API closed the session (close_requested) after 62 seconds"
        in caplog.text
    )


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
@pytest.mark.parametrize(
    "close_error",
    [
        pytest.param(None, id="no_answer"),
        pytest.param(ConnectionClosedError(None, None), id="connection_lost"),
    ],
)
async def test_session_close_fails(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    close_error: Exception | None,
) -> None:
    """Test the entity closes the connection when the API does not close the session."""
    mock_connection.session.close.side_effect = close_error
    audio_input.end()

    with patch(f"{LIVE_SESSION}.SESSION_CLOSE_TIMEOUT", 0.01):
        await conversation.async_converse_live(hass, live_session)
        await _async_wait_for(lambda: mock_connection.closed)

    mock_connection.session.close.assert_awaited_once_with()


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_recoverable_api_error(
    hass: HomeAssistant,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_input: MockAudioInput,
    audio_output: Mock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test the session stays open after an error in a command."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(_error("The content is too long."), _audio(SPEECH))
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    audio_input.end()
    await task

    assert "Error from the Live API: The content is too long." in caplog.text


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_cancel(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the caller cancels the session while the model speaks."""
    task = hass.async_create_task(conversation.async_converse_live(hass, live_session))
    mock_connection.receive(
        _user_transcript(" Tell me a joke."),
        _audio(SPEECH),
        _transcript(" Why did the"),
    )
    await _async_wait_for(lambda: audio_output.async_write.call_count == 1)
    await mock_connection.async_wait_received()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    mock_connection.session.close.assert_awaited_once_with()
    assert _chat_log_content(chat_log) == [
        ("user", "Tell me a joke."),
        ("assistant", "Why did the"),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_cancel_during_tool_call(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
    live_session: conversation.LiveSession,
    audio_output: Mock,
) -> None:
    """Test the caller cancels the session while a tool runs."""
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
        _user_transcript(" What is the weather in Paris?"),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _response_completed(),
        _transcript(" One moment."),
    )
    await tool.called.wait()
    await mock_connection.async_wait_received()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The entity does not wait until the connection is closed
    await _async_wait_for(lambda: mock_connection.closed)
    mock_connection.session.close.assert_awaited_once_with()
    # Each tool call has a result, and the chat log has all that was said
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"error": "The session ended"}),
        ("assistant", "One moment."),
    ]


@pytest.mark.usefixtures("mock_init_live_component", "mock_connect")
async def test_cancel_after_input_ends(
    hass: HomeAssistant,
    chat_log: conversation.ChatLog,
    mock_connection: MockLiveConnection,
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
        _user_transcript(" What is the weather in Paris?"),
        _function_call("call_1", "test__get_weather", '{"location":"Paris"}'),
        _response_completed(),
    )
    await tool.called.wait()
    mock_connection.receive(_user_transcript(" Never mind."))
    await mock_connection.async_wait_received()
    audio_input.end()
    for _ in range(10):
        await asyncio.sleep(0)
    # The session waits for the tool
    assert not task.done()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await _async_wait_for(lambda: mock_connection.closed)
    mock_connection.response.item.create.assert_not_called()
    # Each tool call has a result, and the chat log has all that was said
    assert _chat_log_content(chat_log) == [
        ("user", "What is the weather in Paris?"),
        ("tool_calls", [("test__get_weather", {"location": "Paris"})]),
        ("tool_result", "test__get_weather", {"error": "The session ended"}),
        ("user", "Never mind."),
    ]


@pytest.mark.usefixtures("mock_init_live_component")
@pytest.mark.parametrize("live_subentry_data", [{CONF_LLM_HASS_API: ["gone"]}])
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
