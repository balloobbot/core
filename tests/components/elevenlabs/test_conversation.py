"""Tests for the ElevenLabs conversation entity."""

import asyncio
import base64
from collections.abc import AsyncGenerator, Callable, Generator
import hashlib
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
from elevenlabs.core import ApiError
from httpx2 import ConnectError
import probatio
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components import conversation, ffmpeg
from homeassistant.components.elevenlabs.const import (
    CONF_AGENT_ID,
    CONF_LLM,
    CONF_VOICE,
    DOMAIN,
    tools_storage_key,
)
from homeassistant.components.elevenlabs.conversation import (
    LIVE_FINISH_TIMEOUT,
    MS_PER_AUDIO_CHUNK,
    _format_schema,
)
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import chat_session, entity_registry as er, llm
from homeassistant.helpers.json import json_dumps_sorted
from homeassistant.setup import async_setup_component

PCM_16K = ffmpeg.PcmFormat(sample_rate=16000, sample_width=2, channels=1)
# 100 ms of audio at 16 kHz
CHUNK = bytes(16000 * 2 * MS_PER_AUDIO_CHUNK // 1000)


class MockWebSocket:
    """WebSocket connection to an ElevenLabs agent."""

    def __init__(self) -> None:
        """Initialize the connection."""
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self.connect = AsyncMock(return_value=self)
        self._messages: asyncio.Queue[aiohttp.WSMessage] = asyncio.Queue()

    async def send_json(self, data: dict[str, Any]) -> None:
        """Record a message of the client."""
        if self.closed:
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )
        self.sent.append(data)

    async def receive(self) -> aiohttp.WSMessage:
        """Return the next message of the agent."""
        return await self._messages.get()

    async def close(self) -> None:
        """Close the connection."""
        self.closed = True

    def agent_send(self, message: dict[str, Any]) -> None:
        """Queue a message of the agent."""
        self._messages.put_nowait(
            aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(message), None)
        )

    def agent_close(self, code: int, reason: str = "") -> None:
        """Queue the close of the connection by ElevenLabs."""
        self._messages.put_nowait(
            aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, code, reason)
        )

    def agent_start(self, output_format: str = "pcm_16000") -> None:
        """Queue the first message of the agent."""
        self.agent_send(
            {
                "type": "conversation_initiation_metadata",
                "conversation_initiation_metadata_event": {
                    "conversation_id": "conv_1",
                    "agent_output_audio_format": output_format,
                    "user_input_audio_format": "pcm_16000",
                },
            }
        )

    def agent_audio(self, audio: bytes, event_id: int) -> None:
        """Queue speech of the agent."""
        self.agent_send(
            {
                "type": "audio",
                "audio_event": {
                    "audio_base_64": base64.b64encode(audio).decode(),
                    "event_id": event_id,
                },
            }
        )

    def agent_response(self, text: str) -> None:
        """Queue the text of a message of the agent."""
        self.agent_send(
            {"type": "agent_response", "agent_response_event": {"agent_response": text}}
        )

    def agent_response_correction(self, original: str, corrected: str) -> None:
        """Queue the text that the agent said before the user interrupted it."""
        self.agent_send(
            {
                "type": "agent_response_correction",
                "agent_response_correction_event": {
                    "original_agent_response": original,
                    "corrected_agent_response": corrected,
                },
            }
        )

    def agent_response_complete(self) -> None:
        """Queue the end of the response of the agent."""
        self.agent_send(
            {
                "type": "agent_response_complete",
                "agent_response_complete_event": {"event_id": 1},
            }
        )

    def user_transcript(self, text: str) -> None:
        """Queue the transcript of the user."""
        self.agent_send(
            {
                "type": "user_transcript",
                "user_transcription_event": {"user_transcript": text},
            }
        )

    def tool_call(self, name: str, parameters: dict[str, Any]) -> None:
        """Queue a tool call of the agent."""
        self.agent_send(
            {
                "type": "client_tool_call",
                "client_tool_call": {
                    "tool_name": name,
                    "tool_call_id": f"call_{name}",
                    "parameters": parameters,
                },
            }
        )

    def sent_of_type(self, message_type: str) -> list[dict[str, Any]]:
        """Return the messages of the client with a type."""
        return [message for message in self.sent if message.get("type") == message_type]

    @property
    def sent_audio(self) -> list[bytes]:
        """Return the audio of the user that the client sent."""
        return [
            base64.b64decode(message["user_audio_chunk"])
            for message in self.sent
            if "user_audio_chunk" in message
        ]


class MockAudio:
    """Audio input and audio output of the caller of a live session."""

    def __init__(self) -> None:
        """Initialize the audio."""
        self.pcm_format: ffmpeg.PcmFormat | None = None
        self.written: list[bytes] = []
        self.cleared = 0
        self.hung_up = False
        self._input: asyncio.Queue[bytes | None] = asyncio.Queue()

    def async_start(self, pcm_format: ffmpeg.PcmFormat) -> None:
        """Set the format of the output."""
        assert self.pcm_format is None
        self.pcm_format = pcm_format

    def async_write(self, chunk: bytes) -> None:
        """Queue speech."""
        assert self.pcm_format is not None
        self.written.append(chunk)

    def async_clear(self) -> int:
        """Drop the queued speech."""
        self.cleared += 1
        dropped = sum(len(chunk) for chunk in self.written)
        self.written.clear()
        return dropped

    def async_hang_up(self) -> None:
        """End the session, as the pipeline does: the audio of the user ends."""
        self.hung_up = True
        self.end_input()

    def user_speaks(self, chunk: bytes) -> None:
        """Add audio of the user."""
        self._input.put_nowait(chunk)

    def end_input(self) -> None:
        """End the audio of the user."""
        self._input.put_nowait(None)

    async def input(self) -> AsyncGenerator[bytes]:
        """Yield the audio of the user."""
        while (chunk := await self._input.get()) is not None:
            yield chunk


class MockTool(llm.Tool):
    """Tool of the caller of a session."""

    name = "test__tool"
    description = "Test tool"
    parameters = probatio.Schema(
        {
            probatio.Required("name", description="Name of the thing"): str,
            probatio.Optional("count"): int,
        }
    )
    integration = "test"

    def __init__(self) -> None:
        """Initialize the tool."""
        self.called = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Return the arguments."""
        self.called.set()
        await self.finish.wait()
        return llm.ToolResult(data={"args": tool_input.tool_args})


@pytest.fixture
def mock_websocket() -> Generator[MockWebSocket]:
    """Mock the connection to the agent."""
    websocket = MockWebSocket()
    with patch(
        "homeassistant.components.elevenlabs.conversation.async_get_clientsession",
        return_value=Mock(ws_connect=websocket.connect),
    ):
        yield websocket


@pytest.fixture
def mock_client(mock_async_client: MagicMock) -> MagicMock:
    """Return the ElevenLabs client, with the calls for a conversation."""
    client = mock_async_client.return_value
    conversational_ai = client.conversational_ai
    conversational_ai.conversations.get_signed_url.return_value = Mock(
        signed_url="wss://api.elevenlabs.io/v1/convai/conversation?token=1"
    )
    created = 0

    async def create_tool(request: Any) -> Mock:
        nonlocal created
        created += 1
        return Mock(id=f"tool_{request.tool_config.name}_{created}")

    conversational_ai.tools.create.side_effect = create_tool
    return client


@pytest.fixture
def subentry_data() -> dict[str, Any]:
    """Return the options of the conversation entity."""
    return {
        CONF_AGENT_ID: "agent_1",
        CONF_PROMPT: "You are a test.",
        CONF_VOICE: "voice2",
    }


@pytest.fixture
async def entity_id(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_entry: MockConfigEntry,
    subentry_data: dict[str, Any],
    entity_registry: er.EntityRegistry,
) -> str:
    """Set up the integration with a conversation entity and return its ID."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry.data,
        options=mock_entry.options,
        entry_id="entry_1",
        subentries_data=[
            ConfigSubentryData(
                data=subentry_data,
                subentry_type="conversation",
                title="Phone",
                subentry_id="subentry_1",
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entity_id = entity_registry.async_get_entity_id(
        "conversation", DOMAIN, "subentry_1"
    )
    assert entity_id is not None
    return entity_id


type SessionStarter = Callable[..., asyncio.Task[None]]


@pytest.fixture
async def start_session(
    hass: HomeAssistant, entity_id: str
) -> AsyncGenerator[SessionStarter]:
    """Return a function that starts a live session with the entity."""
    tasks: list[asyncio.Task[None]] = []

    def start(audio: MockAudio, **kwargs: Any) -> asyncio.Task[None]:
        session = conversation.LiveSession(
            context=Context(),
            conversation_id="conversation_1",
            device_id=None,
            satellite_id=None,
            language=kwargs.pop("language", "en"),
            agent_id=entity_id,
            input_format=kwargs.pop("input_format", PCM_16K),
            audio_input=audio.input(),
            audio_output=audio,
            **kwargs,
        )
        task = hass.async_create_task(conversation.async_converse_live(hass, session))
        tasks.append(task)
        return task

    yield start

    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.fixture
def chat_log(hass: HomeAssistant) -> Generator[conversation.ChatLog]:
    """Return the chat log of the sessions, kept after a session ends."""
    with (
        chat_session.async_get_chat_session(
            hass, "conversation_1", context=None
        ) as session,
        conversation.async_get_chat_log(hass, session) as chat_log,
    ):
        yield chat_log


async def _wait_for(condition: Callable[[], Any]) -> None:
    """Let the session run until a condition is true."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.001)
    pytest.fail("The condition did not become true")


def _contents(chat_log: conversation.ChatLog) -> list[tuple[str, Any]]:
    """Return the role and the content of the chat log after the prompt."""
    result: list[tuple[str, Any]] = []
    for content in chat_log.content[1:]:
        if isinstance(content, conversation.ToolResultContent):
            result.append((content.role, content.result.data))
        elif isinstance(content, conversation.AssistantContent) and content.tool_calls:
            result.append(
                (content.role, [call.tool_name for call in content.tool_calls])
            )
        else:
            result.append((content.role, content.content))
    return result


async def test_entity(hass: HomeAssistant, entity_id: str) -> None:
    """Test the conversation entity only holds live sessions."""
    info = conversation.async_get_agent_info(hass, entity_id)
    assert info is not None
    assert (state := hass.states.get(entity_id)) is not None
    assert state.name == "Phone"
    assert info.supports_live is True
    assert info.supports_text is False
    assert info.supports_audio_input is False
    assert info.supports_audio_output is False


@pytest.mark.parametrize(
    "subentry_data",
    [{CONF_AGENT_ID: "agent_1", CONF_VOICE: "voice2", CONF_LLM_HASS_API: ["assist"]}],
)
async def test_entity_control(hass: HomeAssistant, entity_id: str) -> None:
    """Test the conversation entity with an LLM API can control the home."""
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["supported_features"] == (
        conversation.ConversationEntityFeature.LIVE
        | conversation.ConversationEntityFeature.NO_TEXT
        | conversation.ConversationEntityFeature.CONTROL
    )


async def test_text_input(hass: HomeAssistant, entity_id: str) -> None:
    """Test Home Assistant refuses text for the entity."""
    with pytest.raises(ServiceValidationError) as exc_info:
        await conversation.async_converse(
            hass, "Hello", None, Context(), agent_id=entity_id
        )
    assert exc_info.value.translation_key == "text_not_supported"


async def test_live_session(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_client: MagicMock,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test a session with a start message, an interruption and a goodbye."""
    audio = MockAudio()
    task = start_session(
        audio, start_message="Hello, how can I help?", extra_system_prompt="Be brief."
    )
    await _wait_for(lambda: mock_websocket.sent)

    # The session gives the agent its prompt, tools, voice and first message
    mock_client.conversational_ai.conversations.get_signed_url.assert_awaited_once_with(
        agent_id="agent_1"
    )
    assert mock_websocket.connect.await_args.args == (
        "wss://api.elevenlabs.io/v1/convai/conversation?token=1",
    )
    initiation = mock_websocket.sent[0]
    assert initiation["type"] == "conversation_initiation_client_data"
    override = initiation["conversation_config_override"]
    assert override["tts"] == {"voice_id": "voice2"}
    assert "first_message" not in override["agent"]
    assert initiation["dynamic_variables"] == {
        "start_message": "Hello, how can I help?"
    }
    assert "language" not in override["agent"]
    prompt = override["agent"]["prompt"]
    assert "llm" not in prompt
    assert prompt["tool_ids"] == ["tool_conversation__hang_up_1"]
    assert prompt["prompt"].startswith("You are a test.")
    assert "Be brief." in prompt["prompt"]
    assert conversation.LIVE_SESSION_PROMPT in prompt["prompt"]

    # The tool to hang up is a client tool in the workspace
    request = mock_client.conversational_ai.tools.create.await_args.kwargs["request"]
    assert request.tool_config.model_dump(exclude_none=True) == {
        "type": "client",
        "name": "conversation__hang_up",
        "description": conversation.LiveHangUpTool.description,
        "expects_response": True,
        "response_timeout_secs": 60,
    }
    assert hass_storage[tools_storage_key("entry_1")]["data"] == {
        "conversation__hang_up": {
            "id": "tool_conversation__hang_up_1",
            "hash": request_hash(request),
        }
    }

    # The agent says the start message first
    mock_websocket.agent_start()
    mock_websocket.agent_audio(b"hello", 1)
    mock_websocket.agent_response("Hello, how can I help?")
    mock_websocket.agent_response_complete()
    await _wait_for(lambda: audio.written)
    assert audio.pcm_format == PCM_16K
    assert audio.written == [b"hello"]

    # The audio of the user goes to the agent in chunks of 100 ms
    audio.user_speaks(CHUNK[:1000])
    audio.user_speaks(CHUNK[1000:] + CHUNK)
    await _wait_for(lambda: len(mock_websocket.sent_audio) == 2)
    assert mock_websocket.sent_audio == [CHUNK, CHUNK]

    mock_websocket.agent_send({"type": "ping", "ping_event": {"event_id": 7}})
    await _wait_for(lambda: mock_websocket.sent_of_type("pong"))
    assert mock_websocket.sent_of_type("pong") == [{"type": "pong", "event_id": 7}]

    # The user asks for a story and talks over it
    mock_websocket.user_transcript("Tell me a story.")
    mock_websocket.agent_audio(b"once", 2)
    mock_websocket.agent_audio(b"upon", 3)
    mock_websocket.agent_response("Once upon a time.")
    await _wait_for(lambda: len(audio.written) == 3)
    mock_websocket.agent_send(
        {"type": "interruption", "interruption_event": {"event_id": 4}}
    )
    # Speech from before the interruption that arrives after it
    mock_websocket.agent_audio(b"a time", 4)
    mock_websocket.agent_response_correction("Once upon a time.", "Once upon...")
    mock_websocket.user_transcript("Stop.")
    # The user said nothing for some time and the agent speaks again
    mock_websocket.user_transcript("...")
    mock_websocket.agent_audio(b"okay", 5)
    mock_websocket.agent_response("Okay.")
    mock_websocket.agent_response_complete()
    await _wait_for(lambda: audio.cleared)
    await _wait_for(lambda: audio.written)
    assert audio.cleared == 1
    assert audio.written == [b"okay"]
    assert not task.done()

    # The user says goodbye. The agent answers and hangs up
    mock_websocket.user_transcript("Goodbye.")
    mock_websocket.agent_audio(b"bye", 6)
    mock_websocket.agent_response("Goodbye!")
    with patch("homeassistant.components.elevenlabs.conversation.LIVE_QUIET_TIME", 0.2):
        mock_websocket.tool_call("conversation__hang_up", {})
        await _wait_for(lambda: audio.hung_up)
        # The session waits for the speech from before the tool call
        assert not task.done()
        mock_websocket.agent_audio(b"bye!", 6)
        await task

    assert mock_websocket.closed
    assert audio.written == [b"okay", b"bye", b"bye!"]
    # The agent gets no result: it would answer it with more speech
    assert not mock_websocket.sent_of_type("client_tool_result")
    assert _contents(chat_log) == [
        ("assistant", "Hello, how can I help?"),
        ("user", "Tell me a story."),
        ("assistant", "Once upon..."),
        ("user", "Stop."),
        ("assistant", "Okay."),
        ("user", "Goodbye."),
        ("assistant", "Goodbye!"),
        ("assistant", ["conversation__hang_up"]),
        ("tool_result", {"success": True}),
    ]


def request_hash(request: Any) -> str:
    """Return the hash that the integration stores for a tool."""
    config = request.tool_config.model_dump(exclude_none=True)
    return hashlib.sha256(json_dumps_sorted(config).encode()).hexdigest()


@pytest.mark.parametrize(
    "subentry_data",
    [
        {
            CONF_AGENT_ID: "agent_1",
            CONF_VOICE: "voice1",
            CONF_LLM: "gemini-3.5-flash",
            CONF_LLM_HASS_API: ["assist"],
        }
    ],
)
async def test_options(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the options, the language and the history of a session."""
    chat_log.async_add_user_content(conversation.UserContent(content="Hi."))
    chat_log.async_add_assistant_content_without_tools(
        conversation.AssistantContent(agent_id="test", content="Hello.")
    )
    audio = MockAudio()
    start_session(audio, language="nl-NL")
    await _wait_for(lambda: mock_websocket.sent)

    # Without a start message, the agent waits for the user
    assert mock_websocket.sent[0]["dynamic_variables"] == {"start_message": ""}
    agent = mock_websocket.sent[0]["conversation_config_override"]["agent"]
    assert agent["language"] == "nl"
    assert agent["prompt"]["llm"] == "gemini-3.5-flash"
    assert agent["prompt"]["prompt"].endswith(
        "\n\nThe conversation with the user so far:\nUser: Hi.\nYou: Hello."
    )
    # The tools of the LLM API of the options, and the tool to hang up
    created = [
        call.kwargs["request"].tool_config.name
        for call in mock_client.conversational_ai.tools.create.await_args_list
    ]
    assert "conversation__hang_up" in created
    assert "homeassistant__GetLiveContext" in created
    assert len(agent["prompt"]["tool_ids"]) == len(created)


async def test_tool_call(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the agent calls a tool of the caller, and gets its messages meanwhile."""
    audio = MockAudio()
    tool = MockTool()
    tool.finish.clear()
    start_session(
        audio,
        llm_api=llm.StaticAPI(
            hass=hass,
            id="doorbell",
            name="Doorbell",
            api_prompt="You talk to a visitor.",
            tools=[conversation.LiveHangUpTool(audio), tool],
        ),
    )
    await _wait_for(lambda: mock_websocket.sent)

    requests = [
        call.kwargs["request"].tool_config
        for call in mock_client.conversational_ai.tools.create.await_args_list
    ]
    assert [request.name for request in requests] == [
        "conversation__hang_up",
        "test__tool",
    ]
    assert requests[1].model_dump(exclude_none=True)["parameters"] == {
        "type": "object",
        "description": "",
        "properties": {
            "name": {"type": "string", "description": "Name of the thing"},
            "count": {"type": "integer", "description": "count"},
        },
        "required": ["name"],
    }
    prompt = mock_websocket.sent[0]["conversation_config_override"]["agent"]["prompt"]
    assert prompt["tool_ids"] == ["tool_conversation__hang_up_1", "tool_test__tool_2"]
    assert "You talk to a visitor." in prompt["prompt"]

    mock_websocket.agent_start()
    mock_websocket.user_transcript("Who is it?")
    mock_websocket.tool_call("test__tool", {"name": "door", "count": 2})
    await _wait_for(tool.called.is_set)

    # The tool runs. The session still answers the agent
    mock_websocket.agent_send({"type": "ping", "ping_event": {"event_id": 1}})
    await _wait_for(lambda: mock_websocket.sent_of_type("pong"))
    assert not mock_websocket.sent_of_type("client_tool_result")

    tool.finish.set()
    await _wait_for(lambda: mock_websocket.sent_of_type("client_tool_result"))
    assert mock_websocket.sent_of_type("client_tool_result") == [
        {
            "type": "client_tool_result",
            "tool_call_id": "call_test__tool",
            "result": '{"data":{"args":{"name":"door","count":2}},"error":false}',
            "is_error": False,
        }
    ]
    mock_websocket.agent_response("It is the mail.")
    mock_websocket.agent_response_complete()
    await _wait_for(lambda: len(chat_log.content) == 5)
    assert _contents(chat_log) == [
        ("user", "Who is it?"),
        ("assistant", ["test__tool"]),
        ("tool_result", {"args": {"name": "door", "count": 2}}),
        ("assistant", "It is the mail."),
    ]


async def test_tools_are_reused(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_client: MagicMock,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test a tool in the workspace is reused, and updated when it changes."""
    tools = mock_client.conversational_ai.tools
    update_agent = mock_client.conversational_ai.agents.update

    def attached_tool_ids() -> list[str]:
        """Return the tools that the last update attached to the agent."""
        assert update_agent.await_args.args == ("agent_1",)
        config = update_agent.await_args.kwargs["conversation_config"]
        return config.agent.prompt.tool_ids

    async def hold_session() -> None:
        mock_websocket.sent.clear()
        mock_websocket.closed = False
        audio = MockAudio()
        task = start_session(audio)
        mock_websocket.agent_start()
        audio.end_input()
        await task

    await hold_session()
    assert tools.create.await_count == 1
    # A conversation can only select tools of its agent
    assert update_agent.await_count == 1
    assert attached_tool_ids() == ["tool_conversation__hang_up_1"]

    # The same tool: no request
    await hold_session()
    assert tools.create.await_count == 1
    tools.update.assert_not_awaited()
    assert update_agent.await_count == 1
    prompt = mock_websocket.sent[0]["conversation_config_override"]["agent"]["prompt"]
    assert prompt["tool_ids"] == ["tool_conversation__hang_up_1"]

    # The definition changed: the tool keeps its ID
    stored = hass_storage[tools_storage_key("entry_1")]["data"]["conversation__hang_up"]
    with patch.object(conversation.LiveHangUpTool, "description", "End the call."):
        await hold_session()
    assert tools.create.await_count == 1
    tools.update.assert_awaited_once()
    assert update_agent.await_count == 1
    assert tools.update.await_args.args == ("tool_conversation__hang_up_1",)
    assert (
        tools.update.await_args.kwargs["request"].tool_config.description
        == "End the call."
    )
    assert hass_storage[tools_storage_key("entry_1")]["data"][
        "conversation__hang_up"
    ] == {
        "id": "tool_conversation__hang_up_1",
        "hash": request_hash(tools.update.await_args.kwargs["request"]),
    }
    assert stored["hash"] != request_hash(tools.update.await_args.kwargs["request"])

    # The tool was deleted from the workspace: a new one
    tools.update.side_effect = ApiError(status_code=404)
    await hold_session()
    assert tools.create.await_count == 2
    prompt = mock_websocket.sent[0]["conversation_config_override"]["agent"]["prompt"]
    assert prompt["tool_ids"] == ["tool_conversation__hang_up_2"]
    assert update_agent.await_count == 2
    assert attached_tool_ids() == ["tool_conversation__hang_up_2"]


async def test_input_ends(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test the session ends when the audio of the user ends."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    await _wait_for(lambda: audio.pcm_format)

    # The agent is silent: the session ends at once
    audio.end_input()
    await task
    assert mock_websocket.closed
    assert not audio.hung_up


async def test_system_message(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the session gives a system message to the agent and not to the chat log."""
    audio = MockAudio()
    input_ended = asyncio.Event()

    async def system_messages() -> AsyncGenerator[str]:
        yield "Nobody spoke."
        await input_ended.wait()

    task = start_session(audio, system_messages=system_messages())
    mock_websocket.agent_start()
    await _wait_for(lambda: mock_websocket.sent_of_type("user_message"))
    assert mock_websocket.sent_of_type("user_message") == [
        {
            "type": "user_message",
            "text": "Notice, not said by the user: Nobody spoke.",
        }
    ]

    mock_websocket.agent_response("Are you still there?")
    mock_websocket.agent_response_complete()
    await _wait_for(lambda: len(chat_log.content) == 2)

    audio.end_input()
    input_ended.set()
    await task
    assert _contents(chat_log) == [("assistant", "Are you still there?")]


async def test_input_ends_during_response(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the session ends at once when the user ends it during a response."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    mock_websocket.agent_audio(b"one", 1)
    mock_websocket.agent_response("One, two.")
    await _wait_for(lambda: audio.written)

    audio.end_input()
    await task
    assert mock_websocket.closed
    assert _contents(chat_log) == [("assistant", "One, two.")]


async def test_input_ends_during_tool_call(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the session waits for a tool that runs when the input ends."""
    audio = MockAudio()
    tool = MockTool()
    tool.finish.clear()
    task = start_session(
        audio,
        llm_api=llm.StaticAPI(
            hass=hass, id="test", name="Test", api_prompt="Test.", tools=[tool]
        ),
    )
    mock_websocket.agent_start()
    mock_websocket.tool_call("test__tool", {"name": "door"})
    await _wait_for(tool.called.is_set)

    audio.end_input()
    await asyncio.sleep(0.01)
    assert not task.done()

    tool.finish.set()
    await task
    assert _contents(chat_log) == [
        ("assistant", ["test__tool"]),
        ("tool_result", {"args": {"name": "door"}}),
    ]
    # Nobody hung up, so the agent gets the result
    assert mock_websocket.sent_of_type("client_tool_result")
    assert not audio.hung_up


async def test_hang_up_during_tool_call(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test the agent gets no result of a tool that finishes after a hang up."""
    audio = MockAudio()
    tool = MockTool()
    tool.finish.clear()
    task = start_session(
        audio,
        llm_api=llm.StaticAPI(
            hass=hass, id="test", name="Test", api_prompt="Test.", tools=[tool]
        ),
    )
    mock_websocket.agent_start()
    mock_websocket.tool_call("test__tool", {"name": "door"})
    await _wait_for(tool.called.is_set)

    audio.async_hang_up()
    await asyncio.sleep(0.01)
    assert not task.done()

    tool.finish.set()
    await task
    assert _contents(chat_log) == [
        ("assistant", ["test__tool"]),
        ("tool_result", {"args": {"name": "door"}}),
    ]
    assert not mock_websocket.sent_of_type("client_tool_result")


async def test_input_ends_tool_does_not_finish(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test the session does not wait forever for a tool to finish."""
    audio = MockAudio()
    tool = MockTool()
    tool.finish.clear()
    task = start_session(
        audio,
        llm_api=llm.StaticAPI(
            hass=hass, id="test", name="Test", api_prompt="Test.", tools=[tool]
        ),
    )
    mock_websocket.agent_start()
    mock_websocket.tool_call("test__tool", {"name": "door"})
    await _wait_for(tool.called.is_set)

    with patch(
        "homeassistant.components.elevenlabs.conversation.LIVE_FINISH_TIMEOUT", 0
    ):
        audio.end_input()
        await task
    assert LIVE_FINISH_TIMEOUT > 0
    assert mock_websocket.closed


async def test_interrupted_before_speech(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test a response that the user did not hear is not in the chat log."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    mock_websocket.user_transcript("Tell me a story.")
    mock_websocket.agent_response("Once upon a time.")
    mock_websocket.agent_send(
        {"type": "interruption", "interruption_event": {"event_id": 2}}
    )
    mock_websocket.agent_response_correction("Once upon a time.", "")
    mock_websocket.user_transcript("Stop.")
    mock_websocket.agent_response("Okay.")
    mock_websocket.agent_response_complete()
    # The response is in the chat log: a late correction does not apply
    mock_websocket.agent_response_correction("Okay.", "O")
    await _wait_for(lambda: len(chat_log.content) == 4)

    audio.end_input()
    await task
    assert _contents(chat_log) == [
        ("user", "Tell me a story."),
        ("user", "Stop."),
        ("assistant", "Okay."),
    ]


async def test_agent_ends_conversation(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test the entity hangs up when ElevenLabs ends the conversation."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    mock_websocket.agent_audio(b"The maximum duration is reached.", 1)
    mock_websocket.agent_close(aiohttp.WSCloseCode.OK)
    await task

    assert audio.hung_up
    assert audio.written == [b"The maximum duration is reached."]


async def test_cancel(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    chat_log: conversation.ChatLog,
) -> None:
    """Test a cancelled session closes at once and keeps the text of the agent."""
    audio = MockAudio()
    tool = MockTool()
    tool.finish.clear()
    task = start_session(
        audio,
        llm_api=llm.StaticAPI(
            hass=hass, id="test", name="Test", api_prompt="Test.", tools=[tool]
        ),
    )
    mock_websocket.agent_start()
    mock_websocket.agent_audio(b"one", 1)
    mock_websocket.tool_call("test__tool", {"name": "door"})
    await _wait_for(tool.called.is_set)
    mock_websocket.agent_response("One moment.")
    mock_websocket.agent_send({"type": "ping", "ping_event": {"event_id": 1}})
    await _wait_for(lambda: mock_websocket.sent_of_type("pong"))

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert mock_websocket.closed
    assert not audio.hung_up
    assert not mock_websocket.sent_of_type("client_tool_result")
    assert _contents(chat_log)[-1] == ("assistant", "One moment.")


async def test_connection_lost(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test ElevenLabs closes the conversation with an error."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    mock_websocket.agent_send(
        {"type": "client_error", "error_event": {"code": 1, "error_name": "bad"}}
    )
    mock_websocket.agent_close(
        aiohttp.WSCloseCode.POLICY_VIOLATION, "Override is not allowed"
    )
    with pytest.raises(HomeAssistantError):
        await task

    assert mock_websocket.closed
    assert not audio.hung_up
    assert "Override is not allowed" in caplog.text
    assert "error_name" in caplog.text


@pytest.mark.parametrize(
    "error", [ApiError(status_code=404), ConnectError("No connection")]
)
async def test_api_error(
    hass: HomeAssistant,
    mock_client: MagicMock,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    error: Exception,
) -> None:
    """Test an error of the API before the conversation starts."""
    mock_client.conversational_ai.conversations.get_signed_url.side_effect = error
    with pytest.raises(HomeAssistantError):
        await start_session(MockAudio())
    mock_websocket.connect.assert_not_awaited()


@pytest.mark.parametrize("error", [aiohttp.ClientError("No connection"), TimeoutError])
async def test_connect_error(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
    error: Exception,
) -> None:
    """Test an error when the connection to the agent is made."""
    mock_websocket.connect.side_effect = error
    with pytest.raises(HomeAssistantError):
        await start_session(MockAudio())


async def test_unsupported_output_format(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test an agent that does not send PCM audio."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start("ulaw_8000")
    with pytest.raises(HomeAssistantError):
        await task
    assert audio.pcm_format is None


async def test_output_format_of_agent(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test the audio output gets the format that the agent reports."""
    audio = MockAudio()
    start_session(audio)
    mock_websocket.agent_start("pcm_24000")
    await _wait_for(lambda: audio.pcm_format)
    assert audio.pcm_format == ffmpeg.PcmFormat(
        sample_rate=24000, sample_width=2, channels=1
    )


async def test_input_is_converted(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test audio of the user in another format is converted for the agent."""
    input_format = ffmpeg.PcmFormat(sample_rate=48000, sample_width=2, channels=2)

    async def convert(
        hass: HomeAssistant,
        from_extension: Any,
        audio_input: Any,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncGenerator[bytes]:
        assert from_extension is None
        assert args == ("s16le",)
        assert kwargs == {
            "to_sample_rate": 16000,
            "to_sample_channels": 1,
            "to_sample_bytes": 2,
            "from_pcm_format": input_format,
        }
        async for chunk in audio_input:
            assert chunk == b"48k"
            yield CHUNK

    audio = MockAudio()
    with patch(
        "homeassistant.components.elevenlabs.conversation.ffmpeg.async_convert_audio",
        convert,
    ):
        task = start_session(audio, input_format=input_format)
        mock_websocket.agent_start()
        audio.user_speaks(b"48k")
        await _wait_for(lambda: mock_websocket.sent_audio)
        assert mock_websocket.sent_audio == [CHUNK]
        audio.end_input()
        await task


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "string"},
            {"type": "string", "description": "area"},
        ),
        (
            {"type": "integer", "description": "Brightness", "minimum": 0},
            {"type": "integer", "description": "Brightness"},
        ),
        (
            {"type": "string", "enum": ["a", "b"]},
            {"type": "string", "description": "area", "enum": ["a", "b"]},
        ),
        (
            {"type": "array", "items": {"type": "string", "enum": ["a"]}},
            {
                "type": "array",
                "description": "area",
                "items": {"type": "string", "description": "area", "enum": ["a"]},
            },
        ),
        (
            {
                "anyOf": [
                    {"type": "string"},
                    {"type": "array", "items": {"type": "string"}},
                ],
                "description": "One or more domains",
            },
            {"type": "string", "description": "One or more domains"},
        ),
        (
            {
                "type": "object",
                "properties": {"when": {"format": "date"}},
                "required": ["when"],
                "additionalProperties": False,
            },
            {
                "type": "object",
                "description": "area",
                "properties": {"when": {"type": "string", "description": "when"}},
                "required": ["when"],
            },
        ),
        (
            {
                "type": "object",
                "properties": {"hours": {"type": "integer"}},
                "anyOf": [{"required": ["hours"]}],
            },
            {
                "type": "object",
                "description": "area",
                "properties": {"hours": {"type": "integer", "description": "hours"}},
            },
        ),
    ],
)
def test_format_schema(schema: dict[str, Any], expected: dict[str, Any]) -> None:
    """Test the schema of a tool parameter for ElevenLabs."""
    assert _format_schema(schema, "area") == expected


async def test_remove_entry(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test the stored tools are removed with the config entry."""
    audio = MockAudio()
    task = start_session(audio)
    mock_websocket.agent_start()
    audio.end_input()
    await task
    assert tools_storage_key("entry_1") in hass_storage

    await hass.config_entries.async_remove("entry_1")
    await hass.async_block_till_done()
    assert tools_storage_key("entry_1") not in hass_storage


async def test_agent_does_not_start(
    hass: HomeAssistant,
    mock_websocket: MockWebSocket,
    start_session: SessionStarter,
) -> None:
    """Test an agent that does not start the conversation."""
    audio = MockAudio()
    with (
        patch("homeassistant.components.elevenlabs.conversation.CONNECT_TIMEOUT", 0),
        pytest.raises(HomeAssistantError),
    ):
        await start_session(audio)
    assert mock_websocket.closed
    assert audio.pcm_format is None
