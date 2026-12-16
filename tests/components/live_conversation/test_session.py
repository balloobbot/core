"""Test the LLM API of a live session."""

from collections.abc import AsyncGenerator
from unittest.mock import Mock

import probatio

from homeassistant.components import live_conversation, tts
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm


async def _audio() -> AsyncGenerator[bytes]:
    yield b""


def _session(
    audio_output: live_conversation.LiveAudioOutput, llm_api: llm.API | None = None
) -> live_conversation.LiveSession:
    """Return a live session."""
    return live_conversation.LiveSession(
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id="live_conversation.test",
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
    assert [tool.name for tool in instance.tools] == ["hang_up"]
    assert "live voice call" in instance.api_prompt

    result = await instance.async_call_tool(
        llm.ToolInput(tool_name="hang_up", tool_args={})
    )
    assert result.data == {"success": True}
    audio_output.async_hang_up.assert_called_once_with()


async def test_llm_api_of_caller(hass: HomeAssistant) -> None:
    """Test a caller gives its own tools next to the tool to hang up."""

    class SnapshotTool(llm.Tool):
        name = "snapshot"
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
        api_prompt=live_conversation.LIVE_SESSION_PROMPT,
        tools=[live_conversation.LiveHangUpTool(audio_output), SnapshotTool()],
    )
    session = _session(audio_output, caller_api)

    assert session.get_llm_api(hass) is caller_api
    instance = await caller_api.async_get_api_instance(session.as_llm_context("test"))
    assert [tool.name for tool in instance.tools] == ["hang_up", "snapshot"]
