"""Test the Live conversation integration."""

from collections.abc import AsyncGenerator
from unittest.mock import Mock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from homeassistant.components import conversation, live_conversation, tts
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.helpers import chat_session, llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .common import LIVE_AGENT_ID, MockLiveConversationEntity, async_setup_live_agent


async def _audio() -> AsyncGenerator[bytes]:
    yield b""


def _session(
    conversation_id: str | None = None, agent_id: str = LIVE_AGENT_ID
) -> live_conversation.LiveSession:
    """Return a live session."""
    return live_conversation.LiveSession(
        context=Context(),
        conversation_id=conversation_id,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=agent_id,
        input_format=tts.PcmFormat(sample_rate=16000, sample_width=2, channels=1),
        audio_input=_audio(),
        audio_output=Mock(),
    )


@pytest.mark.usefixtures("init_live_agent")
async def test_converse(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> None:
    """Test the entity holds a session with a chat log, and its state is the time."""
    state = hass.states.get(LIVE_AGENT_ID)
    assert state
    assert state.state == STATE_UNKNOWN

    handled: list[tuple[live_conversation.LiveSession, str]] = []

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        handled.append((session, chat_log.conversation_id))
        chat_log.async_trace({"model": "test"})

    mock_live_agent.live_session_handler = handler
    session = _session()
    now = dt_util.utcnow()

    with (
        patch("homeassistant.util.dt.utcnow", return_value=now),
        patch(
            "homeassistant.components.live_conversation.async_conversation_trace",
            wraps=live_conversation.async_conversation_trace,
        ) as mock_trace,
        chat_session.async_get_chat_session(
            hass, context=session.context
        ) as session_of_chat,
    ):
        session.conversation_id = session_of_chat.conversation_id
        await live_conversation.async_converse(hass, session)

    assert handled == [(session, session_of_chat.conversation_id)]
    state = hass.states.get(LIVE_AGENT_ID)
    assert state
    assert state.state == now.isoformat()
    assert state.context is session.context
    mock_trace.assert_called_once_with()


@pytest.mark.usefixtures("init_live_agent")
async def test_converse_new_chat_log(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> None:
    """Test a session does not get the prompt and the tools of an earlier one."""
    session = _session()
    chat_logs: list[conversation.ChatLog] = []

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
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
        await live_conversation.async_converse(hass, session)

    assert chat_logs == [chat_log]


@pytest.mark.usefixtures("init_live_agent")
async def test_converse_entity_not_found(hass: HomeAssistant) -> None:
    """Test a session with an entity that does not exist."""
    with pytest.raises(ValueError, match="live_conversation.not_there not found"):
        await live_conversation.async_converse(
            hass, _session(agent_id="live_conversation.not_there")
        )


async def test_restore_state(
    hass: HomeAssistant, mock_live_agent: MockLiveConversationEntity
) -> None:
    """Test the entity restores the time of its last session."""
    timestamp = "2023-01-01T23:59:59+00:00"
    mock_restore_cache(hass, (State(LIVE_AGENT_ID, timestamp),))

    assert await async_setup_component(hass, "homeassistant", {})
    await async_setup_live_agent(hass, mock_live_agent)

    state = hass.states.get(LIVE_AGENT_ID)
    assert state
    assert state.state == timestamp


async def test_unload_entry(
    hass: HomeAssistant, init_live_agent: MockConfigEntry
) -> None:
    """Test unloading the config entry removes the entity."""
    assert await hass.config_entries.async_unload(init_live_agent.entry_id)
    await hass.async_block_till_done()

    assert init_live_agent.state is ConfigEntryState.NOT_LOADED
    state = hass.states.get(LIVE_AGENT_ID)
    assert state is None or state.attributes.get("restored")
