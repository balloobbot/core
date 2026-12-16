"""ElevenLabs agents that hold the live sessions of live conversation entities."""

from elevenlabs import AsyncElevenLabs
from elevenlabs.types import AgentPlatformSettingsRequestModel, ConversationalConfig

# The audio of a live session in Home Assistant is 16 kHz, so no conversion is
# needed in either direction
AGENT_AUDIO_FORMAT = "pcm_16000"

# Seconds. The API default of 10 minutes is short for a phone call
AGENT_MAX_DURATION = 3600

# Dynamic variable of the agent with the first message of a live session
VARIABLE_START_MESSAGE = "start_message"

AGENT_CONVERSATION_CONFIG = {
    "agent": {
        # ElevenLabs refuses an override of the first message, also when the
        # agent allows it. A dynamic variable works. The agent waits for the
        # user when the variable is empty
        "first_message": "{{start_message}}",
        "dynamic_variables": {"dynamic_variable_placeholders": {"start_message": ""}},
    },
    "asr": {"user_input_audio_format": AGENT_AUDIO_FORMAT},
    "tts": {"agent_output_audio_format": AGENT_AUDIO_FORMAT},
    # The agent does not speak again by itself when the user is silent. The
    # caller of a live session gives a system message about silence
    "turn": {"turn_timeout": -1},
    "conversation": {
        "max_duration_seconds": AGENT_MAX_DURATION,
        "client_events": [
            "conversation_initiation_metadata",
            "ping",
            "audio",
            "interruption",
            "user_transcript",
            "agent_response",
            "agent_response_correction",
            "agent_response_complete",
            "client_tool_call",
            "client_error",
        ],
    },
}

# Home Assistant gives these settings for each live session. An agent refuses
# a setting that it does not allow here
AGENT_PLATFORM_SETTINGS = {
    # Only a signed URL, made with the API key, can start a conversation
    "auth": {"enable_auth": True},
    "overrides": {
        "conversation_config_override": {
            "agent": {
                "language": True,
                "prompt": {"prompt": True, "llm": True, "tool_ids": True},
            },
            "tts": {"voice_id": True},
        }
    },
}


async def async_create_agent(client: AsyncElevenLabs, name: str) -> str:
    """Create the agent of a live conversation entity and return its ID."""
    response = await client.conversational_ai.agents.create(
        name=f"Home Assistant: {name}",
        conversation_config=ConversationalConfig.model_validate(
            AGENT_CONVERSATION_CONFIG
        ),
        platform_settings=AgentPlatformSettingsRequestModel.model_validate(
            AGENT_PLATFORM_SETTINGS
        ),
    )
    return response.agent_id
