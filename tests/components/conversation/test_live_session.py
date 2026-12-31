"""Test live sessions with a conversation entity."""

from collections.abc import AsyncGenerator
from unittest.mock import Mock, patch

import probatio
import pytest

from homeassistant.components import conversation, tts
from homeassistant.components.conversation import agent_manager
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import chat_session, llm
from homeassistant.util import dt as dt_util

from .common import LIVE_AGENT_ID, MockLiveConversationEntity


async def _audio() -> AsyncGenerator[bytes]:
    yield b""


def _session(
    audio_output: conversation.LiveAudioOutput,
    llm_api: llm.API | None = None,
    agent_id: str = LIVE_AGENT_ID,
) -> conversation.LiveSession:
    """Return a live session."""
    return conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=agent_id,
        input_format=tts.PcmFormat(sample_rate=16000, sample_width=2, channels=1),
        audio_input=_audio(),
        audio_output=audio_output,
        llm_api=llm_api,
    )


async def test_default_llm_api(hass: HomeAssistant) -> None:
    """Test a session without an API of the caller has an API to hang up."""
    audio_output = Mock()
    session = _session(audio_output)

    llm_api = session.get_llm_api(hass)
    assert session.get_llm_api(hass) is llm_api
    assert llm_api.id != _session(audio_output).get_llm_api(hass).id

    llm_context = session.as_llm_context("test")
    # The entities that are exposed to Assist
    assert llm_context.assistant == "conversation"
    instance = await llm_api.async_get_api_instance(llm_context)
    assert [tool.name for tool in instance.tools] == ["conversation__hang_up"]
    assert "live voice call" in instance.api_prompt

    result = await instance.async_call_tool(
        llm.ToolInput(tool_name="conversation__hang_up", tool_args={})
    )
    assert result.data == {"success": True}
    audio_output.async_hang_up.assert_called_once_with()


async def test_llm_api_of_caller(hass: HomeAssistant) -> None:
    """Test a caller gives its own tools next to the tool to hang up."""

    class SnapshotTool(llm.Tool):
        name = "test__snapshot"
        description = "Look at the camera"
        parameters = probatio.Schema({})
        integration = "test"

        async def async_call(
            self,
            hass: HomeAssistant,
            tool_input: llm.ToolInput,
            llm_context: llm.LLMContext,
        ) -> llm.ToolResult:
            return llm.ToolResult(data={})

    audio_output = Mock()
    caller_api = llm.StaticAPI(
        hass=hass,
        id="doorbell",
        name="Doorbell",
        api_prompt=conversation.LIVE_SESSION_PROMPT,
        tools=[conversation.LiveHangUpTool(audio_output), SnapshotTool()],
    )
    session = _session(audio_output, caller_api)

    assert session.get_llm_api(hass) is caller_api
    instance = await caller_api.async_get_api_instance(session.as_llm_context("test"))
    assert [tool.name for tool in instance.tools] == [
        "conversation__hang_up",
        "test__snapshot",
    ]


@pytest.mark.usefixtures("init_live_agent")
async def test_converse_live(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> None:
    """Test the entity holds a session with a chat log, and its state is the time."""
    state = hass.states.get(LIVE_AGENT_ID)
    assert state
    assert state.state == STATE_UNKNOWN

    handled: list[tuple[conversation.LiveSession, str]] = []

    async def handler(
        session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        handled.append((session, chat_log.conversation_id))
        chat_log.async_trace({"model": "test"})

    mock_live_agent.live_session_handler = handler
    session = _session(Mock())
    now = dt_util.utcnow()

    with (
        patch("homeassistant.util.dt.utcnow", return_value=now),
        patch.object(
            agent_manager,
            "async_conversation_trace",
            wraps=agent_manager.async_conversation_trace,
        ) as mock_trace,
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
    ):
        session.conversation_id = session_of_chat.conversation_id
        await conversation.async_converse_live(hass, session)

    assert handled == [(session, session_of_chat.conversation_id)]
    state = hass.states.get(LIVE_AGENT_ID)
    assert state
    assert state.state == now.isoformat()
    assert state.context is session.context
    mock_trace.assert_called_once_with()


@pytest.mark.usefixtures("init_live_agent")
async def test_converse_live_new_chat_log(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> None:
    """Test a session does not get the prompt and the tools of an earlier one."""
    session = _session(Mock())
    chat_logs: list[conversation.ChatLog] = []

    async def handler(
        session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        assert chat_log.extra_system_prompt is None
        assert chat_log.llm_api is None
        chat_logs.append(chat_log)

    mock_live_agent.live_session_handler = handler

    with (
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
        conversation.async_get_chat_log(hass, session_of_chat) as chat_log,
    ):
        chat_log.extra_system_prompt = "Earlier prompt"
        chat_log.llm_api = Mock(spec=llm.APIInstance)
        session.conversation_id = session_of_chat.conversation_id
        await conversation.async_converse_live(hass, session)

    assert chat_logs == [chat_log]


@pytest.mark.usefixtures("init_live_agent")
@pytest.mark.parametrize(
    "agent_id", ["conversation.not_there", conversation.HOME_ASSISTANT_AGENT]
)
async def test_converse_live_not_supported(hass: HomeAssistant, agent_id: str) -> None:
    """Test a session with an entity that is not there or has no live sessions."""
    with pytest.raises(ValueError, match="does not support live sessions"):
        await conversation.async_converse_live(
            hass, _session(Mock(), agent_id=agent_id)
        )


@pytest.mark.usefixtures("init_live_agent")
async def test_converse_no_text(hass: HomeAssistant) -> None:
    """Test an entity that takes no text refuses text."""
    agent_info = conversation.async_get_agent_info(hass, LIVE_AGENT_ID)
    assert agent_info is not None
    assert agent_info.supports_live
    assert not agent_info.supports_text

    with pytest.raises(ServiceValidationError) as exc_info:
        await conversation.async_converse(
            hass, "Hello", None, Context(), agent_id=LIVE_AGENT_ID
        )
    assert exc_info.value.translation_domain == "conversation"
    assert exc_info.value.translation_key == "text_not_supported"
    assert exc_info.value.translation_placeholders == {"entity_id": LIVE_AGENT_ID}
