"""Test the ElevenLabs text-to-speech config flow."""

from unittest.mock import AsyncMock, Mock

from elevenlabs.core import ApiError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.elevenlabs.agent import (
    AGENT_CONVERSATION_CONFIG,
    AGENT_PLATFORM_SETTINGS,
)
from homeassistant.components.elevenlabs.const import (
    CONF_AGENT_ID,
    CONF_CONFIGURE_VOICE,
    CONF_LLM,
    CONF_SIMILARITY,
    CONF_STABILITY,
    CONF_STT_AUTO_LANGUAGE,
    CONF_STT_KEYTERMS,
    CONF_STT_MODEL,
    CONF_STYLE,
    CONF_USE_SPEAKER_BOOST,
    CONF_VOICE,
    DEFAULT_LLM,
    DEFAULT_SIMILARITY,
    DEFAULT_STABILITY,
    DEFAULT_STT_MODEL,
    DEFAULT_STYLE,
    DEFAULT_TTS_MODEL,
    DEFAULT_USE_SPEAKER_BOOST,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_USER, ConfigSubentryData
from homeassistant.const import (
    CONF_API_KEY,
    CONF_LLM_HASS_API,
    CONF_MODEL,
    CONF_NAME,
    CONF_PROMPT,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import llm


async def test_user_step(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    mock_async_client: AsyncMock,
) -> None:
    """Test user step create entry result."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert not result["errors"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ElevenLabs"
    assert result["data"] == {
        "api_key": "api_key",
    }
    assert result["options"] == {
        CONF_MODEL: DEFAULT_TTS_MODEL,
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: DEFAULT_STT_MODEL,
        CONF_STT_AUTO_LANGUAGE: False,
    }

    mock_setup_entry.assert_called_once()


@pytest.mark.parametrize(
    ("client_fixture", "error"),
    [
        pytest.param(
            "mock_async_client_api_error", "invalid_api_key", id="invalid_api_key"
        ),
        pytest.param(
            "mock_async_client_api_key_id_error",
            "api_key_id_used",
            id="api_key_id_used",
        ),
        pytest.param(
            "mock_async_client_invalid_key_code_error",
            "invalid_api_key",
            id="invalid_api_key_code",
        ),
        pytest.param(
            "mock_async_client_missing_permissions_error",
            "missing_permissions",
            id="missing_permissions",
        ),
        pytest.param(
            "mock_async_client_connect_error", "cannot_connect", id="cannot_connect"
        ),
    ],
)
async def test_user_step_errors(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    request: pytest.FixtureRequest,
    client_fixture: str,
    error: str,
) -> None:
    """Test user step errors and recovery."""
    request.getfixturevalue(client_fixture)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert not result["errors"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    mock_setup_entry.assert_not_called()

    # Use a working client
    request.getfixturevalue("mock_async_client")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ElevenLabs"
    assert result["data"] == {
        "api_key": "api_key",
    }
    assert result["options"] == {
        CONF_MODEL: DEFAULT_TTS_MODEL,
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: DEFAULT_STT_MODEL,
        CONF_STT_AUTO_LANGUAGE: False,
    }

    mock_setup_entry.assert_called_once()


async def test_voices_error(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    mock_async_client_voices_error: AsyncMock,
    request: pytest.FixtureRequest,
) -> None:
    """Test user step with invalid api key."""

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert not result["errors"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}

    mock_setup_entry.assert_not_called()

    # Use a working client
    request.getfixturevalue("mock_async_client")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ElevenLabs"
    assert result["data"] == {
        "api_key": "api_key",
    }
    assert result["options"] == {
        CONF_MODEL: DEFAULT_TTS_MODEL,
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: DEFAULT_STT_MODEL,
        CONF_STT_AUTO_LANGUAGE: False,
    }

    mock_setup_entry.assert_called_once()


async def test_models_error(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    mock_async_client_models_error: AsyncMock,
    request: pytest.FixtureRequest,
) -> None:
    """Test user step with invalid api key."""

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert not result["errors"]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}

    mock_setup_entry.assert_not_called()

    # Use a working client
    request.getfixturevalue("mock_async_client")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_API_KEY: "api_key",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ElevenLabs"
    assert result["data"] == {
        "api_key": "api_key",
    }
    assert result["options"] == {
        CONF_MODEL: DEFAULT_TTS_MODEL,
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: DEFAULT_STT_MODEL,
        CONF_STT_AUTO_LANGUAGE: False,
    }

    mock_setup_entry.assert_called_once()


async def test_options_flow_init(
    hass: HomeAssistant,
    mock_setup_entry: AsyncMock,
    mock_async_client: AsyncMock,
    mock_entry: MockConfigEntry,
) -> None:
    """Test options flow init."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MODEL: "model1",
            CONF_VOICE: "voice1",
            CONF_STT_MODEL: "scribe_v1_experimental",
            CONF_STT_AUTO_LANGUAGE: True,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options == {
        CONF_MODEL: "model1",
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: "scribe_v1_experimental",
        CONF_STT_AUTO_LANGUAGE: True,
        CONF_STT_KEYTERMS: [],
    }

    mock_setup_entry.assert_called_once()


@pytest.mark.usefixtures("mock_setup_entry")
async def test_options_flow_voice_settings_default(
    hass: HomeAssistant, mock_async_client: AsyncMock, mock_entry: MockConfigEntry
) -> None:
    """Test options flow voice settings."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MODEL: "model1",
            CONF_VOICE: "voice1",
            CONF_STT_MODEL: "scribe_v1_experimental",
            CONF_STT_AUTO_LANGUAGE: False,
            CONF_CONFIGURE_VOICE: True,
        },
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "voice_settings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options == {
        CONF_MODEL: "model1",
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: "scribe_v1_experimental",
        CONF_STT_AUTO_LANGUAGE: False,
        CONF_STT_KEYTERMS: [],
        CONF_SIMILARITY: DEFAULT_SIMILARITY,
        CONF_STABILITY: DEFAULT_STABILITY,
        CONF_STYLE: DEFAULT_STYLE,
        CONF_USE_SPEAKER_BOOST: DEFAULT_USE_SPEAKER_BOOST,
    }


@pytest.mark.usefixtures("mock_setup_entry", "mock_async_client")
async def test_options_flow_keeps_voice_settings(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test the options flow keeps the voice settings when they are not configured."""
    mock_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_entry,
        options={
            **mock_entry.options,
            CONF_STABILITY: 0.2,
            CONF_SIMILARITY: 0.9,
            CONF_STYLE: 0.3,
            CONF_USE_SPEAKER_BOOST: False,
        },
    )
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MODEL: "model1",
            CONF_VOICE: "voice1",
            CONF_STT_MODEL: "scribe_v1_experimental",
            CONF_STT_AUTO_LANGUAGE: True,
            CONF_CONFIGURE_VOICE: False,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options == {
        CONF_MODEL: "model1",
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: "scribe_v1_experimental",
        CONF_STT_AUTO_LANGUAGE: True,
        CONF_STT_KEYTERMS: [],
        CONF_STABILITY: 0.2,
        CONF_SIMILARITY: 0.9,
        CONF_STYLE: 0.3,
        CONF_USE_SPEAKER_BOOST: False,
    }


@pytest.mark.usefixtures("mock_setup_entry", "mock_async_client")
async def test_options_flow_stt_keyterms(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test the options flow cleans and stores speech-to-text keyterms."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_MODEL: "model1",
            CONF_VOICE: "voice1",
            CONF_STT_MODEL: "scribe_v2",
            CONF_STT_AUTO_LANGUAGE: True,
            CONF_STT_KEYTERMS: ["  Orion ", "Wala  Kang Katulad", "", "Orion"],
            CONF_CONFIGURE_VOICE: True,
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "voice_settings"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options[CONF_STT_KEYTERMS] == ["Orion", "Wala Kang Katulad"]


@pytest.mark.parametrize(
    ("keyterms", "error"),
    [
        (["x" * 50], "invalid_keyterm"),
        (["one two three four five six"], "invalid_keyterm"),
        (["<Orion>"], "invalid_keyterm"),
        ([f"term {i}" for i in range(1001)], "too_many_keyterms"),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry", "mock_async_client")
async def test_options_flow_stt_keyterms_errors(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
    keyterms: list[str],
    error: str,
) -> None:
    """Test the options flow rejects keyterms the API does not accept."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    user_input = {
        CONF_MODEL: "model1",
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: "scribe_v2",
        CONF_STT_AUTO_LANGUAGE: True,
        CONF_CONFIGURE_VOICE: False,
    }
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**user_input, CONF_STT_KEYTERMS: keyterms}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {CONF_STT_KEYTERMS: error}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**user_input, CONF_STT_KEYTERMS: ["Orion"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options[CONF_STT_KEYTERMS] == ["Orion"]


@pytest.mark.parametrize("stt_model", ["scribe_v1", "scribe_v1_experimental"])
@pytest.mark.usefixtures("mock_setup_entry", "mock_async_client")
async def test_options_flow_stt_keyterms_old_model(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
    stt_model: str,
) -> None:
    """Test the options flow rejects keyterms with Scribe v1 models."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    user_input = {
        CONF_MODEL: "model1",
        CONF_VOICE: "voice1",
        CONF_STT_MODEL: stt_model,
        CONF_STT_AUTO_LANGUAGE: True,
        CONF_CONFIGURE_VOICE: False,
    }
    result = await hass.config_entries.options.async_init(mock_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**user_input, CONF_STT_KEYTERMS: ["Orion"]}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert result["errors"] == {CONF_STT_KEYTERMS: "keyterms_not_supported"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**user_input, CONF_STT_KEYTERMS: []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert mock_entry.options[CONF_STT_MODEL] == stt_model
    assert mock_entry.options[CONF_STT_KEYTERMS] == []


@pytest.mark.usefixtures("mock_setup_entry", "mock_async_client")
async def test_reauth_flow(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
) -> None:
    """Test reauthentication flow."""
    mock_entry.add_to_hass(hass)

    result = await mock_entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_API_KEY: "new_api_key"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_entry.data == {CONF_API_KEY: "new_api_key"}


@pytest.mark.parametrize(
    ("client_fixture", "error"),
    [
        pytest.param(
            "mock_async_client_api_error", "invalid_api_key", id="invalid_api_key"
        ),
        pytest.param(
            "mock_async_client_api_key_id_error",
            "api_key_id_used",
            id="api_key_id_used",
        ),
        pytest.param(
            "mock_async_client_invalid_key_code_error",
            "invalid_api_key",
            id="invalid_api_key_code",
        ),
        pytest.param(
            "mock_async_client_missing_permissions_error",
            "missing_permissions",
            id="missing_permissions",
        ),
        pytest.param("mock_async_client_voices_error", "unknown", id="unknown"),
        pytest.param(
            "mock_async_client_connect_error", "cannot_connect", id="cannot_connect"
        ),
    ],
)
@pytest.mark.usefixtures("mock_setup_entry")
async def test_reauth_flow_errors(
    hass: HomeAssistant,
    mock_entry: MockConfigEntry,
    request: pytest.FixtureRequest,
    client_fixture: str,
    error: str,
) -> None:
    """Test reauthentication flow errors and recovery."""
    mock_entry.add_to_hass(hass)
    request.getfixturevalue(client_fixture)

    result = await mock_entry.start_reauth_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_API_KEY: "new_api_key"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": error}

    request.getfixturevalue("mock_async_client")

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_API_KEY: "new_api_key"},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_entry.data == {CONF_API_KEY: "new_api_key"}


@pytest.fixture
def mock_agent_client(mock_async_client: AsyncMock) -> AsyncMock:
    """Return the ElevenLabs client, with the calls for an agent."""
    client = mock_async_client.return_value
    client.conversational_ai.agents.create.return_value = Mock(agent_id="agent_1")
    client.conversational_ai.llm.list.return_value = Mock(
        llms=[
            Mock(llm="gpt-5-mini", is_checkpoint=False),
            Mock(llm="gemini-3.5-flash", is_checkpoint=False),
            Mock(llm="gemini-3.5-flash-001", is_checkpoint=True),
        ]
    )
    return client


async def test_conversation_subentry(
    hass: HomeAssistant,
    mock_agent_client: AsyncMock,
    mock_entry: MockConfigEntry,
) -> None:
    """Test a new conversation entity creates an agent in the ElevenLabs account."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)

    result = await hass.config_entries.subentries.async_init(
        (mock_entry.entry_id, "conversation"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert not result["errors"]
    schema = result["data_schema"].schema
    suggested = {
        str(key): key.description["suggested_value"]
        for key in schema
        if key.description
    }
    # The voice of the text-to-speech entity is the suggestion
    assert suggested == {
        CONF_PROMPT: llm.DEFAULT_INSTRUCTIONS_PROMPT,
        CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
        CONF_VOICE: "voice1",
        CONF_LLM: DEFAULT_LLM,
    }
    # A checkpoint of a model is not offered
    assert schema[CONF_LLM].config["options"] == ["gemini-3.5-flash", "gpt-5-mini"]

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            CONF_NAME: "Phone",
            CONF_PROMPT: "Speak like a butler.",
            CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
            CONF_VOICE: "voice2",
            CONF_LLM: "gemini-3.5-flash",
        },
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Phone"
    assert result["data"] == {
        CONF_AGENT_ID: "agent_1",
        CONF_PROMPT: "Speak like a butler.",
        CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
        CONF_VOICE: "voice2",
        CONF_LLM: "gemini-3.5-flash",
    }

    create = mock_agent_client.conversational_ai.agents.create
    create.assert_awaited_once()
    assert create.await_args.kwargs["name"] == "Home Assistant: Phone"
    # A session gives the prompt, the tools and the voice. The agent must allow it
    assert (
        create.await_args.kwargs["conversation_config"].model_dump(exclude_unset=True)
        == AGENT_CONVERSATION_CONFIG
    )
    assert (
        create.await_args.kwargs["platform_settings"].model_dump(exclude_unset=True)
        == AGENT_PLATFORM_SETTINGS
    )

    # The entry was reloaded with the conversation entity
    assert len(hass.states.async_entity_ids("conversation")) == 1


async def test_conversation_subentry_create_error(
    hass: HomeAssistant,
    mock_agent_client: AsyncMock,
    mock_entry: MockConfigEntry,
) -> None:
    """Test the agent cannot be created, and the user tries again."""
    mock_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(mock_entry.entry_id)
    # The list of models is optional
    mock_agent_client.conversational_ai.llm.list.side_effect = ApiError(status_code=403)
    create = mock_agent_client.conversational_ai.agents.create
    create.side_effect = ApiError(status_code=403)

    result = await hass.config_entries.subentries.async_init(
        (mock_entry.entry_id, "conversation"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["data_schema"].schema[CONF_LLM].config["options"] == []

    user_input = {CONF_NAME: "Phone", CONF_VOICE: "voice2", CONF_LLM: "my-model"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], dict(user_input)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_create_agent"}
    assert not mock_entry.subentries

    create.side_effect = None
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], dict(user_input)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_AGENT_ID: "agent_1",
        CONF_VOICE: "voice2",
        CONF_LLM: "my-model",
    }


async def test_conversation_subentry_reconfigure(
    hass: HomeAssistant,
    mock_agent_client: AsyncMock,
) -> None:
    """Test the options of a conversation entity change and the agent stays."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_API_KEY: "api_key"},
        options={CONF_MODEL: "model1", CONF_VOICE: "voice1"},
        subentries_data=[
            ConfigSubentryData(
                data={
                    CONF_AGENT_ID: "agent_1",
                    CONF_PROMPT: "Speak like a butler.",
                    CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
                    CONF_VOICE: "voice2",
                },
                subentry_type="conversation",
                title="Phone",
                subentry_id="subentry_1",
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)

    result = await entry.start_subentry_reconfigure_flow(hass, "subentry_1")
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"
    assert CONF_NAME not in result["data_schema"].schema

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            CONF_PROMPT: "Speak like a pirate.",
            CONF_LLM_HASS_API: [],
            CONF_VOICE: "voice1",
        },
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries["subentry_1"].data == {
        CONF_AGENT_ID: "agent_1",
        CONF_PROMPT: "Speak like a pirate.",
        CONF_VOICE: "voice1",
    }
    mock_agent_client.conversational_ai.agents.create.assert_not_awaited()


async def test_conversation_subentry_entry_not_loaded(
    hass: HomeAssistant, mock_entry: MockConfigEntry
) -> None:
    """Test a conversation entity needs the loaded config entry."""
    mock_entry.add_to_hass(hass)

    result = await hass.config_entries.subentries.async_init(
        (mock_entry.entry_id, "conversation"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"
