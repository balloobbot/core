"""LLM tools for the script integration."""

from datetime import datetime
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import probatio

from homeassistant.components.config import (
    BaseEditConfigView,
    async_get_edit_config_view,
)
from homeassistant.components.homeassistant import async_should_expose
from homeassistant.components.llm import LLMGuide, LLMTools
from homeassistant.const import CONF_ALIAS
from homeassistant.core import HomeAssistant, callback, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    config_validation as cv,
    entity_registry as er,
    label_registry as lr,
)
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.json import json_dumps
from homeassistant.helpers.llm import (
    LLM_API_ASSIST,
    LLM_API_HOME_ASSISTANT,
    ActionTool,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.helpers.validation_errors import humanize_validation_errors
from homeassistant.util import slugify
from homeassistant.util.json import JsonObjectType, JsonValueType, json_loads_object

from .const import DOMAIN, ScriptEntityStateAttribute

if TYPE_CHECKING:
    from .entity import BaseScriptEntity

_LIMIT = 50


class ScriptTool(ActionTool):
    """LLM Tool representing a Script."""

    def __init__(
        self,
        hass: HomeAssistant,
        script_entity_id: str,
    ) -> None:
        """Init the class."""
        script_name = split_entity_id(script_entity_id)[1]

        action = script_name
        entity_registry = er.async_get(hass)
        entity_entry = entity_registry.async_get(script_entity_id)
        if entity_entry and entity_entry.unique_id:
            action = entity_entry.unique_id

        super().__init__(hass, DOMAIN, action)

        self.name = f"{DOMAIN}__{script_name}"
        # The script is named by the user, so its name is already in their
        # language.
        if state := hass.states.get(script_entity_id):
            self.title = state.name

        if entity_entry and (
            aliases := er.async_get_entity_aliases(hass, entity_entry)
        ):
            alias_text = "Aliases: " + str(sorted(aliases))
            self.description = (
                f"{self.description}. {alias_text}" if self.description else alias_text
            )


class ListScriptsTool(Tool):
    """LLM Tool to list the scripts."""

    name = "script__list_scripts"
    title = "List scripts"
    description = (
        "List the scripts, sorted by name, with their state, when they were last "
        "triggered, their description, area, category and labels. A script that is on is running now, and "
        "one that is unavailable has an error in its configuration. Returns at "
        f"most {_LIMIT} scripts per call."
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
                    "Number of scripts to skip. Use the next_offset of the "
                    "previous result."
                ),
                default=0,
            ): probatio.All(probatio.Coerce(int), probatio.Range(min=0)),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return a page of the scripts."""
        offset: int = self.parameters(tool_input.tool_args)["offset"]
        states = sorted(
            hass.states.async_all(DOMAIN),
            key=lambda state: (state.name.casefold(), state.entity_id),
        )
        component: EntityComponent[BaseScriptEntity] | None = hass.data.get(DOMAIN)
        ent_reg = er.async_get(hass)
        area_reg = ar.async_get(hass)
        cat_reg = cr.async_get(hass)
        lab_reg = lr.async_get(hass)

        scripts: list[JsonValueType] = []
        for state in states[offset : offset + _LIMIT]:
            last_triggered = state.attributes.get(
                ScriptEntityStateAttribute.LAST_TRIGGERED
            )
            script: JsonObjectType = {
                "entity_id": state.entity_id,
                "name": state.name,
                "state": state.state,
                "last_triggered": last_triggered.isoformat()
                if isinstance(last_triggered, datetime)
                else None,
            }
            if (
                component is not None
                and (entity := component.get_entity(state.entity_id)) is not None
                and entity.raw_config
                and (description := entity.raw_config.get("description"))
                not in (None, "")
            ):
                # The raw configuration is not validated, so it may hold a number
                script["description"] = str(description)
            if entry := ent_reg.async_get(state.entity_id):
                if (area_id := er.async_get_effective_area_id(hass, entry)) and (
                    area := area_reg.async_get_area(area_id)
                ):
                    script["area"] = area.name
                if (category_id := entry.categories.get(DOMAIN)) and (
                    category := cat_reg.async_get_category(
                        scope=DOMAIN, category_id=category_id
                    )
                ):
                    script["category"] = category.name
                if labels := sorted(
                    label.name
                    for label_id in entry.labels
                    if (label := lab_reg.async_get_label(label_id))
                ):
                    script["labels"] = list[JsonValueType](labels)
            scripts.append(script)

        result: JsonObjectType = {"scripts": scripts, "total": len(states)}
        if (next_offset := offset + _LIMIT) < len(states):
            result["next_offset"] = next_offset
        return ToolResult(data=result)


class GetConfigTool(Tool):
    """LLM Tool to get the configuration of a script."""

    name = "script__get_config"
    title = "Get script configuration"
    description = (
        "Get the configuration of a script: its fields and sequence of actions, or "
        "the blueprint it uses with its inputs. Use script__list_scripts or "
        "search__search to find the entity_id."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the script."
            ): cv.entity_domain(DOMAIN),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the configuration of the script."""
        entity_id: str = self.parameters(tool_input.tool_args)["entity_id"]
        component: EntityComponent[BaseScriptEntity] | None = hass.data.get(DOMAIN)
        if (
            component is None
            or (entity := component.get_entity(entity_id)) is None
            or (config := entity.raw_blueprint_inputs or entity.raw_config) is None
        ):
            raise HomeAssistantError(f"Script '{entity_id}' not found.")
        return ToolResult(
            data={
                "entity_id": entity_id,
                "config": json_loads_object(json_dumps(config)),
            }
        )


def _get_view(hass: HomeAssistant) -> BaseEditConfigView[Any]:
    """Return the view which edits the stored scripts."""
    if (view := async_get_edit_config_view(hass, DOMAIN)) is None:
        raise HomeAssistantError("Scripts can't be changed on this system.")
    return view


@callback
def _script_exists(hass: HomeAssistant, script_id: str) -> bool:
    """Return if a script with this ID is loaded or registered."""
    return (
        hass.states.get(f"{DOMAIN}.{script_id}") is not None
        or er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, script_id) is not None
    )


@callback
def _get_script_id(hass: HomeAssistant, entity_id: str) -> str:
    """Return the ID of the script, which is the key of its stored config."""
    if (entry := er.async_get(hass).async_get(entity_id)) is None or (
        entry.platform != DOMAIN
    ):
        raise HomeAssistantError(f"Script '{entity_id}' not found.")
    return entry.unique_id


async def _async_save(
    hass: HomeAssistant, script_id: str, config: dict[str, Any]
) -> ToolResult:
    """Validate and store the config of a script, and return the loaded script."""
    error: probatio.Invalid | HomeAssistantError | None = None
    try:
        await _get_view(hass).async_save_config(hass, script_id, config)
    except (probatio.Invalid, HomeAssistantError) as err:
        error = err
    if error is not None:
        raise HomeAssistantError(humanize_validation_errors(config, error))

    result: JsonObjectType = {"script_id": script_id}
    entity_id = er.async_get(hass).async_get_entity_id(DOMAIN, DOMAIN, script_id)
    if entity_id is None or (state := hass.states.get(entity_id)) is None:
        result["warning"] = (
            "The script is stored but it is not loaded. Use "
            "system_log__get_entries to find the cause."
        )
        return ToolResult(data=result)
    result["entity_id"] = entity_id
    result["state"] = state.state
    return ToolResult(data=result)


_GUIDE = LLMGuide(
    topic="scripts",
    description=(
        "The configuration of a script, its steps, conditions and fields, and "
        "how to run and debug a script."
    ),
    path=Path(__file__).parent / "llm_guide.md",
)
_NOT_STORED = (
    "Script '{entity_id}' is defined in YAML that the Home Assistant UI can't "
    "edit, so it can't be changed."
)
_CONFIG_DESCRIPTION = (
    "The configuration of the script: alias, sequence, and optionally "
    "description, icon, mode, max, fields and variables. Or alias and "
    "use_blueprint with the path and the input of a script blueprint."
)


class CreateScriptTool(Tool):
    """LLM Tool to create a script."""

    name = "script__create_script"
    title = "Create script"
    description = (
        "Create a script. The configuration is validated before it is stored, "
        "and all errors are returned. Read the scripts guide with "
        "llm__get_guide first. Returns the entity_id of the new script."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required("config", description=_CONFIG_DESCRIPTION): dict,
            probatio.Optional(
                "script_id",
                description=(
                    "The ID of the script, which makes its entity_id "
                    "script.<script_id>. Only lowercase letters, digits and "
                    "underscores. The default is made from the alias."
                ),
            ): cv.slug,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Create the script."""
        args = self.parameters(tool_input.tool_args)
        config: dict[str, Any] = args["config"]
        view = _get_view(hass)

        async def exists(script_id: str) -> bool:
            """Return if the ID is in use."""
            return (
                _script_exists(hass, script_id)
                or await view.async_get_config(hass, script_id) is not None
            )

        script_id: str
        if "script_id" in args:
            script_id = args["script_id"]
            if await exists(script_id):
                raise HomeAssistantError(
                    f"A script with the ID '{script_id}' exists. Use "
                    "script__update_script to change it."
                )
        else:
            if not (
                isinstance(alias := config.get(CONF_ALIAS), str)
                and (base_id := slugify(alias))
            ):
                raise HomeAssistantError(
                    "Set an alias in the configuration, or set script_id."
                )
            script_id = base_id
            tries = 1
            while await exists(script_id):
                tries += 1
                script_id = f"{base_id}_{tries}"

        return await _async_save(hass, script_id, config)


class UpdateScriptTool(Tool):
    """LLM Tool to replace the configuration of a script."""

    name = "script__update_script"
    title = "Update script"
    description = (
        "Replace the whole configuration of a script. Get the current "
        "configuration with script__get_config, change it, and give the complete "
        "result. The configuration is validated before it is stored, and all "
        "errors are returned. A script that is running is stopped. Only scripts "
        "that the Home Assistant UI can edit can be changed."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the script."
            ): cv.entity_domain(DOMAIN),
            probatio.Required("config", description=_CONFIG_DESCRIPTION): dict,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Replace the configuration of the script."""
        args = self.parameters(tool_input.tool_args)
        entity_id: str = args["entity_id"]
        script_id = _get_script_id(hass, entity_id)
        if await _get_view(hass).async_get_config(hass, script_id) is None:
            raise HomeAssistantError(_NOT_STORED.format(entity_id=entity_id))
        return await _async_save(hass, script_id, args["config"])


class DeleteScriptTool(Tool):
    """LLM Tool to delete a script."""

    name = "script__delete_script"
    title = "Delete script"
    description = (
        "Delete a script. This cannot be undone. Automations, scripts and "
        "dashboards that use the script are not changed. Returns the deleted "
        "configuration. Only scripts that the Home Assistant UI can edit can be "
        "deleted."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                "entity_id", description="The entity_id of the script."
            ): cv.entity_domain(DOMAIN),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Delete the script."""
        entity_id: str = self.parameters(tool_input.tool_args)["entity_id"]
        script_id = _get_script_id(hass, entity_id)
        deleted = await _get_view(hass).async_delete_config(hass, script_id)
        if deleted is None:
            raise HomeAssistantError(_NOT_STORED.format(entity_id=entity_id))
        return ToolResult(
            data={
                "entity_id": entity_id,
                "deleted_config": json_loads_object(json_dumps(deleted)),
            }
        )


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the script list tool, or a tool for each exposed script for Assist."""
    if api_id == LLM_API_HOME_ASSISTANT:
        if async_get_edit_config_view(hass, DOMAIN) is None:
            return LLMTools(tools=[ListScriptsTool(), GetConfigTool()])
        return LLMTools(
            tools=[
                ListScriptsTool(),
                GetConfigTool(),
                CreateScriptTool(),
                UpdateScriptTool(),
                DeleteScriptTool(),
            ],
            guides=[_GUIDE],
        )
    if api_id != LLM_API_ASSIST:
        return None

    tools: list[Tool] = [
        ScriptTool(hass, state.entity_id)
        for state in sorted(hass.states.async_all(DOMAIN), key=attrgetter("name"))
        if async_should_expose(hass, llm_context.assistant, state.entity_id)
    ]
    if not tools:
        return None
    return LLMTools(tools=tools)
