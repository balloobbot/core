"""Tests for the live conversation entity of Google Generative AI Conversation."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import suppress
from unittest.mock import MagicMock, Mock

from google.genai.types import (
    Content,
    FunctionCall,
    LiveServerContent,
    LiveServerMessage,
    LiveServerToolCall,
    Modality,
    Part,
    Transcription,
)
import pytest

from homeassistant.components import conversation, live_conversation
from homeassistant.components.conversation import AssistantContent, UserContent
from homeassistant.components.google_generative_ai_conversation.const import LIVE_MODEL
from homeassistant.components.google_generative_ai_conversation.entity import (
    ERROR_GETTING_RESPONSE,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import chat_session, entity_registry as er

from . import API_ERROR_500
from .test_conversation_live import (
    GENERATION_COMPLETE,
    INPUT_FORMAT,
    TURN_COMPLETE,
    MockLiveSession,
    _speech,
    mock_init_live_component,  # noqa: F401
    mock_live_connect,  # noqa: F401
    mock_live_session,  # noqa: F401
)

AGENT_ID = "live_conversation.google_ai_live"


@pytest.mark.usefixtures("mock_init_live_component")
async def test_entities(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test a Live subentry has a conversation and a live conversation entity."""
    entry = entity_registry.async_get(AGENT_ID)
    assert entry is not None
    conversation_entry = entity_registry.async_get("conversation.google_ai_live")
    assert conversation_entry is not None

    assert entry.config_subentry_id == "ulid-live"
    assert entry.config_subentry_id == conversation_entry.config_subentry_id
    assert entry.device_id == conversation_entry.device_id
    assert live_conversation.async_get_live_conversation_entity(hass, AGENT_ID)
    # The conversation entity takes text and voice commands
    assert conversation.async_get_agent_info(hass, AGENT_ID) is None


@pytest.mark.usefixtures("mock_init_live_component")
async def test_live_session_config(
    hass: HomeAssistant,
    mock_live_connect: MagicMock,  # noqa: F811
) -> None:
    """Test the configuration of the connection of a live session."""

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=Mock(hung_up=False),
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat) as chat_log,
    ):
        session.conversation_id = session_of_chat.conversation_id
        await live_conversation.async_converse(hass, session)
        prompt = chat_log.content[0].content

    kwargs = mock_live_connect.call_args.kwargs
    assert kwargs["model"] == LIVE_MODEL
    config = kwargs["config"]
    assert config.response_modalities == [Modality.AUDIO]
    assert config.speech_config.voice_config.prebuilt_voice_config.voice_name == (
        "zephyr"
    )
    assert config.system_instruction == prompt
    # The tools of the user, and the tool to hang up
    tool_names = [
        declaration.name
        for tool in config.tools
        for declaration in tool.function_declarations
    ]
    assert "intent__HassTurnOn" in tool_names
    assert tool_names[-1] == "hang_up"


@pytest.mark.parametrize(("hung_up", "returned"), [(False, True), (True, False)])
@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_end(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
    hung_up: bool,
    returned: bool,
) -> None:
    """Test that a live session lets the model finish only after a hang up."""
    input_ended = asyncio.Event()

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        await input_ended.wait()

    audio_output = Mock(hung_up=hung_up)
    # The model is in a response when the audio of the user ends
    mock_live_session.steps = [[_speech(b"audio1", "Hello")]]
    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=audio_output,
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat),
    ):
        task = hass.async_create_task(live_conversation.async_converse(hass, session))
        while not audio_output.async_write.called:
            await asyncio.sleep(0)
        input_ended.set()
        for _ in range(10):
            await asyncio.sleep(0)
        assert task.done() is returned
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_send_error(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that a live session fails when the audio of the user cannot be sent."""
    mock_live_session.send_realtime_input.side_effect = API_ERROR_500

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(3200)
        await asyncio.Event().wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=Mock(hung_up=False),
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat),
        pytest.raises(HomeAssistantError, match=ERROR_GETTING_RESPONSE),
    ):
        await live_conversation.async_converse(hass, session)


@pytest.mark.usefixtures("mock_init_live_component")
async def test_live_session_earlier_chat_log(
    hass: HomeAssistant,
    mock_live_connect: MagicMock,  # noqa: F811
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that the system prompt has the chat log of earlier sessions."""
    input_ended = asyncio.Event()

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        await input_ended.wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=Mock(hung_up=False),
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat) as chat_log,
    ):
        chat_log.async_add_assistant_content_without_tools(
            AssistantContent(agent_id=AGENT_ID, content="Hm?")
        )
        chat_log.async_add_user_content(UserContent(content="Yeah, hang up."))
        session.conversation_id = session_of_chat.conversation_id
        task = hass.async_create_task(live_conversation.async_converse(hass, session))
        while not mock_live_session.send_realtime_input.called:
            await asyncio.sleep(0)
        input_ended.set()
        async with asyncio.timeout(1):
            await task

    config = mock_live_connect.call_args.kwargs["config"]
    assert config.system_instruction.endswith(
        "\nThis is the conversation with the user in earlier sessions:\n"
        "Assistant: Hm?\n"
        "User: Yeah, hang up."
    )
    mock_live_session.send_client_content.assert_not_called()


@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_system_message(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that a live session gives a system message to the model."""
    input_ended = asyncio.Event()

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        await input_ended.wait()

    async def system_messages() -> AsyncGenerator[str]:
        yield "Nobody spoke."
        await input_ended.wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=Mock(hung_up=False),
        system_messages=system_messages(),
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat),
    ):
        task = hass.async_create_task(live_conversation.async_converse(hass, session))
        while not mock_live_session.send_client_content.called:
            await asyncio.sleep(0)
        input_ended.set()
        async with asyncio.timeout(1):
            await task

    mock_live_session.send_client_content.assert_awaited_once_with(
        turns=Content(
            role="user",
            parts=[Part(text="Notice, not said by the user: Nobody spoke.")],
        ),
        turn_complete=True,
    )


@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_lead_in(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that a live session sends soft noise before the audio of the user."""

    async def audio() -> AsyncGenerator[bytes]:
        yield b"\x01" * 1280

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=Mock(hung_up=False),
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat),
    ):
        await live_conversation.async_converse(hass, session)

    sent = [
        call_.kwargs["audio"].data
        for call_ in mock_live_session.send_realtime_input.await_args_list
    ]
    # One second of noise in chunks of 40 ms, then the audio of the user
    assert len(sent) == 26
    assert sent[-1] == b"\x01" * 1280
    noise = b"".join(sent[:-1])
    samples = [
        int.from_bytes(noise[index : index + 2], "little", signed=True)
        for index in range(0, len(noise), 2)
    ]
    assert len(samples) == 16000
    assert max(samples) > 0 > min(samples)
    assert all(-50 <= sample <= 50 for sample in samples)


@pytest.mark.parametrize(("spoke", "results_sent"), [(True, 0), (False, 1)])
@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_hang_up_result(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
    spoke: bool,
    results_sent: int,
) -> None:
    """Test that the model gets the result of a hang up only when it did not speak."""
    audio_output = Mock(hung_up=False)

    def hang_up() -> None:
        audio_output.hung_up = True

    audio_output.async_hang_up.side_effect = hang_up
    step = [
        LiveServerMessage(
            tool_call=LiveServerToolCall(
                function_calls=[FunctionCall(id="call-1", name="hang_up", args={})]
            )
        ),
        TURN_COMPLETE,
    ]
    if spoke:
        step.insert(0, _speech(b"audio1", "Done."))
    mock_live_session.steps = [step]

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        await asyncio.Event().wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=audio_output,
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat),
    ):
        task = hass.async_create_task(live_conversation.async_converse(hass, session))
        while not audio_output.async_hang_up.called:
            await asyncio.sleep(0)
        for _ in range(10):
            await asyncio.sleep(0)
        assert mock_live_session.send_tool_response.await_count == results_sent
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_message_without_audio(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that the model says again a message that it gave without audio."""
    text_only = LiveServerMessage(
        server_content=LiveServerContent(
            output_transcription=Transcription(text="Hello!")
        )
    )
    mock_live_session.steps = [
        [text_only, GENERATION_COMPLETE, TURN_COMPLETE],
        [_speech(b"audio1", "Hello!"), GENERATION_COMPLETE, TURN_COMPLETE],
    ]
    audio_output = Mock(hung_up=False)

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        await asyncio.Event().wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=audio_output,
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat) as chat_log,
    ):
        session.conversation_id = session_of_chat.conversation_id
        task = hass.async_create_task(live_conversation.async_converse(hass, session))
        while not audio_output.async_write.called:
            await asyncio.sleep(0)
        for _ in range(10):
            await asyncio.sleep(0)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

        mock_live_session.send_client_content.assert_awaited_once_with(
            turns=Content(
                role="user",
                parts=[
                    Part(text="The user did not hear your last message. Say it again.")
                ],
            ),
            turn_complete=True,
        )
        # The chat log has the message once
        assert [
            content.content
            for content in chat_log.content
            if isinstance(content, AssistantContent)
        ] == ["Hello!"]


@pytest.mark.usefixtures("mock_init_live_component", "mock_live_connect")
async def test_live_session_speaks_after_hang_up_result(
    hass: HomeAssistant,
    mock_live_session: MockLiveSession,  # noqa: F811
) -> None:
    """Test that the session waits for the model to speak after a silent hang up."""
    audio_output = Mock(hung_up=False)
    hung_up = asyncio.Event()

    def hang_up() -> None:
        audio_output.hung_up = True
        hung_up.set()

    audio_output.async_hang_up.side_effect = hang_up
    # Time in which the session can see that the audio of the user ended
    wait = [LiveServerMessage()] * 10
    mock_live_session.steps = [
        [
            LiveServerMessage(
                tool_call=LiveServerToolCall(
                    function_calls=[FunctionCall(id="call-1", name="hang_up", args={})]
                )
            ),
            *wait,
            # The model sometimes gives its goodbye as text only
            LiveServerMessage(
                server_content=LiveServerContent(
                    output_transcription=Transcription(text="Goodbye!")
                )
            ),
            GENERATION_COMPLETE,
            TURN_COMPLETE,
        ],
        [*wait, _speech(b"audio1", "Goodbye!"), GENERATION_COMPLETE, TURN_COMPLETE],
    ]

    async def audio() -> AsyncGenerator[bytes]:
        yield bytes(320)
        # The audio of the user ends at a hang up
        await hung_up.wait()

    session = live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=AGENT_ID,
        input_format=INPUT_FORMAT,
        audio_input=audio(),
        audio_output=audio_output,
    )

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat) as chat_log,
    ):
        session.conversation_id = session_of_chat.conversation_id
        async with asyncio.timeout(1):
            await live_conversation.async_converse(hass, session)

        assert mock_live_session.send_tool_response.await_count == 1
        audio_output.async_write.assert_called_once_with(b"audio1")
        # The chat log has the goodbye that the user heard
        assert [
            content.content
            for content in chat_log.content
            if isinstance(content, AssistantContent) and content.content
        ] == ["Goodbye!"]
