"""Conversation support for the ElevenLabs integration."""

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import suppress
import hashlib
from http import HTTPStatus
import logging
from typing import Any, Literal, override

import aiohttp
from elevenlabs import AsyncElevenLabs
from elevenlabs.core import ApiError
from elevenlabs.types import ConversationalConfig, ToolRequestModel
from httpx2 import HTTPError
import probatio

from homeassistant.components import conversation, ffmpeg
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_LLM_HASS_API, CONF_PROMPT, MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.json import json_dumps, json_dumps_sorted
from homeassistant.helpers.storage import Store

from . import ElevenLabsConfigEntry
from .agent import VARIABLE_START_MESSAGE
from .const import (
    CONF_AGENT_ID,
    CONF_LLM,
    CONF_VOICE,
    DOMAIN,
    TOOLS_STORAGE_VERSION,
    tools_storage_key,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0

ERROR_GETTING_RESPONSE = "Sorry, I had a problem talking to ElevenLabs"

# Input that gives the agent a system message of the session
LIVE_SYSTEM_MESSAGE_PROMPT = "Notice, not said by the user: {message}"

# Language of an agent that gets no language for the session
DEFAULT_LANGUAGE = "en"

# The pipeline sends chunks of 10 ms. Each chunk is one JSON message for
# ElevenLabs, so send fewer and larger ones
MS_PER_AUDIO_CHUNK = 100

# An audio event has all the speech that is ready, so it can be large
WEBSOCKET_MAX_MESSAGE_SIZE = 16 * 1024 * 1024

# Seconds to wait for the connection, and then for the agent to start
CONNECT_TIMEOUT = 10

# Seconds that ElevenLabs waits for the result of a tool. The API allows 120
TOOL_TIMEOUT = 60

# Seconds a live session waits for a tool and the last speech of the agent,
# after the audio of the user ended
LIVE_FINISH_TIMEOUT = 10

# The speech of the agent is complete when no audio arrived for this time
LIVE_QUIET_TIME = 1.0

# Types that an ElevenLabs tool parameter can have, next to object and array
LITERAL_TYPES = {"boolean", "integer", "number", "string"}


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ElevenLabsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up conversation entities."""
    tools = ElevenLabsTools(hass, config_entry)
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "conversation":
            continue
        async_add_entities(
            [ElevenLabsConversationEntity(config_entry, subentry, tools)],
            config_subentry_id=subentry.subentry_id,
        )


def _format_schema(schema: dict[str, Any], name: str) -> dict[str, Any]:
    """Convert an OpenAPI schema to the schema of an ElevenLabs tool parameter."""
    if "type" not in schema and (any_of := schema.get("anyOf")):
        # ElevenLabs has no union of types
        schema = {"description": schema.get("description"), **any_of[0]}

    # A parameter without a description is refused
    result: dict[str, Any] = {"description": schema.get("description") or name}
    schema_type = schema.get("type")
    if schema_type == "object":
        result["type"] = "object"
        result["properties"] = {
            key: _format_schema(value, key)
            for key, value in schema.get("properties", {}).items()
        }
        if required := schema.get("required"):
            result["required"] = required
    elif schema_type == "array":
        result["type"] = "array"
        result["items"] = _format_schema(schema.get("items", {}), name)
    else:
        result["type"] = schema_type if schema_type in LITERAL_TYPES else "string"
        if result["type"] == "string" and (enum := schema.get("enum")):
            result["enum"] = [str(value) for value in enum]
    return result


def _format_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> dict[str, Any]:
    """Return the ElevenLabs client tool for an LLM tool."""
    config: dict[str, Any] = {
        "type": "client",
        "name": tool.name,
        "description": tool.description or tool.name,
        # The agent waits for the result and gives it to the model
        "expects_response": True,
        "response_timeout_secs": TOOL_TIMEOUT,
    }
    if tool.parameters.schema:
        config["parameters"] = _format_schema(
            probatio.to_openapi(tool.parameters, custom_serializer=custom_serializer),
            "",
        )
    return config


class ElevenLabsTools:
    """Client tools in the ElevenLabs workspace for the LLM tools of Home Assistant.

    A conversation cannot define tools. It selects tools of its agent by
    their ID. So each LLM tool gets one client tool in the workspace, which is
    updated when the definition of the LLM tool changes. The tools that a
    conversation selects are attached to the agent first.
    """

    def __init__(self, hass: HomeAssistant, entry: ElevenLabsConfigEntry) -> None:
        """Initialize the tools."""
        self._client: AsyncElevenLabs = entry.runtime_data.client
        # Tool name -> ID in the workspace and hash of the definition
        self._store: Store[dict[str, dict[str, str]]] = Store(
            hass, TOOLS_STORAGE_VERSION, tools_storage_key(entry.entry_id)
        )
        self._tools: dict[str, dict[str, str]] | None = None
        self._changed = False
        # Agent ID -> IDs of the tools that this instance attached to the agent
        self._attached: dict[str, set[str]] = {}
        self._lock = asyncio.Lock()

    async def async_get_ids(self, llm_api: llm.APIInstance, agent_id: str) -> list[str]:
        """Return the IDs of the client tools for the tools of an LLM API.

        The agent can use the tools when this returns.
        """
        async with self._lock:
            if self._tools is None:
                self._tools = await self._store.async_load() or {}
            try:
                tool_ids = list(
                    await asyncio.gather(
                        *(
                            self._async_get_id(tool, llm_api.custom_serializer)
                            for tool in llm_api.tools
                        )
                    )
                )
            finally:
                # Also after an error: the tools that were created exist
                if self._changed:
                    self._changed = False
                    await self._store.async_save(self._tools)

            attached = self._attached.get(agent_id, set())
            if not attached.issuperset(tool_ids):
                # ElevenLabs refuses a conversation that selects a tool that
                # is not attached to its agent
                attached = attached.union(tool_ids)
                await self._client.conversational_ai.agents.update(
                    agent_id,
                    conversation_config=ConversationalConfig.model_validate(
                        {"agent": {"prompt": {"tool_ids": sorted(attached)}}}
                    ),
                )
                self._attached[agent_id] = attached
            return tool_ids

    async def _async_get_id(
        self, tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
    ) -> str:
        """Return the ID of the client tool for an LLM tool."""
        assert self._tools is not None
        config = _format_tool(tool, custom_serializer)
        config_hash = hashlib.sha256(json_dumps_sorted(config).encode()).hexdigest()
        request = ToolRequestModel.model_validate({"tool_config": config})
        tools = self._client.conversational_ai.tools

        if (known := self._tools.get(tool.name)) is not None:
            if known["hash"] == config_hash:
                return known["id"]
            try:
                await tools.update(known["id"], request=request)
            except ApiError as err:
                if err.status_code != HTTPStatus.NOT_FOUND:
                    raise
                # The tool was deleted from the workspace
                for attached in self._attached.values():
                    attached.discard(known["id"])
            else:
                known["hash"] = config_hash
                self._changed = True
                return known["id"]

        tool_id = (await tools.create(request=request)).id
        self._tools[tool.name] = {"id": tool_id, "hash": config_hash}
        self._changed = True
        return tool_id


class ElevenLabsConversationEntity(conversation.ConversationEntity):
    """Conversation entity that holds live sessions with an ElevenLabs agent."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self,
        entry: ElevenLabsConfigEntry,
        subentry: ConfigSubentry,
        tools: ElevenLabsTools,
    ) -> None:
        """Initialize the entity."""
        self._entry = entry
        self._subentry = subentry
        self._tools = tools
        self._attr_unique_id = subentry.subentry_id
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="ElevenLabs",
            entry_type=DeviceEntryType.SERVICE,
        )
        self._attr_supported_features = conversation.ConversationEntityFeature.LIVE
        if subentry.data.get(CONF_LLM_HASS_API):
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
        """Refuse a text or voice command: an ElevenLabs agent only holds calls."""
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
        """Hold a live session as one conversation with the ElevenLabs agent."""
        options = self._subentry.data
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

        client = self._entry.runtime_data.client
        try:
            tool_ids = (
                await self._tools.async_get_ids(
                    chat_log.llm_api, options[CONF_AGENT_ID]
                )
                if chat_log.llm_api
                else []
            )
            signed_url = (
                await client.conversational_ai.conversations.get_signed_url(
                    agent_id=options[CONF_AGENT_ID]
                )
            ).signed_url
        except (ApiError, HTTPError) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            _LOGGER.error("Error preparing the ElevenLabs conversation: %r", err)
            raise HomeAssistantError(ERROR_GETTING_RESPONSE) from err

        live_session = _LiveSession(self.hass, chat_log, self.entity_id, session)
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT):
                websocket = await async_get_clientsession(self.hass).ws_connect(
                    signed_url, max_msg_size=WEBSOCKET_MAX_MESSAGE_SIZE
                )
            try:
                await websocket.send_json(
                    self._create_initiation(session, chat_log, tool_ids)
                )
                await live_session.async_run(websocket)
            finally:
                await websocket.close()
        except (aiohttp.ClientError, TimeoutError) as err:
            # pylint: disable-next=home-assistant-log-and-raise
            _LOGGER.error("Error in the ElevenLabs conversation: %r", err)
            raise HomeAssistantError(ERROR_GETTING_RESPONSE) from err

    def _create_initiation(
        self,
        session: conversation.LiveSession,
        chat_log: conversation.ChatLog,
        tool_ids: list[str],
    ) -> dict[str, Any]:
        """Create the message that starts a conversation with the agent.

        The agent in the ElevenLabs account has no prompt, tools or voice. The
        session gives them.
        """
        options = self._subentry.data
        prompt: dict[str, Any] = {"tool_ids": tool_ids}
        if isinstance(system := chat_log.content[0], conversation.SystemContent):
            prompt["prompt"] = system.content + _history_prompt(chat_log.content[1:])
        if model := options.get(CONF_LLM):
            prompt["llm"] = model

        agent: dict[str, Any] = {"prompt": prompt}
        language = session.language.split("-")[0].lower()
        if language not in (MATCH_ALL, DEFAULT_LANGUAGE):
            agent["language"] = language

        return {
            "type": "conversation_initiation_client_data",
            "conversation_config_override": {
                "agent": agent,
                "tts": {"voice_id": options[CONF_VOICE]},
            },
            # The agent says its first message word for word. ElevenLabs
            # refuses a conversation without the variable
            "dynamic_variables": {VARIABLE_START_MESSAGE: session.start_message or ""},
        }


class _LiveSession:
    """A conversation without turns, on one connection to an ElevenLabs agent."""

    def __init__(
        self,
        hass: HomeAssistant,
        chat_log: conversation.ChatLog,
        agent_id: str,
        session: conversation.LiveSession,
    ) -> None:
        """Initialize the session."""
        self._hass = hass
        self._chat_log = chat_log
        self._agent_id = agent_id
        self._session = session
        self._input_ended = asyncio.Event()
        # Format of the audio that the agent expects. The agent gives it when
        # the conversation starts
        self._input_format: asyncio.Future[ffmpeg.PcmFormat] = hass.loop.create_future()
        # Audio events up to this ID belong to speech that the user interrupted
        self._last_interruption_id = 0
        self._last_audio = 0.0
        # Text of the agent that is not in the chat log yet. After an
        # interruption, ElevenLabs corrects it to the text that was spoken
        self._response: str | None = None
        self._tool_calls: set[asyncio.Task[None]] = set()

    async def async_run(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        """Hold the session until the audio of the user ends.

        After a hang up, wait for the last speech first. When the user ended
        the session, nobody hears the agent.
        """
        receiver = self._hass.async_create_task(
            self._async_receive(websocket), "elevenlabs_live_receive"
        )
        tasks: list[asyncio.Task[Any]] = [receiver]
        try:
            started, _ = await asyncio.wait(
                (receiver, self._input_format),
                timeout=CONNECT_TIMEOUT,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not started:
                raise TimeoutError("The agent did not start the conversation")

            if not receiver.done():
                tasks.append(
                    self._hass.async_create_task(
                        self._async_send_audio(websocket, self._input_format.result()),
                        "elevenlabs_live_audio",
                    )
                )
                tasks.append(
                    self._hass.async_create_task(
                        self._async_send_system_messages(websocket),
                        "elevenlabs_live_system_messages",
                    )
                )
                input_ended = self._hass.async_create_task(
                    self._input_ended.wait(), "elevenlabs_live_input_ended"
                )
                tasks.append(input_ended)
                await asyncio.wait(
                    (receiver, input_ended), return_when=asyncio.FIRST_COMPLETED
                )
            with suppress(TimeoutError):
                async with asyncio.timeout(LIVE_FINISH_TIMEOUT):
                    await self._async_finish(receiver)
            if receiver.done():
                # Raise its error. ElevenLabs ended the conversation otherwise
                receiver.result()
                if not self._input_ended.is_set():
                    self._session.audio_output.async_hang_up()
        finally:
            tasks.extend(self._tool_calls)
            for task in tasks:
                task.cancel()
            for task in tasks:
                # A broken connection can also make the sender raise
                with suppress(
                    asyncio.CancelledError, aiohttp.ClientError, HomeAssistantError
                ):
                    await task
            await self._async_add_response()

    async def _async_finish(self, receiver: asyncio.Task[None]) -> None:
        """Wait for the running tools, and after a hang up for the last speech."""
        loop = self._hass.loop
        while not receiver.done():
            if self._tool_calls:
                await asyncio.wait(
                    (receiver, *self._tool_calls), return_when=asyncio.FIRST_COMPLETED
                )
            elif (
                self._session.audio_output.hung_up
                and (quiet := self._last_audio + LIVE_QUIET_TIME - loop.time()) > 0
            ):
                await asyncio.wait((receiver,), timeout=quiet)
            else:
                return

    async def _async_send_audio(
        self, websocket: aiohttp.ClientWebSocketResponse, pcm_format: ffmpeg.PcmFormat
    ) -> None:
        """Send the audio of the user until it ends."""
        try:
            bytes_per_chunk = (
                pcm_format.sample_rate
                * pcm_format.sample_width
                * pcm_format.channels
                * MS_PER_AUDIO_CHUNK
                // 1000
            )
            buffer = bytearray()
            async for chunk in self._async_input_audio(pcm_format):
                buffer += chunk
                while len(buffer) >= bytes_per_chunk:
                    await websocket.send_json(
                        {
                            "user_audio_chunk": base64.b64encode(
                                buffer[:bytes_per_chunk]
                            ).decode()
                        }
                    )
                    del buffer[:bytes_per_chunk]
        finally:
            self._input_ended.set()

    async def _async_send_system_messages(
        self, websocket: aiohttp.ClientWebSocketResponse
    ) -> None:
        """Send the system messages of the session to the agent."""
        if self._session.system_messages is None:
            return
        async for message in self._session.system_messages:
            # The agent answers text of the user with speech. ElevenLabs sends
            # no transcript for it, so it does not reach the chat log
            await websocket.send_json(
                {
                    "type": "user_message",
                    "text": LIVE_SYSTEM_MESSAGE_PROMPT.format(message=message),
                }
            )

    def _async_input_audio(self, pcm_format: ffmpeg.PcmFormat) -> AsyncIterable[bytes]:
        """Return the audio of the user in the format that the agent expects."""
        if self._session.input_format == pcm_format:
            return self._session.audio_input
        return ffmpeg.async_convert_audio(
            self._hass,
            None,
            _async_generator(self._session.audio_input),
            "s16le",
            to_sample_rate=pcm_format.sample_rate,
            to_sample_channels=pcm_format.channels,
            to_sample_bytes=pcm_format.sample_width,
            from_pcm_format=self._session.input_format,
        )

    async def _async_receive(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        """Handle the messages of the agent until ElevenLabs closes the connection."""
        while True:
            message = await websocket.receive()
            if message.type is aiohttp.WSMsgType.TEXT:
                await self._async_handle_message(websocket, message.json())
                continue
            if (
                message.type is aiohttp.WSMsgType.CLOSE
                and message.data == aiohttp.WSCloseCode.OK
            ):
                return
            # pylint: disable-next=home-assistant-log-and-raise
            _LOGGER.error(
                "ElevenLabs closed the conversation: %s %s %s",
                message.type.name,
                message.data,
                message.extra,
            )
            raise HomeAssistantError(ERROR_GETTING_RESPONSE)

    async def _async_handle_message(
        self, websocket: aiohttp.ClientWebSocketResponse, message: dict[str, Any]
    ) -> None:
        """Handle a message of the agent."""
        message_type = message.get("type")
        if message_type == "ping":
            await websocket.send_json(
                {"type": "pong", "event_id": message["ping_event"]["event_id"]}
            )

        elif message_type == "conversation_initiation_metadata":
            event = message["conversation_initiation_metadata_event"]
            _LOGGER.debug("ElevenLabs conversation: %s", event["conversation_id"])
            self._input_format.set_result(_pcm_format(event["user_input_audio_format"]))
            self._session.audio_output.async_start(
                _pcm_format(event["agent_output_audio_format"])
            )

        elif message_type == "audio":
            event = message["audio_event"]
            if int(event["event_id"]) <= self._last_interruption_id:
                return
            self._last_audio = self._hass.loop.time()
            self._session.audio_output.async_write(
                base64.b64decode(event["audio_base_64"])
            )

        elif message_type == "interruption":
            # The user talks over the agent
            self._last_interruption_id = int(message["interruption_event"]["event_id"])
            self._session.audio_output.async_clear()

        elif message_type == "user_transcript":
            event = message["user_transcription_event"]
            # The transcript is "..." when the user said nothing and the
            # agent speaks again
            transcript = event["user_transcript"].strip()
            if transcript.strip(" .…"):
                await self._async_add_response()
                self._chat_log.async_add_user_content(
                    conversation.UserContent(content=transcript)
                )

        elif message_type == "agent_response":
            await self._async_add_response()
            self._response = message["agent_response_event"]["agent_response"]

        elif message_type == "agent_response_correction":
            # The user interrupted the agent
            event = message["agent_response_correction_event"]
            if self._response is not None:
                self._response = event["corrected_agent_response"]

        elif message_type == "agent_response_complete":
            await self._async_add_response()

        elif message_type == "client_tool_call":
            await self._async_add_response()
            # A tool can take long. The agent keeps sending messages meanwhile
            task = self._hass.async_create_task(
                self._async_call_tool(websocket, message["client_tool_call"]),
                "elevenlabs_live_tool_call",
            )
            self._tool_calls.add(task)
            task.add_done_callback(self._tool_calls.discard)

        elif message_type == "client_error":
            _LOGGER.warning("Error from ElevenLabs: %s", message.get("error_event"))

    async def _async_add_response(self) -> None:
        """Add the text that the agent said to the chat log."""
        response, self._response = self._response, None
        if response is None or not (response := response.strip()):
            return
        async for _content in self._chat_log.async_add_delta_content_stream(
            self._agent_id, _async_one_delta({"content": response})
        ):
            pass

    async def _async_call_tool(
        self, websocket: aiohttp.ClientWebSocketResponse, tool_call: dict[str, Any]
    ) -> None:
        """Call the tool that the agent asks for and send the result."""
        tool_input = llm.ToolInput(
            id=tool_call["tool_call_id"],
            tool_name=tool_call["tool_name"],
            tool_args=tool_call.get("parameters") or {},
        )
        async for content in self._chat_log.async_add_delta_content_stream(
            self._agent_id, _async_one_delta({"tool_calls": [tool_input]})
        ):
            if not isinstance(content, conversation.ToolResultContent):
                continue
            if self._session.audio_output.hung_up:
                # The agent would answer the result with more speech
                continue
            await websocket.send_json(
                {
                    "type": "client_tool_result",
                    "tool_call_id": content.tool_call_id,
                    # ElevenLabs hides a result that is marked as an error
                    # from the model. The model must know what went wrong
                    "result": json_dumps(
                        {"data": content.result.data, "error": content.result.error}
                    ),
                    "is_error": False,
                }
            )


def _pcm_format(audio_format: str) -> ffmpeg.PcmFormat:
    """Return the PCM format for an ElevenLabs audio format, like pcm_16000."""
    encoding, _, sample_rate = audio_format.partition("_")
    if encoding != "pcm":
        # pylint: disable-next=home-assistant-log-and-raise
        _LOGGER.error("The ElevenLabs agent uses the audio format %s", audio_format)
        raise HomeAssistantError(ERROR_GETTING_RESPONSE)
    return ffmpeg.PcmFormat(sample_rate=int(sample_rate), sample_width=2, channels=1)


def _history_prompt(contents: list[conversation.Content]) -> str:
    """Return the earlier messages of the chat log as text for the prompt.

    A conversation with an agent starts empty and cannot get earlier messages.
    """
    lines = [
        f"{'User' if isinstance(content, conversation.UserContent) else 'You'}: "
        f"{content.content}"
        for content in contents
        if isinstance(
            content, (conversation.UserContent, conversation.AssistantContent)
        )
        and content.content
    ]
    if not lines:
        return ""
    return "\n\nThe conversation with the user so far:\n" + "\n".join(lines)


async def _async_generator(audio: AsyncIterable[bytes]) -> AsyncGenerator[bytes]:
    """Yield the audio of an iterable."""
    async for chunk in audio:
        yield chunk


async def _async_one_delta(
    delta: conversation.AssistantContentDeltaDict,
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """Yield one assistant message as chat log deltas."""
    yield {"role": "assistant"}
    yield delta
