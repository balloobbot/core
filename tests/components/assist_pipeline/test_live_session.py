"""Test live sessions in Assist pipelines."""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.typing import ClientSessionGenerator, WebSocketGenerator

from homeassistant.components import (
    assist_pipeline,
    conversation,
    live_conversation,
    stt,
    tts,
)
from homeassistant.components.assist_pipeline import PipelineEventType
from homeassistant.components.assist_pipeline.live_session import _LISTENING_MESSAGE
from homeassistant.components.assist_pipeline.pipeline import (
    async_get_conversation_entity_pipelines,
    async_get_live_conversation_entity_pipelines,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

from .conftest import AUDIO_AGENT_ID, make_10ms_chunk

from tests.components.live_conversation.common import (
    LIVE_AGENT_ID,
    MockLiveConversationEntity,
)

OUTPUT_FORMAT = tts.PcmFormat(sample_rate=16000, sample_width=2, channels=1)


def _stt_metadata() -> stt.SpeechMetadata:
    """Return the metadata of spoken audio from a satellite."""
    return stt.SpeechMetadata(
        language="",
        format=stt.AudioFormats.WAV,
        codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16,
        sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )


@pytest.fixture
def live_agent(
    mock_live_agent: MockLiveConversationEntity, init_live_agent: ConfigEntry
) -> MockLiveConversationEntity:
    """Return a live conversation entity."""
    return mock_live_agent


async def _async_run_live(
    hass: HomeAssistant,
    audio: AsyncGenerator[bytes],
    events: list[assist_pipeline.PipelineEvent],
    live_start_message: str | None = None,
    **kwargs: Any,
) -> bytes:
    """Hold a live session and return the audio that a satellite hears."""
    heard = bytearray()

    async def listen(token: str) -> None:
        stream = assist_pipeline.async_get_live_audio_stream(hass, token)
        assert stream is not None
        async for chunk in stream.async_stream_result():
            heard.extend(chunk)

    listener: asyncio.Task[None] | None = None

    def on_event(event: assist_pipeline.PipelineEvent) -> None:
        nonlocal listener
        events.append(event)
        if event.type is PipelineEventType.RUN_START and event.data:
            assert event.data["live"] is True
            listener = hass.async_create_task(listen(event.data["tts_output"]["token"]))

    await assist_pipeline.async_pipeline_from_audio_stream(
        hass,
        context=Context(),
        event_callback=on_event,
        stt_metadata=_stt_metadata(),
        stt_stream=audio,
        pipeline_id=LIVE_AGENT_ID,
        tts_audio_output="wav",
        live=True,
        live_start_message=live_start_message,
        **kwargs,
    )
    if listener is not None:
        async with asyncio.timeout(5):
            await listener
    # Without the WAV header
    return bytes(heard[44:])


async def test_live_session_hang_up(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test a live session that the live conversation entity ends."""
    speech = b"\x01\x02" * 1600  # 100 ms
    received: list[bytes] = []
    tools: list[str] = []
    session_api_ids: list[str] = []
    more_audio = asyncio.Event()

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")
        yield make_10ms_chunk(b"part2")
        # The satellite keeps sending audio until the session ends
        await more_audio.wait()
        yield make_10ms_chunk(b"part3")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        # The pipeline gives no API. The session then has one to hang up.
        assert session.llm_api is None
        llm_api = session.get_llm_api(hass)
        session_api_ids.append(llm_api.id)
        await chat_log.async_provide_llm_data(
            session.as_llm_context("test"), [llm_api], None, None
        )
        assert chat_log.llm_api is not None
        tools.extend(tool.name for tool in chat_log.llm_api.tools)
        assert "live voice call" in chat_log.content[0].content

        session.audio_output.async_start(OUTPUT_FORMAT)
        stream = aiter(session.audio_input)
        received.append(await anext(stream))
        received.append(await anext(stream))

        chat_log.async_add_user_content(conversation.UserContent(content="bye"))
        session.audio_output.async_write(speech)

        result = await chat_log.llm_api.async_call_tool(
            llm.ToolInput(tool_name="hang_up", tool_args={})
        )
        assert result.data == {"success": True}
        more_audio.set()
        # The input ends after the entity hangs up
        received.extend([chunk async for chunk in stream])

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    heard = await _async_run_live(hass, audio(), events)

    assert received == [make_10ms_chunk(b"part1"), make_10ms_chunk(b"part2")]
    assert tools == ["hang_up"]
    assert session_api_ids[0].startswith("live_session_")
    # The speech, at real time between silence
    assert speech in heard
    assert not heard.replace(speech, b"").strip(b"\0")

    assert [event.type for event in events] == [
        PipelineEventType.RUN_START,
        PipelineEventType.CHAT_LOG_DELTA,
        PipelineEventType.RUN_END,
    ]
    assert events[1].data is not None
    assert events[1].data["delta"]["content"] == "bye"
    assert events[-1].data == {"reason": "hang_up"}


async def test_live_session_hang_up_without_tool(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test a live session that the live conversation entity ends without a model."""
    speech = b"\x01\x02" * 1600  # 100 ms
    more_audio = asyncio.Event()

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")
        await more_audio.wait()
        yield make_10ms_chunk(b"part2")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        session.audio_output.async_start(OUTPUT_FORMAT)
        stream = aiter(session.audio_input)
        await anext(stream)
        session.audio_output.async_write(speech)
        assert not session.audio_output.hung_up
        session.audio_output.async_hang_up()
        assert session.audio_output.hung_up
        more_audio.set()
        assert [chunk async for chunk in stream] == []

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    heard = await _async_run_live(hass, audio(), events)

    # The queued speech still plays
    assert speech in heard
    assert events[-1].data == {"reason": "hang_up"}


async def test_live_session_input_closed(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test a live session that ends when the audio of the user ends."""
    received: list[bytes] = []

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        received.extend([chunk async for chunk in session.audio_input])

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    heard = await _async_run_live(hass, audio(), events)

    assert received == [make_10ms_chunk(b"part1")]
    assert heard == b""
    assert events[-1].type is PipelineEventType.RUN_END
    assert events[-1].data == {"reason": "closed"}


async def test_live_session_clear_output(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test queued speech is dropped when the user interrupts."""
    speech = b"\x01\x02" * 16000  # 1 second
    dropped = 0

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        nonlocal dropped
        session.audio_output.async_start(OUTPUT_FORMAT)
        session.audio_output.async_write(speech)
        await asyncio.sleep(0.2)
        dropped = session.audio_output.async_clear()

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    heard = await _async_run_live(hass, audio(), events)

    # About 200 ms and the speech that was sent ahead, not the full second
    assert 0 < heard.count(b"\x01\x02") < 16000 // 2
    # The rest of the second
    assert len(speech) // 2 < dropped < len(speech)


async def test_live_session_user_closes(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test the queued speech is dropped when the user closes the session."""
    speech = b"\x01\x02" * 32000  # 2 seconds
    chat_logs: list[conversation.ChatLog] = []
    cancelled = False

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        nonlocal cancelled
        chat_logs.append(chat_log)
        session.audio_output.async_start(OUTPUT_FORMAT)
        session.audio_output.async_write(speech)
        assert [chunk async for chunk in session.audio_input] == [
            make_10ms_chunk(b"part1")
        ]
        # Speech after the end is ignored
        session.audio_output.async_write(speech)
        try:
            # The entity does not return
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled = True
            raise

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    with patch.object(live_conversation, "LIVE_SESSION_CLOSE_TIMEOUT", 0.1):
        async with asyncio.timeout(1):
            heard = await _async_run_live(hass, audio(), events)

    assert cancelled
    assert heard.count(b"\x01\x02") < 16000 // 2
    assert events[-1].data == {"reason": "closed"}
    assert "Error" not in str(chat_logs[0].content)


SILENCE_MESSAGE = (
    "Nobody spoke for 7 seconds. Ask if the user is still there, or say goodbye "
    "and end the call."
)


@pytest.mark.parametrize(
    ("single_command", "speech_chunks", "expected_messages", "expected_chunks"),
    [
        # System message after 5 chunks of silence, end after 5 more
        (False, (), [SILENCE_MESSAGE], 10),
        # The user speaks after the system message: a new system message comes first
        (False, (5, 6), [SILENCE_MESSAGE, SILENCE_MESSAGE], 17),
        # Speech that is too short does not end the silence
        (False, (5,), [SILENCE_MESSAGE], 11),
        # The listening message comes after 2 chunks of silence at the start
        (True, (), [_LISTENING_MESSAGE], 7),
        # Short sounds that are far apart do not end the silence
        (False, (5, 8), [SILENCE_MESSAGE], 12),
        # The user answers the listening message. No question comes after it.
        (True, (2, 3), [_LISTENING_MESSAGE], 14),
        # No listening message after the user spoke
        (True, (0, 1), [], 12),
        # A short sound delays the listening message
        (True, (1,), [_LISTENING_MESSAGE], 9),
        # No listening message while the user starts to speak
        (True, (1, 3, 4), [], 15),
    ],
)
async def test_live_session_silence(
    hass: HomeAssistant,
    live_agent: MockLiveConversationEntity,
    single_command: bool,
    speech_chunks: tuple[int, ...],
    expected_messages: list[str],
    expected_chunks: int,
) -> None:
    """Test the entity gets a system message after silence, and then the session ends."""
    messages: list[str] = []
    chunks = 0

    async def audio() -> AsyncGenerator[bytes]:
        while True:
            yield make_10ms_chunk(b"")
            await asyncio.sleep(0)

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        nonlocal chunks
        assert session.system_messages is not None

        async def read_system_messages() -> None:
            messages.extend([message async for message in session.system_messages])

        reader = hass.async_create_task(read_system_messages())
        async for _ in session.audio_input:
            chunks += 1
        # The system messages end with the audio of the user
        await reader
        assert not session.audio_output.hung_up

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []
    scored = 0

    def score(audio: bytes) -> float:
        nonlocal scored
        scored += 1
        return 1.0 if scored - 1 in speech_chunks else 0.0

    with (
        patch(
            "homeassistant.components.assist_pipeline.audio_enhancer.MicroVad"
        ) as mock_micro_vad,
        patch.multiple(
            "homeassistant.components.assist_pipeline.live_session",
            _LISTENING_MESSAGE_SECONDS=0.02,
            _SILENCE_MESSAGE_SECONDS=0.05,
            _SILENCE_CLOSE_SECONDS=0.05,
            _SPEECH_SECONDS=0.02,
            _SPEECH_GAP_SECONDS=0.02,
        ),
    ):
        mock_micro_vad.return_value.Process10ms.side_effect = score
        async with asyncio.timeout(5):
            await _async_run_live(
                hass, audio(), events, live_single_command=single_command
            )

    assert messages == expected_messages
    assert chunks == expected_chunks
    assert events[-1].data == {"reason": "silence"}


@pytest.mark.parametrize(
    ("speech_chunks", "expected_content"), [((), []), ((3, 4), ["Hm?"])]
)
async def test_live_session_listening_answer_not_kept(
    hass: HomeAssistant,
    live_agent: MockLiveConversationEntity,
    speech_chunks: tuple[int, ...],
    expected_content: list[str],
) -> None:
    """Test the answer to the listening message is kept only when the user spoke."""
    seen: list[list[str | None]] = []

    async def audio() -> AsyncGenerator[bytes]:
        while True:
            yield make_10ms_chunk(b"")
            await asyncio.sleep(0)

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        assert session.system_messages is not None
        seen.append([content.content for content in chat_log.content[1:]])

        async def answer_system_messages() -> None:
            async for _ in session.system_messages:
                chat_log.async_add_assistant_content_without_tools(
                    conversation.AssistantContent(agent_id=LIVE_AGENT_ID, content="Hm?")
                )

        answers = hass.async_create_task(answer_system_messages())
        async for _ in session.audio_input:
            pass
        await answers

    live_agent.live_session_handler = handler
    scored = 0

    def score(audio: bytes) -> float:
        nonlocal scored
        scored += 1
        return 1.0 if scored - 1 in speech_chunks else 0.0

    with (
        patch(
            "homeassistant.components.assist_pipeline.audio_enhancer.MicroVad"
        ) as mock_micro_vad,
        patch.multiple(
            "homeassistant.components.assist_pipeline.live_session",
            _LISTENING_MESSAGE_SECONDS=0.02,
            _SILENCE_MESSAGE_SECONDS=0.05,
            _SILENCE_CLOSE_SECONDS=0.05,
            _SPEECH_SECONDS=0.02,
            _SPEECH_GAP_SECONDS=0.02,
        ),
    ):
        mock_micro_vad.return_value.Process10ms.side_effect = score
        for _ in range(2):
            async with asyncio.timeout(5):
                await _async_run_live(
                    hass,
                    audio(),
                    [],
                    live_single_command=True,
                    conversation_id="test-conversation",
                )
            # The second session has no speech of the user
            speech_chunks = ()

    assert seen == [[], expected_content]


@pytest.mark.parametrize(
    ("speech_chunks", "expected_chunks", "expected_hung_up", "expected_reason"),
    [
        # The input ends 3 chunks of silence after the hang up
        ((), 3, True, "hang_up"),
        # The user speaks after the hang up: the session goes on until the silence
        ((1, 2), 13, False, "silence"),
        # A short sound does not keep the session open
        ((1,), 4, True, "hang_up"),
    ],
)
async def test_live_session_follow_up_after_hang_up(
    hass: HomeAssistant,
    live_agent: MockLiveConversationEntity,
    speech_chunks: tuple[int, ...],
    expected_chunks: int,
    expected_hung_up: bool,
    expected_reason: str,
) -> None:
    """Test the user can still speak after a hang up in a session that shows that it listens."""
    chunks = 0
    hung_up: bool | None = None

    async def audio() -> AsyncGenerator[bytes]:
        while True:
            yield make_10ms_chunk(b"")
            await asyncio.sleep(0)

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        nonlocal chunks, hung_up
        session.audio_output.async_hang_up()
        async for _ in session.audio_input:
            chunks += 1
        hung_up = session.audio_output.hung_up

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []
    scored = 0

    def score(audio: bytes) -> float:
        nonlocal scored
        scored += 1
        return 1.0 if scored - 1 in speech_chunks else 0.0

    with (
        patch(
            "homeassistant.components.assist_pipeline.audio_enhancer.MicroVad"
        ) as mock_micro_vad,
        patch.multiple(
            "homeassistant.components.assist_pipeline.live_session",
            _FOLLOW_UP_SECONDS=0.03,
            _SILENCE_MESSAGE_SECONDS=0.05,
            _SILENCE_CLOSE_SECONDS=0.05,
            _SPEECH_SECONDS=0.02,
            _SPEECH_GAP_SECONDS=0.02,
        ),
    ):
        mock_micro_vad.return_value.Process10ms.side_effect = score
        async with asyncio.timeout(5):
            await _async_run_live(hass, audio(), events, live_single_command=True)

    assert chunks == expected_chunks
    assert hung_up is expected_hung_up
    assert events[-1].data == {"reason": expected_reason}


async def test_live_session_no_silence_while_entity_speaks(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test the time that the entity speaks is not silence."""
    messages: list[str] = []

    async def audio() -> AsyncGenerator[bytes]:
        for _ in range(30):
            yield make_10ms_chunk(b"")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        assert session.system_messages is not None
        session.audio_output.async_start(OUTPUT_FORMAT)
        # 2 seconds: it still plays when the audio of the user ends
        session.audio_output.async_write(b"\x01\x02" * 32000)
        async for _ in session.audio_input:
            pass
        messages.extend([message async for message in session.system_messages])

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    with patch.multiple(
        "homeassistant.components.assist_pipeline.live_session",
        _SILENCE_MESSAGE_SECONDS=0.05,
        _SILENCE_CLOSE_SECONDS=0.05,
    ):
        async with asyncio.timeout(5):
            await _async_run_live(hass, audio(), events)

    assert messages == []
    assert events[-1].data == {"reason": "closed"}


async def test_live_session_extra_system_prompt(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test the extra prompt of a session is not kept for the next session."""
    prompts: list[str] = []

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        await chat_log.async_provide_llm_data(
            session.as_llm_context("test"),
            [session.get_llm_api(hass)],
            None,
            session.extra_system_prompt,
        )
        prompts.append(chat_log.content[0].content)

    live_agent.live_session_handler = handler

    for extra_system_prompt in ("Hang up after one command.", None):

        async def audio() -> AsyncGenerator[bytes]:
            yield make_10ms_chunk(b"part1")

        await _async_run_live(
            hass,
            audio(),
            [],
            conversation_id="mock-conversation-id",
            conversation_extra_system_prompt=extra_system_prompt,
        )

    assert "Hang up after one command." in prompts[0]
    assert "Hang up after one command." not in prompts[1]
    assert "live voice call" in prompts[1]


async def test_live_session_error(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test a live session in which the live conversation entity fails."""

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        raise HomeAssistantError("Boom")

    live_agent.live_session_handler = handler
    events: list[assist_pipeline.PipelineEvent] = []

    await _async_run_live(hass, audio(), events)

    assert [event.type for event in events] == [
        PipelineEventType.RUN_START,
        PipelineEventType.ERROR,
        PipelineEventType.RUN_END,
    ]
    assert events[1].data is not None
    assert events[1].data["code"] == "intent-failed"
    assert events[-1].data == {"reason": "error"}


@pytest.mark.parametrize("pipeline_id", [AUDIO_AGENT_ID, None])
@pytest.mark.usefixtures("init_audio_agent")
async def test_live_session_not_supported(
    hass: HomeAssistant, pipeline_id: str | None
) -> None:
    """Test a live run with a pipeline that is not of a live conversation entity."""

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    events: list[assist_pipeline.PipelineEvent] = []
    await assist_pipeline.async_pipeline_from_audio_stream(
        hass,
        context=Context(),
        event_callback=events.append,
        stt_metadata=_stt_metadata(),
        stt_stream=audio(),
        pipeline_id=pipeline_id,
        tts_audio_output="wav",
        live=True,
    )

    assert [event.type for event in events] == [
        PipelineEventType.RUN_START,
        PipelineEventType.ERROR,
        PipelineEventType.RUN_END,
    ]
    assert events[1].data == {
        "code": "validation-error",
        "message": "the pipeline does not support live sessions",
    }


async def test_live_session_start_message(
    hass: HomeAssistant, live_agent: MockLiveConversationEntity
) -> None:
    """Test that the live conversation entity gets the message to say first."""
    start_messages: list[str | None] = []

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        start_messages.append(session.start_message)
        async for _chunk in session.audio_input:
            pass

    live_agent.live_session_handler = handler
    await _async_run_live(hass, audio(), [], live_start_message="Is the door open?")

    assert start_messages == ["Is the door open?"]


@pytest.mark.parametrize(
    ("start_stage", "end_stage"),
    [
        (assist_pipeline.PipelineStage.STT, assist_pipeline.PipelineStage.TTS),
        # The run for the answer to a question of a satellite
        (assist_pipeline.PipelineStage.STT, assist_pipeline.PipelineStage.STT),
        (assist_pipeline.PipelineStage.WAKE_WORD, assist_pipeline.PipelineStage.TTS),
    ],
)
@pytest.mark.usefixtures("live_agent")
async def test_voice_run_live_session_required(
    hass: HomeAssistant,
    start_stage: assist_pipeline.PipelineStage,
    end_stage: assist_pipeline.PipelineStage,
) -> None:
    """Test a voice run that is not live with a live conversation entity."""

    async def audio() -> AsyncGenerator[bytes]:
        yield make_10ms_chunk(b"part1")

    events: list[assist_pipeline.PipelineEvent] = []
    await assist_pipeline.async_pipeline_from_audio_stream(
        hass,
        context=Context(),
        event_callback=events.append,
        stt_metadata=_stt_metadata(),
        stt_stream=audio(),
        pipeline_id=LIVE_AGENT_ID,
        tts_audio_output="wav",
        start_stage=start_stage,
        end_stage=end_stage,
    )

    # No stage started
    assert [event.type for event in events] == [
        PipelineEventType.RUN_START,
        PipelineEventType.ERROR,
        PipelineEventType.RUN_END,
    ]
    assert events[1].data == {
        "code": "live-session-required",
        "message": "the pipeline only supports live sessions",
    }


@pytest.mark.usefixtures("live_agent")
async def test_text_run_live_session_required(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """Test a text run with a live conversation entity."""
    client = await hass_ws_client(hass)

    await client.send_json_auto_id(
        {
            "type": "assist_pipeline/run",
            "start_stage": "intent",
            "end_stage": "intent",
            "input": {"text": "Hello"},
            "pipeline": LIVE_AGENT_ID,
        }
    )
    msg = await client.receive_json()

    assert not msg["success"]
    assert msg["error"] == {
        "code": "live-session-required",
        "message": "the pipeline only supports live sessions",
    }


@pytest.mark.usefixtures("init_audio_agent", "live_agent")
async def test_pipeline_supports_live(hass: HomeAssistant) -> None:
    """Test that only the pipeline of a live conversation entity supports live."""
    stored_pipeline = assist_pipeline.async_get_pipeline(hass)

    assert assist_pipeline.async_pipeline_supports_live(hass, LIVE_AGENT_ID)

    # A conversation entity that hears and speaks itself takes voice commands
    assert not assist_pipeline.async_pipeline_supports_live(hass, AUDIO_AGENT_ID)
    # A stored pipeline does not, also when it names the same entity
    await assist_pipeline.async_update_pipeline(
        hass,
        stored_pipeline,
        conversation_engine=LIVE_AGENT_ID,
        stt_engine=None,
        tts_engine=None,
    )
    assert not assist_pipeline.async_pipeline_supports_live(hass, stored_pipeline.id)
    # The preferred pipeline is the stored pipeline
    assert not assist_pipeline.async_pipeline_supports_live(hass, None)
    assert not assist_pipeline.async_pipeline_supports_live(
        hass, "live_conversation.not_there"
    )


@pytest.mark.usefixtures("init_audio_agent", "live_agent")
async def test_pipeline_of_live_conversation_entity(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """Test that a live conversation entity has a pipeline."""
    pipelines = async_get_live_conversation_entity_pipelines(hass)

    assert [pipeline.id for pipeline in pipelines] == [LIVE_AGENT_ID]
    assert pipelines[0] == assist_pipeline.async_get_pipeline(hass, LIVE_AGENT_ID)
    assert pipelines[0].name == "Live Agent"
    assert pipelines[0].conversation_engine == LIVE_AGENT_ID
    assert pipelines[0].stt_engine is None
    assert pipelines[0].tts_engine is None
    # It is not a conversation entity that takes voice commands
    assert [
        pipeline.id for pipeline in async_get_conversation_entity_pipelines(hass)
    ] == [AUDIO_AGENT_ID]

    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "assist_pipeline/pipeline/get", "pipeline_id": LIVE_AGENT_ID}
    )
    msg = await client.receive_json()
    assert msg["success"]
    assert msg["result"]["id"] == LIVE_AGENT_ID

    await client.send_json_auto_id({"type": "assist_pipeline/pipeline/list"})
    msg = await client.receive_json()
    assert [pipeline["id"] for pipeline in msg["result"]["pipelines"][1:]] == [
        AUDIO_AGENT_ID,
        LIVE_AGENT_ID,
    ]
    assert msg["result"]["live_pipelines"] == [LIVE_AGENT_ID]


@pytest.mark.usefixtures("init_components")
async def test_pipeline_of_missing_live_conversation_entity(
    hass: HomeAssistant,
) -> None:
    """Test that a live conversation entity that does not exist has no pipeline."""
    with pytest.raises(assist_pipeline.PipelineNotFound):
        assist_pipeline.async_get_pipeline(hass, "live_conversation.not_there")


async def test_live_session_websocket(
    hass: HomeAssistant,
    hass_ws_client: WebSocketGenerator,
    hass_client: ClientSessionGenerator,
    live_agent: MockLiveConversationEntity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a live session of a WebSocket client, like a phone app."""
    speech = b"\x01\x02" * 1600  # 100 ms
    start_messages: list[str | None] = []

    async def handler(
        session: live_conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        start_messages.append(session.start_message)
        session.audio_output.async_start(OUTPUT_FORMAT)
        stream = aiter(session.audio_input)
        assert await anext(stream) == make_10ms_chunk(b"part1")
        session.audio_output.async_write(speech)
        session.audio_output.async_hang_up()
        assert [chunk async for chunk in stream] == []

    live_agent.live_session_handler = handler
    client = await hass_ws_client(hass)

    await client.send_json_auto_id({"type": "assist_pipeline/pipeline/list"})
    msg = await client.receive_json()
    assert msg["result"]["live_pipelines"] == [LIVE_AGENT_ID]

    await client.send_json_auto_id(
        {
            "type": "assist_pipeline/run",
            "start_stage": "stt",
            "end_stage": "tts",
            "input": {"sample_rate": 16000},
            "pipeline": LIVE_AGENT_ID,
            "live": True,
            "live_start_message": "Hello",
        }
    )
    msg = await client.receive_json()
    assert msg["success"]

    msg = await client.receive_json()
    assert msg["event"]["type"] == "run-start"
    data = msg["event"]["data"]
    assert data["live"] is True
    handler_id = data["runner_data"]["stt_binary_handler_id"]
    # A live session has no fixed length
    assert data["runner_data"]["timeout"] is None

    http_client = await hass_client()
    response = await http_client.get(data["tts_output"]["url"])
    await client.send_bytes(bytes([handler_id]) + make_10ms_chunk(b"part1"))

    # A WAV stream, without the header
    assert speech in (await response.read())[44:]

    msg = await client.receive_json()
    assert msg["event"]["type"] == "run-end"
    assert msg["event"]["data"] == {"reason": "hang_up"}
    assert start_messages == ["Hello"]

    # Audio that was sent before the client saw the end is not an error
    await client.send_bytes(bytes([handler_id]) + make_10ms_chunk(b"late"))
    await client.send_json_auto_id({"type": "ping"})
    assert (await client.receive_json())["type"] == "pong"
    assert "non-existing handler" not in caplog.text
