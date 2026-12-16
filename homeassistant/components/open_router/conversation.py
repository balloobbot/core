"""Conversation support for OpenRouter."""

import asyncio
from contextlib import suppress
from typing import Literal, override

import openai
from openai.resources.realtime.realtime import AsyncRealtimeConnection
from websockets.exceptions import WebSocketException

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT, MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OpenRouterConfigEntry
from .const import CONF_VOICE, DOMAIN, LOGGER
from .entity import OpenRouterEntity
from .live_session import CONNECT_TIMEOUT, OpenRouterLiveSession


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OpenRouterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up conversation entities."""
    for subentry_id, subentry in config_entry.subentries.items():
        if subentry.subentry_type == "conversation":
            async_add_entities(
                [OpenRouterConversationEntity(config_entry, subentry)],
                config_subentry_id=subentry_id,
            )
        elif subentry.subentry_type == "live":
            async_add_entities(
                [OpenRouterLiveConversationEntity(config_entry, subentry)],
                config_subentry_id=subentry_id,
            )


class OpenRouterConversationEntity(OpenRouterEntity, conversation.ConversationEntity):
    """OpenRouter conversation agent."""

    _attr_name = None
    _attr_supports_streaming = True

    def __init__(self, entry: OpenRouterConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the agent."""
        super().__init__(entry, subentry)
        if self.subentry.data.get(CONF_LLM_HASS_API):
            self._attr_supported_features = (
                conversation.ConversationEntityFeature.CONTROL
            )

    @property
    @override
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Process the user input and call the API."""
        options = self.subentry.data

        try:
            await chat_log.async_provide_llm_data(
                user_input.as_llm_context(DOMAIN),
                options.get(CONF_LLM_HASS_API),
                options.get(CONF_PROMPT),
                user_input.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            return err.as_conversation_result()

        await self._async_handle_chat_log(chat_log)

        return conversation.async_get_result_from_chat_log(user_input, chat_log)


class OpenRouterLiveConversationEntity(
    OpenRouterEntity, conversation.ConversationEntity
):
    """OpenRouter conversation agent that holds live sessions with a realtime model."""

    _attr_name = None

    def __init__(self, entry: OpenRouterConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the agent."""
        super().__init__(entry, subentry)
        self._attr_supported_features = conversation.ConversationEntityFeature.LIVE
        if self.subentry.data.get(CONF_LLM_HASS_API):
            self._attr_supported_features |= (
                conversation.ConversationEntityFeature.CONTROL
            )

    @property
    @override
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Refuse a text or voice command: a realtime model only holds live sessions."""
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(
            intent.IntentResponseErrorCode.FAILED_TO_HANDLE,
            "This conversation entity only supports live sessions",
        )
        return conversation.ConversationResult(
            response=response, conversation_id=chat_log.conversation_id
        )

    @override
    async def async_handle_live_session(
        self, session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session on one connection to the realtime API."""
        options = self.subentry.data
        apis: list[str | llm.API] = [*options.get(CONF_LLM_HASS_API, [])]
        apis.append(session.get_llm_api(self.hass))

        try:
            await chat_log.async_provide_llm_data(
                session.as_llm_context(DOMAIN),
                apis,
                options.get(CONF_PROMPT),
                session.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="live_session_not_started",
                translation_placeholders={"error": str(err)},
            ) from err

        live_session = OpenRouterLiveSession(
            self.hass,
            chat_log,
            self.entity_id,
            session,
            self.model,
            options.get(CONF_VOICE),
        )
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                connection = await self.entry.runtime_data.realtime.connect(
                    model=self.model
                ).enter()
        except (openai.OpenAIError, OSError, TimeoutError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error connecting to the realtime API: %r", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="live_session_error"
            ) from err

        try:
            await live_session.async_run(connection)
        except (openai.OpenAIError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error in the realtime session: %r", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="live_session_error"
            ) from err
        finally:
            # The caller does not wait until the API confirms that the
            # connection closes
            self.entry.async_create_background_task(
                self.hass, _async_close(connection), "open_router_live_close"
            )


async def _async_close(connection: AsyncRealtimeConnection) -> None:
    """Close the connection of a live session that ended."""
    with suppress(openai.OpenAIError, OSError, WebSocketException):
        await connection.close()
