"""Conversation support for OpenAI."""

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
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import OpenAIConfigEntry
from .const import (
    CONF_VOICE,
    DOMAIN,
    LOGGER,
    RECOMMENDED_LIVE_MODEL,
    RECOMMENDED_LIVE_VOICE,
)
from .entity import OpenAIBaseLLMEntity
from .live_session import CONNECT_TIMEOUT, ERROR_TALKING_TO_OPENAI, OpenAILiveSession

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OpenAIConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up conversation entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type == "conversation":
            async_add_entities(
                [OpenAIConversationEntity(config_entry, subentry)],
                config_subentry_id=subentry.subentry_id,
            )
        elif subentry.subentry_type == "live":
            async_add_entities(
                [OpenAILiveConversationEntity(config_entry, subentry)],
                config_subentry_id=subentry.subentry_id,
            )


class OpenAIConversationEntity(
    conversation.ConversationEntity,
    conversation.AbstractConversationAgent,
    OpenAIBaseLLMEntity,
):
    """OpenAI conversation agent."""

    _attr_supports_streaming = True

    def __init__(self, entry: OpenAIConfigEntry, subentry: ConfigSubentry) -> None:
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
    async def async_added_to_hass(self) -> None:
        """When entity is added to Home Assistant."""
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """When entity will be removed from Home Assistant."""
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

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


class OpenAILiveConversationEntity(
    conversation.ConversationEntity, OpenAIBaseLLMEntity
):
    """OpenAI conversation entity that holds live sessions with the Realtime API.

    It answers text with the Responses API, like the other conversation entity.
    """

    _attr_supports_streaming = True

    def __init__(self, entry: OpenAIConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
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
        """Respond to the text of the user."""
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

    @override
    async def async_handle_live_session(
        self, session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session on one connection to the Realtime API."""
        options = self.subentry.data
        apis: list[str | llm.API] = []
        if user_apis := options.get(CONF_LLM_HASS_API):
            apis.extend([user_apis] if isinstance(user_apis, str) else user_apis)
        apis.append(session.get_llm_api(self.hass))

        try:
            await chat_log.async_provide_llm_data(
                session.as_llm_context(DOMAIN),
                apis,
                options.get(CONF_PROMPT),
                session.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            raise HomeAssistantError(str(err)) from err

        live_session = OpenAILiveSession(
            self.hass,
            chat_log,
            self.entity_id,
            session,
            options.get(CONF_VOICE, RECOMMENDED_LIVE_VOICE),
        )
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                connection = await self.entry.runtime_data.realtime.connect(
                    model=RECOMMENDED_LIVE_MODEL
                ).enter()
        except (openai.OpenAIError, OSError, TimeoutError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error connecting to the Realtime API: %r", err)
            raise HomeAssistantError(ERROR_TALKING_TO_OPENAI) from err

        try:
            await live_session.async_run(connection)
        except (openai.OpenAIError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error in the Realtime session: %r", err)
            raise HomeAssistantError(ERROR_TALKING_TO_OPENAI) from err
        finally:
            # The API takes about 2 seconds to confirm that the connection
            # closes. The caller does not wait for it.
            self.entry.async_create_background_task(
                self.hass, _async_close(connection), "openai_live_close"
            )


async def _async_close(connection: AsyncRealtimeConnection) -> None:
    """Close the connection of a live session that ended."""
    with suppress(openai.OpenAIError, OSError, WebSocketException):
        await connection.close()
