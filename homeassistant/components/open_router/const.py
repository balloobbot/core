"""Constants for the OpenRouter integration."""

import logging

from homeassistant.const import CONF_LLM_HASS_API, CONF_MODEL, CONF_PROMPT
from homeassistant.helpers import llm

DOMAIN = "open_router"
LOGGER = logging.getLogger(__package__)

CONF_RECOMMENDED = "recommended"
CONF_WEB_SEARCH = "web_search"
CONF_OUTPUT_MODALITIES = "output_modalities"
CONF_REASONING = "reasoning"
CONF_VOICE = "voice"

RECOMMENDED_WEB_SEARCH = "off"
RECOMMENDED_REASONING = "auto"

RECOMMENDED_CONVERSATION_OPTIONS = {
    CONF_RECOMMENDED: True,
    CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
    CONF_PROMPT: llm.DEFAULT_INSTRUCTIONS_PROMPT,
    CONF_WEB_SEARCH: RECOMMENDED_WEB_SEARCH,
    CONF_REASONING: RECOMMENDED_REASONING,
}

RECOMMENDED_LIVE_MODEL = "openai/gpt-realtime-2.1"
RECOMMENDED_LIVE_OPTIONS = {
    CONF_MODEL: RECOMMENDED_LIVE_MODEL,
    CONF_LLM_HASS_API: [llm.LLM_API_ASSIST],
    CONF_PROMPT: llm.DEFAULT_INSTRUCTIONS_PROMPT,
}
