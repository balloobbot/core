"""Live conversation support for OpenRouter."""

import asyncio
from contextlib import suppress
from typing import override

import openai
from openai.resources.realtime.realtime import AsyncRealtimeConnection
from websockets.exceptions import WebSocketException

from homeassistant.components import conversation, live_conversation
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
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
    """Set up live conversation entities."""
    for subentry_id, subentry in config_entry.subentries.items():
        if subentry.subentry_type != "live":
            continue
        async_add_entities(
            [OpenRouterLiveConversationEntity(config_entry, subentry)],
            config_subentry_id=subentry_id,
        )


class OpenRouterLiveConversationEntity(
    OpenRouterEntity, live_conversation.LiveConversationEntity
):
    """OpenRouter entity that holds live sessions with a realtime model."""

    _attr_name = None

    @override
    async def async_handle_live_session(
        self, session: live_conversation.LiveSession, chat_log: conversation.ChatLog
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
