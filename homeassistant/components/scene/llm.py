"""LLM tools for the scene integration."""

import asyncio
from pathlib import Path
from typing import Any, override
import uuid

import probatio

from homeassistant.components.config import (
    BaseEditConfigView,
    async_get_edit_config_view,
)
from homeassistant.components.homeassistant.scene import HomeAssistantScene
from homeassistant.components.llm import LLMGuide, LLMTools
from homeassistant.const import (
    ATTR_STATE,
    CONF_ENTITIES,
    CONF_ICON,
    CONF_ID,
    CONF_NAME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    config_validation as cv,
    entity_registry as er,
    label_registry as lr,
)
from homeassistant.helpers.event import async_track_state_added_domain
from homeassistant.helpers.json import json_dumps
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.helpers.validation_errors import humanize_validation_errors
from homeassistant.util.json import JsonObjectType, JsonValueType, json_loads_object

from .const import DATA_COMPONENT, DOMAIN

_LIMIT = 50
_LOAD_TIMEOUT = 10
_GUIDE = LLMGuide(
    topic="scenes",
    description=(
        "What a scene can store, the states and attributes of its entities, and "
        "how to store the current states."
    ),
    path=Path(__file__).parent / "llm_guide.md",
)
_CONF_METADATA = "metadata"


class ListScenesTool(Tool):
    """LLM Tool to list the scenes."""

    name = "scene__list_scenes"
    title = "List scenes"
    description = (
        "List the scenes, sorted by name, with when they were last activated, "
        "their area, category and labels. "
        f"Returns at most {_LIMIT} scenes per call."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Optional(
                "offset",
                description=(
                    "Number of scenes to skip. Use the next_offset of the previous "
                    "result."
                ),
                default=0,
            ): probatio.All(probatio.Coerce(int), probatio.Range(min=0)),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return a page of the scenes."""
        offset: int = self.parameters(tool_input.tool_args)["offset"]
        states = sorted(
            hass.states.async_all(DOMAIN),
            key=lambda state: (state.name.casefold(), state.entity_id),
        )

        ent_reg = er.async_get(hass)
        area_reg = ar.async_get(hass)
        cat_reg = cr.async_get(hass)
        lab_reg = lr.async_get(hass)

        scenes: list[JsonValueType] = []
        for state in states[offset : offset + _LIMIT]:
            # The state of a scene is the time it was last activated
            scene: JsonObjectType = {
                "entity_id": state.entity_id,
                "name": state.name,
                "last_activated": None
                if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
                else state.state,
            }
            if state.state == STATE_UNAVAILABLE:
                scene["available"] = False
            if entry := ent_reg.async_get(state.entity_id):
                if (area_id := er.async_get_effective_area_id(hass, entry)) and (
                    area := area_reg.async_get_area(area_id)
                ):
                    scene["area"] = area.name
                if (category_id := entry.categories.get(DOMAIN)) and (
                    category := cat_reg.async_get_category(
                        scope=DOMAIN, category_id=category_id
                    )
                ):
                    scene["category"] = category.name
                if labels := sorted(
                    label.name
                    for label_id in entry.labels
                    if (label := lab_reg.async_get_label(label_id))
                ):
                    scene["labels"] = list[JsonValueType](labels)
            scenes.append(scene)

        result: JsonObjectType = {"scenes": scenes, "total": len(states)}
        if (next_offset := offset + _LIMIT) < len(states):
            result["next_offset"] = next_offset
        return ToolResult(data=result)


class GetConfigTool(Tool):
    """LLM Tool to get the configuration of a scene."""

    name = "scene__get_config"
    title = "Get scene configuration"
    description = (
        "Get the configuration of a scene: the state and attributes it sets on "
        "each entity. Only scenes made in Home Assistant have a configuration, "
        "not scenes that come from an integration. Use scene__list_scenes or "
        "search__search to find the entity_id."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the scene."
            ): cv.entity_domain(DOMAIN),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the configuration of the scene."""
        entity_id: str = self.parameters(tool_input.tool_args)["entity_id"]
        if (component := hass.data.get(DATA_COMPONENT)) is None or (
            entity := component.get_entity(entity_id)
        ) is None:
            raise HomeAssistantError(f"Scene '{entity_id}' not found.")
        if not isinstance(entity, HomeAssistantScene):
            raise HomeAssistantError(
                f"Scene '{entity_id}' comes from an integration and has no "
                "configuration in Home Assistant."
            )

        scene_config = entity.scene_config
        config: dict[str, Any] = {"name": scene_config.name}
        if scene_config.id is not None:
            config["id"] = scene_config.id
        if scene_config.icon is not None:
            config["icon"] = scene_config.icon
        config["entities"] = {
            # An attribute named state must not hide the state the scene sets
            scene_entity_id: {**state.attributes, "state": state.state}
            for scene_entity_id, state in scene_config.states.items()
        }
        return ToolResult(
            data={
                "entity_id": entity_id,
                "config": json_loads_object(json_dumps(config)),
            }
        )


def _get_view(hass: HomeAssistant) -> BaseEditConfigView[Any]:
    """Return the view which edits the stored scenes."""
    if (view := async_get_edit_config_view(hass, DOMAIN)) is None:
        raise HomeAssistantError("Scenes can't be changed on this system.")
    return view


async def _async_get_stored(
    hass: HomeAssistant, entity_id: str
) -> tuple[str, dict[str, Any]]:
    """Return the ID and the stored config of a scene which can be changed."""
    if (entry := er.async_get(hass).async_get(entity_id)) is None:
        if hass.states.get(entity_id) is None:
            raise HomeAssistantError(f"Scene '{entity_id}' not found.")
        raise HomeAssistantError(
            f"Scene '{entity_id}' has no ID, so it can't be changed."
        )
    if entry.platform != HOMEASSISTANT_DOMAIN:
        raise HomeAssistantError(
            f"Scene '{entity_id}' comes from the {entry.platform} integration, "
            "so it can't be changed in Home Assistant."
        )
    scene_id = entry.unique_id
    if (stored := await _get_view(hass).async_get_config(hass, scene_id)) is None:
        raise HomeAssistantError(
            f"Scene '{entity_id}' is defined in YAML that the Home Assistant UI "
            "can't edit, so it can't be changed."
        )
    return scene_id, stored


async def _async_wait_until_loaded(hass: HomeAssistant, scene_id: str) -> str | None:
    """Return the entity_id of a stored scene when it is loaded.

    The scenes are added in a task, which can end after the reload.
    Returns None if the scene is not loaded in time.
    """
    ent_reg = er.async_get(hass)

    @callback
    def loaded_entity_id() -> str | None:
        """Return the entity_id of the scene if it is loaded."""
        entity_id = ent_reg.async_get_entity_id(DOMAIN, HOMEASSISTANT_DOMAIN, scene_id)
        if entity_id is None:
            return None
        if hass.states.get(entity_id) is None and not (
            (entry := ent_reg.async_get(entity_id)) and entry.disabled
        ):
            return None
        return entity_id

    if entity_id := loaded_entity_id():
        return entity_id

    loaded = asyncio.Event()

    @callback
    def state_added(_: object) -> None:
        """Check if the added state is of the scene."""
        if loaded_entity_id():
            loaded.set()

    unsub = async_track_state_added_domain(hass, DOMAIN, state_added)
    try:
        async with asyncio.timeout(_LOAD_TIMEOUT):
            await loaded.wait()
    except TimeoutError:
        return None
    finally:
        unsub()
    return loaded_entity_id()


async def _async_save(
    hass: HomeAssistant,
    scene_id: str,
    stored: dict[str, Any],
    args: dict[str, Any],
) -> ToolResult:
    """Validate and store a scene, and return the loaded scene.

    The given entities replace the stored entities. The entities to snapshot
    are added to them with their current state.
    """
    stored_entities: dict[str, Any] = stored.get(CONF_ENTITIES, {})
    entities: dict[str, Any] = dict(args.get(CONF_ENTITIES, stored_entities))
    for entity_id in args.get("snapshot_entities", ()):
        if (state := hass.states.get(entity_id)) is None:
            raise HomeAssistantError(f"Entity '{entity_id}' not found.")
        entities[entity_id] = json_loads_object(
            # An attribute named state must not hide the state
            json_dumps({**state.attributes, ATTR_STATE: state.state})
        )
    if not entities:
        raise HomeAssistantError("Set entities or snapshot_entities.")

    config: dict[str, Any] = {
        **stored,
        **{key: args[key] for key in (CONF_NAME, CONF_ICON) if key in args},
        CONF_ENTITIES: entities,
    }
    if config.get(CONF_ICON) is None:
        config.pop(CONF_ICON, None)
    # The scene editor lists a new entity on its own, not with its device
    old_metadata: dict[str, Any] = stored.get(_CONF_METADATA, {})
    config[_CONF_METADATA] = {
        entity_id: old_metadata.get(entity_id, {"entity_only": True})
        for entity_id in entities
        if entity_id in old_metadata or entity_id not in stored_entities
    }

    error: probatio.Invalid | HomeAssistantError | None = None
    try:
        await _get_view(hass).async_save_config(hass, scene_id, config)
    except (probatio.Invalid, HomeAssistantError) as err:
        error = err
    if error is not None:
        raise HomeAssistantError(humanize_validation_errors(config, error))

    result: JsonObjectType = {
        "config": json_loads_object(json_dumps({CONF_ID: scene_id, **config}))
    }
    if (entity_id := await _async_wait_until_loaded(hass, scene_id)) is None:
        result["warning"] = (
            "The scene is stored but it is not loaded. Use "
            "system_log__get_entries to find the cause."
        )
    else:
        result["entity_id"] = entity_id
    return ToolResult(data=result)


_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())
_ENTITIES_DESCRIPTION = (
    "The state that the scene sets on each entity, by entity_id. A state like "
    "'on', or an object with the state and attributes, like "
    "{'state': 'on', 'brightness': 128}."
)
_SNAPSHOT_DESCRIPTION = (
    "The entity_ids of entities to store in the scene with the state and "
    "attributes that they have now."
)


class CreateSceneTool(Tool):
    """LLM Tool to create a scene."""

    name = "scene__create_scene"
    title = "Create scene"
    description = (
        "Create a scene from the given states, from the current states of "
        "entities, or from both. Read the scenes guide with llm__get_guide first. "
        "Returns the entity_id and the configuration of the new scene."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(CONF_NAME): _NON_EMPTY_STRING,
            probatio.Optional(
                CONF_ICON, description="The icon, like 'mdi:movie'."
            ): probatio.All(str, cv.icon),
            probatio.Optional(CONF_ENTITIES, description=_ENTITIES_DESCRIPTION): dict,
            probatio.Optional("snapshot_entities", description=_SNAPSHOT_DESCRIPTION): [
                cv.entity_id
            ],
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Create the scene."""
        args = self.parameters(tool_input.tool_args)
        return await _async_save(hass, uuid.uuid4().hex, {}, args)


class UpdateSceneTool(Tool):
    """LLM Tool to update a scene."""

    name = "scene__update_scene"
    title = "Update scene"
    description = (
        "Update a scene. The name and the icon only change when given. The given "
        "entities replace all entities of the scene: get them with "
        "scene__get_config first. The entities to snapshot are added to the "
        "scene, or get their current state if they are in it. Only scenes made "
        "in Home Assistant can be changed, not scenes that come from an "
        "integration. Returns the new configuration."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the scene."
            ): cv.entity_domain(DOMAIN),
            probatio.Optional(CONF_NAME): _NON_EMPTY_STRING,
            probatio.Optional(
                CONF_ICON, description="The icon, like 'mdi:movie'. null removes it."
            ): probatio.Any(None, probatio.All(str, cv.icon)),
            probatio.Optional(CONF_ENTITIES, description=_ENTITIES_DESCRIPTION): dict,
            probatio.Optional("snapshot_entities", description=_SNAPSHOT_DESCRIPTION): [
                cv.entity_id
            ],
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Update the scene."""
        args = self.parameters(tool_input.tool_args)
        scene_id, stored = await _async_get_stored(hass, args["entity_id"])
        stored.pop(CONF_ID, None)
        return await _async_save(hass, scene_id, stored, args)


class DeleteSceneTool(Tool):
    """LLM Tool to delete a scene."""

    name = "scene__delete_scene"
    title = "Delete scene"
    description = (
        "Delete a scene. This cannot be undone. Automations, scripts and "
        "dashboards that use the scene are not changed. Only scenes made in Home "
        "Assistant can be deleted, not scenes that come from an integration. "
        "Returns the deleted configuration."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the scene."
            ): cv.entity_domain(DOMAIN),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Delete the scene."""
        entity_id: str = self.parameters(tool_input.tool_args)["entity_id"]
        scene_id, stored = await _async_get_stored(hass, entity_id)
        await _get_view(hass).async_delete_config(hass, scene_id)
        return ToolResult(
            data={
                "entity_id": entity_id,
                "deleted_config": json_loads_object(json_dumps(stored)),
            }
        )


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the scene LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    if async_get_edit_config_view(hass, DOMAIN) is None:
        return LLMTools(tools=[ListScenesTool(), GetConfigTool()])
    return LLMTools(
        tools=[
            ListScenesTool(),
            GetConfigTool(),
            CreateSceneTool(),
            UpdateSceneTool(),
            DeleteSceneTool(),
        ],
        guides=[_GUIDE],
    )
