"""Conversation support for OpenAI."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Literal, override

import openai
from openai.resources.live.live import AsyncLiveConnection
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
    CONF_BACKEND_MODEL,
    CONF_CHAT_MODEL,
    CONF_VOICE,
    DOMAIN,
    LIVE_API_MODEL_PREFIX,
    LOGGER,
    RECOMMENDED_CHAT_MODEL,
    RECOMMENDED_LIVE_MODEL,
    RECOMMENDED_LIVE_VOICE,
)
from .entity import OpenAIBaseLLMEntity
from .live_api_session import OpenAILiveAPISession, async_close_session
from .live_session import CONNECT_TIMEOUT, ERROR_TALKING_TO_OPENAI, OpenAILiveSession

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: OpenAIConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up conversation entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type == "live":
            async_add_entities(
                [OpenAILiveConversationEntity(config_entry, subentry)],
                config_subentry_id=subentry.subentry_id,
            )
            continue

        if subentry.subentry_type != "conversation":
            continue

        async_add_entities(
            [OpenAIConversationEntity(config_entry, subentry)],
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
    """OpenAI conversation entity that holds live sessions.

    The model selects the API: the Realtime API or the Live API.
    """

    def __init__(self, entry: OpenAIConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
        super().__init__(entry, subentry)
        self._attr_supported_features = (
            conversation.ConversationEntityFeature.LIVE
            | conversation.ConversationEntityFeature.NO_TEXT
        )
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
    async def async_handle_live_session(
        self, session: conversation.LiveSession, chat_log: conversation.ChatLog
    ) -> None:
        """Hold a live session on one connection to the API of the model."""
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

        client = self.entry.runtime_data
        model = options.get(CONF_CHAT_MODEL, RECOMMENDED_LIVE_MODEL)
        voice = options.get(CONF_VOICE, RECOMMENDED_LIVE_VOICE)
        if model.startswith(LIVE_API_MODEL_PREFIX):
            live_api_session = OpenAILiveAPISession(
                self.hass,
                chat_log,
                self.entity_id,
                session,
                model,
                options.get(CONF_BACKEND_MODEL, RECOMMENDED_CHAT_MODEL),
                voice,
            )
            await self._async_hold_live_session(
                client.live.connect().enter,
                live_api_session.async_run,
                async_close_session,
            )
            return
        live_session = OpenAILiveSession(
            self.hass, chat_log, self.entity_id, session, voice
        )
        await self._async_hold_live_session(
            client.realtime.connect(model=model).enter, live_session.async_run
        )

    async def _async_hold_live_session[
        _ConnectionT: (AsyncRealtimeConnection, AsyncLiveConnection)
    ](
        self,
        connect: Callable[[], Awaitable[_ConnectionT]],
        run: Callable[[_ConnectionT], Awaitable[None]],
        close_session: Callable[[_ConnectionT], Awaitable[None]] | None = None,
    ) -> None:
        """Connect to the API and hold the session on the connection."""
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                connection = await connect()
        except (openai.OpenAIError, OSError, TimeoutError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error connecting to OpenAI for a live session: %r", err)
            raise HomeAssistantError(ERROR_TALKING_TO_OPENAI) from err

        try:
            await run(connection)
        except (openai.OpenAIError, WebSocketException) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            LOGGER.error("Error in the live session: %r", err)
            raise HomeAssistantError(ERROR_TALKING_TO_OPENAI) from err
        finally:
            # The API takes about 2 seconds to confirm that its session and
            # the connection close. The caller does not wait for it.
            self.entry.async_create_background_task(
                self.hass,
                _async_close(connection, close_session),
                "openai_live_close",
            )


async def _async_close[_ConnectionT: (AsyncRealtimeConnection, AsyncLiveConnection)](
    connection: _ConnectionT,
    close_session: Callable[[_ConnectionT], Awaitable[None]] | None,
) -> None:
    """Close the session of the API and the connection of a live session that ended."""
    with suppress(openai.OpenAIError, OSError, WebSocketException):
        try:
            if close_session is not None:
                await close_session(connection)
        finally:
            await connection.close()
