"""LLM tools for the Lovelace integration."""

from copy import deepcopy
import hashlib
from pathlib import Path
from typing import Any, override

import probatio

from homeassistant.components.llm import LLMGuide, LLMTools
from homeassistant.const import CONF_ICON
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import collection, config_validation as cv
from homeassistant.helpers.json import json_bytes_sorted, json_dumps
from homeassistant.helpers.llm import (
    LLM_API_HOME_ASSISTANT,
    LLMContext,
    Tool,
    ToolAnnotations,
    ToolInput,
    ToolResult,
)
from homeassistant.util.json import JsonObjectType, JsonValueType, json_loads

from . import _validate_url_slug
from .const import (
    CONF_REQUIRE_ADMIN,
    CONF_SHOW_IN_SIDEBAR,
    CONF_TITLE,
    CONF_URL_PATH,
    DOMAIN,
    LOVELACE_DATA,
    MODE_STORAGE,
    ConfigNotFound,
)
from .dashboard import DashboardsCollection, LovelaceConfig
from .resources import ResourceStorageCollection

# A configuration with more characters is returned as an outline
_MAX_CONFIG_SIZE = 20000
_MAX_OPERATIONS = 100
_GUIDE = LLMGuide(
    topic="dashboards",
    description=(
        "The views, sections, cards and badges of a dashboard, design rules, and "
        "how to change a part of a dashboard."
    ),
    path=Path(__file__).parent / "llm_guide.md",
)
_CONF_STRATEGY = "strategy"
_CONF_VIEWS = "views"

_NON_EMPTY_STRING = probatio.All(str, probatio.Strip, probatio.NonEmpty())
_URL_PATH_DESCRIPTION = (
    "The url_path of the dashboard. Use lovelace__list_dashboards to find it."
)
_CONFIG_DESCRIPTION = (
    "The configuration of the dashboard: an object with views, or with a strategy."
)
_CONFIG_CHANGED = (
    "The configuration changed since it was read. Get it again with "
    "lovelace__get_config, and check that the change is still correct."
)


@callback
def _get_dashboard(hass: HomeAssistant, url_path: str) -> LovelaceConfig:
    """Return a dashboard."""
    dashboards = hass.data[LOVELACE_DATA].dashboards
    if (dashboard := dashboards.get(url_path)) is None:
        if url_path != DOMAIN:
            raise HomeAssistantError(
                f"Dashboard '{url_path}' not found. Use lovelace__list_dashboards "
                "to find the url_path."
            )
        # The default dashboard has no settings until it has a configuration
        dashboard = dashboards[None]
    return dashboard


@callback
def _get_storage_dashboard(hass: HomeAssistant, url_path: str) -> LovelaceConfig:
    """Return a dashboard which can be changed."""
    dashboard = _get_dashboard(hass, url_path)
    if dashboard.mode != MODE_STORAGE:
        raise HomeAssistantError(
            f"Dashboard '{url_path}' is defined in YAML, so it can't be changed."
        )
    return dashboard


@callback
def _get_collection_item(
    hass: HomeAssistant, url_path: str
) -> tuple[DashboardsCollection, str]:
    """Return the collection of the dashboards and the ID of a dashboard in it."""
    dashboard = _get_storage_dashboard(hass, url_path)
    dashboards_collection = hass.data[LOVELACE_DATA].dashboards_collection
    if dashboards_collection is None:
        raise HomeAssistantError("Dashboards can't be changed in recovery mode.")
    if dashboard.config is None:
        raise HomeAssistantError(
            "The default dashboard has no settings and can't be deleted until it "
            "has a configuration."
        )
    return dashboards_collection, dashboard.config["id"]


def _config_hash(config: dict[str, Any]) -> str:
    """Return a hash which changes when the configuration changes."""
    return hashlib.sha256(json_bytes_sorted(config)).hexdigest()[:16]


async def _async_load(dashboard: LovelaceConfig) -> dict[str, Any] | None:
    """Return the configuration of a dashboard, None if it is generated."""
    try:
        return await dashboard.async_load(False)
    except ConfigNotFound:
        return None


async def _async_format_dashboard(
    url_path: str, dashboard: LovelaceConfig
) -> JsonObjectType:
    """Format the settings and a summary of a dashboard for LLM consumption."""
    result: JsonObjectType = {CONF_URL_PATH: url_path, "mode": dashboard.mode}
    if settings := dashboard.config:
        result[CONF_TITLE] = settings[CONF_TITLE]
        if icon := settings.get(CONF_ICON):
            result[CONF_ICON] = icon
        result[CONF_SHOW_IN_SIDEBAR] = settings[CONF_SHOW_IN_SIDEBAR]
        result[CONF_REQUIRE_ADMIN] = settings[CONF_REQUIRE_ADMIN]
    try:
        config = await _async_load(dashboard)
    except HomeAssistantError as err:
        result["error"] = str(err)
        return result
    if config is None:
        if dashboard.mode == MODE_STORAGE:
            result["generated"] = True
        else:
            result["error"] = "The YAML file of the dashboard was not found."
    elif isinstance(strategy := config.get(_CONF_STRATEGY), dict):
        result[_CONF_STRATEGY] = strategy.get("type")
    else:
        result[_CONF_VIEWS] = len(config.get(_CONF_VIEWS, []))
    return result


def _outline(config: dict[str, Any]) -> JsonObjectType:
    """Return the views of a configuration without their content."""
    views: list[JsonValueType] = []
    for index, view in enumerate(config.get(_CONF_VIEWS, [])):
        item: JsonObjectType = {
            "pointer": f"/{_CONF_VIEWS}/{index}",
            "size": len(json_dumps(view)),
        }
        if isinstance(view, dict):
            for key in ("title", "path", "type", "subview"):
                if key in view:
                    item[key] = view[key]
            for key in ("badges", "sections", "cards"):
                if isinstance(value := view.get(key), list):
                    item[key] = len(value)
        views.append(item)
    return {
        **{key: value for key, value in config.items() if key != _CONF_VIEWS},
        _CONF_VIEWS: views,
    }


def _validate_config(config: Any) -> dict[str, Any]:
    """Validate that a configuration has a strategy or views."""
    if not isinstance(config, dict):
        raise HomeAssistantError("The configuration must be an object.")
    if _CONF_STRATEGY in config:
        if _CONF_VIEWS in config:
            raise HomeAssistantError(
                "The configuration has a strategy, so it can't have views. Remove "
                "the strategy to set the views."
            )
        strategy = config[_CONF_STRATEGY]
        if not isinstance(strategy, dict) or not isinstance(strategy.get("type"), str):
            raise HomeAssistantError("The strategy must be an object with a type.")
        return config
    views = config.get(_CONF_VIEWS)
    if not isinstance(views, list) or not all(isinstance(view, dict) for view in views):
        raise HomeAssistantError(
            "The configuration must have views, a list of objects, or a strategy."
        )
    return config


def _parse_pointer(pointer: str) -> list[str]:
    """Return the reference tokens of a JSON Pointer (RFC 6901)."""
    if not pointer:
        return []
    if not pointer.startswith("/"):
        raise ValueError(f"the pointer '{pointer}' must be empty or start with '/'")
    return [
        token.replace("~1", "/").replace("~0", "~") for token in pointer[1:].split("/")
    ]


def _index(items: list[Any], token: str, *, allow_end: bool = False) -> int:
    """Return the index in a list that a reference token points to."""
    if allow_end and token == "-":
        return len(items)
    if not (token.isascii() and token.isdecimal()) or (
        len(token) > 1 and token.startswith("0")
    ):
        raise ValueError(f"'{token}' is not an index of a list")
    index = int(token)
    if index > len(items) - (0 if allow_end else 1):
        raise ValueError(f"index {index} is out of range, the list has {len(items)}")
    return index


def _resolve(document: Any, tokens: list[str]) -> Any:
    """Return the value that reference tokens point to."""
    for token in tokens:
        if isinstance(document, list):
            document = document[_index(document, token)]
        elif isinstance(document, dict) and token in document:
            document = document[token]
        else:
            raise ValueError(f"'{token}' not found")
    return document


def _add(document: Any, tokens: list[str], value: Any) -> Any:
    """Add a value to a document and return the document."""
    if not tokens:
        return value
    parent = _resolve(document, tokens[:-1])
    if isinstance(parent, list):
        parent.insert(_index(parent, tokens[-1], allow_end=True), value)
        return document
    if isinstance(parent, dict):
        parent[tokens[-1]] = value
        return document
    raise ValueError(f"'{tokens[-1]}' can't be added to a value")


def _remove(document: Any, tokens: list[str]) -> Any:
    """Remove a value from a document and return the value."""
    if not tokens:
        raise ValueError("the whole configuration can't be removed")
    parent = _resolve(document, tokens[:-1])
    if isinstance(parent, dict):
        if tokens[-1] not in parent:
            raise ValueError(f"'{tokens[-1]}' not found")
        return parent.pop(tokens[-1])
    if isinstance(parent, list):
        return parent.pop(_index(parent, tokens[-1]))
    raise ValueError(f"'{tokens[-1]}' not found")


def _apply_operation(document: Any, operation: dict[str, Any]) -> Any:
    """Apply a JSON Patch operation (RFC 6902) and return the document."""
    op: str = operation["op"]
    tokens = _parse_pointer(operation["path"])
    if op in ("add", "replace", "test") and "value" not in operation:
        raise ValueError("the operation needs a value")
    if op in ("move", "copy") and "from" not in operation:
        raise ValueError("the operation needs from")

    if op == "add":
        return _add(document, tokens, operation["value"])
    if op == "remove":
        _remove(document, tokens)
        return document
    if op == "replace":
        if not tokens:
            return operation["value"]
        parent = _resolve(document, tokens[:-1])
        # Raises if there is no value to replace
        _resolve(parent, tokens[-1:])
        parent[int(tokens[-1]) if isinstance(parent, list) else tokens[-1]] = operation[
            "value"
        ]
        return document
    if op == "test":
        if _resolve(document, tokens) != operation["value"]:
            raise ValueError("the value is not equal")
        return document

    from_tokens = _parse_pointer(operation["from"])
    if op == "copy":
        return _add(document, tokens, deepcopy(_resolve(document, from_tokens)))
    if tokens[: len(from_tokens)] == from_tokens and tokens != from_tokens:
        raise ValueError("a value can't be moved into itself")
    return _add(document, tokens, _remove(document, from_tokens))


class ListDashboardsTool(Tool):
    """LLM Tool to list the dashboards."""

    name = "lovelace__list_dashboards"
    title = "List dashboards"
    description = (
        "List the dashboards with their settings and the number of views, or the "
        "strategy that generates the views. The default dashboard has the "
        "url_path 'lovelace'. A dashboard with generated true has no "
        "configuration: Home Assistant generates it. A dashboard with the mode "
        "yaml can't be changed."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the dashboards."""
        dashboards = hass.data[LOVELACE_DATA].dashboards
        result: list[JsonValueType] = [
            await _async_format_dashboard(url_path or DOMAIN, dashboard)
            for url_path, dashboard in dashboards.items()
            # A dashboard with the url_path of the default dashboard replaces it
            if url_path is not None or DOMAIN not in dashboards
        ]
        return ToolResult(data={"dashboards": result})


class GetConfigTool(Tool):
    """LLM Tool to get the configuration of a dashboard."""

    name = "lovelace__get_config"
    title = "Get dashboard configuration"
    description = (
        "Get the configuration of a dashboard: its views with their badges, "
        "sections and cards, or its strategy. Returns the config_hash that "
        "lovelace__patch_config needs. A large configuration is returned as an "
        "outline of its views: get a part with the pointer."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH, description=_URL_PATH_DESCRIPTION
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                "pointer",
                description=(
                    "JSON Pointer to the part of the configuration to return, like "
                    "'/views/0' or '/views/0/sections/1/cards/2'. The default is "
                    "the whole configuration."
                ),
                default="",
            ): str,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the configuration of the dashboard."""
        args = self.parameters(tool_input.tool_args)
        url_path: str = args[CONF_URL_PATH]
        pointer: str = args["pointer"]
        dashboard = _get_dashboard(hass, url_path)
        result: JsonObjectType = {CONF_URL_PATH: url_path, "mode": dashboard.mode}
        if (config := await _async_load(dashboard)) is None:
            result["generated"] = True
            result["instructions"] = (
                "The dashboard has no configuration: Home Assistant generates it. "
                "Store a configuration with lovelace__save_config to replace it."
            )
            return ToolResult(data=result)

        result["config_hash"] = _config_hash(config)
        if pointer:
            try:
                part = _resolve(config, _parse_pointer(pointer))
            except ValueError as err:
                raise HomeAssistantError(f"Pointer '{pointer}': {err}.") from err
            result["pointer"] = pointer
            result["config"] = json_loads(json_dumps(part))
        elif len(config_json := json_dumps(config)) > _MAX_CONFIG_SIZE:
            result["outline"] = _outline(config)
            result["instructions"] = (
                f"The configuration has {len(config_json)} characters, which is "
                "too large to return at once. Get a view with its pointer."
            )
        else:
            result["config"] = json_loads(config_json)
        return ToolResult(data=result)


class SaveConfigTool(Tool):
    """LLM Tool to replace the configuration of a dashboard."""

    name = "lovelace__save_config"
    title = "Save dashboard configuration"
    description = (
        "Replace the whole configuration of a dashboard. Read the dashboards "
        "guide with llm__get_guide first. To change a part of a configuration, "
        "use lovelace__patch_config. The previous configuration is lost. Returns "
        "the new config_hash."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH, description=_URL_PATH_DESCRIPTION
            ): _NON_EMPTY_STRING,
            probatio.Required("config", description=_CONFIG_DESCRIPTION): dict,
            probatio.Optional(
                "config_hash",
                description=(
                    "The config_hash of lovelace__get_config. If given, the "
                    "configuration is only stored when it did not change since."
                ),
            ): str,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Replace the configuration of the dashboard."""
        args = self.parameters(tool_input.tool_args)
        url_path: str = args[CONF_URL_PATH]
        dashboard = _get_storage_dashboard(hass, url_path)
        new_config = _validate_config(args["config"])
        if "config_hash" in args:
            config = await _async_load(dashboard)
            if config is None or _config_hash(config) != args["config_hash"]:
                raise HomeAssistantError(_CONFIG_CHANGED)
        await dashboard.async_save(new_config)
        return ToolResult(
            data={CONF_URL_PATH: url_path, "config_hash": _config_hash(new_config)}
        )


_OPERATION_SCHEMA = probatio.Schema(
    {
        probatio.Required("op"): probatio.In(
            ["add", "remove", "replace", "move", "copy", "test"]
        ),
        probatio.Required(
            "path", description="JSON Pointer to the value that the operation is on."
        ): str,
        probatio.Optional(
            "from", description="For move and copy: JSON Pointer to the source."
        ): str,
        probatio.Optional(
            "value", description="For add, replace and test: the value."
        ): object,
    }
)


class PatchConfigTool(Tool):
    """LLM Tool to change parts of the configuration of a dashboard."""

    name = "lovelace__patch_config"
    title = "Patch dashboard configuration"
    description = (
        "Change parts of the configuration of a dashboard with JSON Patch "
        "operations (RFC 6902). Paths are JSON Pointers, like "
        "'/views/0/sections/1/cards/2'. To add to the end of a list, use '-' as "
        "the index: '/views/0/sections/0/cards/-'. The operations are applied in "
        "order, so a removal changes the indexes for the operations after it. "
        "Nothing is stored if an operation fails. Read the dashboards guide with "
        "llm__get_guide first. Returns the new config_hash."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH, description=_URL_PATH_DESCRIPTION
            ): _NON_EMPTY_STRING,
            probatio.Required(
                "config_hash",
                description=(
                    "The config_hash of lovelace__get_config. The operations are "
                    "only applied when the configuration did not change since."
                ),
            ): str,
            probatio.Required("operations"): probatio.All(
                [_OPERATION_SCHEMA], probatio.Length(min=1, max=_MAX_OPERATIONS)
            ),
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Change parts of the configuration of the dashboard."""
        args = self.parameters(tool_input.tool_args)
        url_path: str = args[CONF_URL_PATH]
        dashboard = _get_storage_dashboard(hass, url_path)
        config = await _async_load(dashboard)
        if config is None or _config_hash(config) != args["config_hash"]:
            raise HomeAssistantError(_CONFIG_CHANGED)

        new_config: Any = deepcopy(config)
        for number, operation in enumerate(args["operations"], start=1):
            try:
                new_config = _apply_operation(new_config, operation)
            except ValueError as err:
                raise HomeAssistantError(
                    f"Operation {number} ({operation['op']} '{operation['path']}') "
                    f"failed: {err}. No changes were stored."
                ) from err
        _validate_config(new_config)

        result: JsonObjectType = {CONF_URL_PATH: url_path, "changed": False}
        if new_config != config:
            await dashboard.async_save(new_config)
            result["changed"] = True
        result["config_hash"] = _config_hash(new_config)
        return ToolResult(data=result)


_DASHBOARD_SETTINGS = {
    probatio.Optional(
        CONF_SHOW_IN_SIDEBAR, description="Show the dashboard in the sidebar."
    ): probatio.All(probatio.Boolean(), bool),
    probatio.Optional(
        CONF_REQUIRE_ADMIN,
        description="Only show the dashboard to administrators.",
    ): probatio.All(probatio.Boolean(), bool),
}


class CreateDashboardTool(Tool):
    """LLM Tool to create a dashboard."""

    name = "lovelace__create_dashboard"
    title = "Create dashboard"
    description = (
        "Create a dashboard. Without a configuration, Home Assistant generates "
        "the content of the dashboard until a configuration is stored. Read the "
        "dashboards guide with llm__get_guide first. Returns the settings of the "
        "new dashboard."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=False, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH,
                description=(
                    "The path of the dashboard in the URL, like 'energy-overview'. "
                    "Lowercase letters, digits and hyphens, with at least one "
                    "hyphen."
                ),
            ): probatio.All(str, _validate_url_slug),
            probatio.Required(
                CONF_TITLE, description="The name in the sidebar."
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                CONF_ICON, description="The icon in the sidebar, like 'mdi:flash'."
            ): probatio.All(str, cv.icon),
            **_DASHBOARD_SETTINGS,
            probatio.Optional("config", description=_CONFIG_DESCRIPTION): dict,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Create the dashboard."""
        settings = self.parameters(tool_input.tool_args)
        url_path: str = settings[CONF_URL_PATH]
        config = settings.pop("config", None)
        if config is not None:
            _validate_config(config)
        if url_path == DOMAIN:
            raise HomeAssistantError(
                "The url_path 'lovelace' is the default dashboard, which exists."
            )
        if (dashboards := hass.data[LOVELACE_DATA].dashboards_collection) is None:
            raise HomeAssistantError("Dashboards can't be changed in recovery mode.")
        try:
            await dashboards.async_create_item(settings)
        except probatio.Invalid as err:
            raise HomeAssistantError(str(err)) from err
        dashboard = _get_dashboard(hass, url_path)
        if config is not None:
            await dashboard.async_save(config)
        return ToolResult(
            data={"result": await _async_format_dashboard(url_path, dashboard)}
        )


class UpdateDashboardTool(Tool):
    """LLM Tool to update the settings of a dashboard."""

    name = "lovelace__update_dashboard"
    title = "Update dashboard settings"
    description = (
        "Update the settings of a dashboard: the title, the icon and where it is "
        "shown. Only the given settings change. The url_path can't change. To "
        "change the content, use lovelace__patch_config. Returns the new settings."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=True, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH, description=_URL_PATH_DESCRIPTION
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                CONF_TITLE, description="The name in the sidebar."
            ): _NON_EMPTY_STRING,
            probatio.Optional(
                CONF_ICON,
                description=(
                    "The icon in the sidebar, like 'mdi:flash'. null removes it."
                ),
            ): probatio.Any(None, probatio.All(str, cv.icon)),
            **_DASHBOARD_SETTINGS,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Update the settings of the dashboard."""
        settings = self.parameters(tool_input.tool_args)
        url_path: str = settings.pop(CONF_URL_PATH)
        dashboards, item_id = _get_collection_item(hass, url_path)
        try:
            await dashboards.async_update_item(item_id, settings)
        except (probatio.Invalid, collection.ItemNotFound) as err:
            raise HomeAssistantError(str(err)) from err
        return ToolResult(
            data={
                "result": await _async_format_dashboard(
                    url_path, _get_dashboard(hass, url_path)
                )
            }
        )


class DeleteDashboardTool(Tool):
    """LLM Tool to delete a dashboard."""

    name = "lovelace__delete_dashboard"
    title = "Delete dashboard"
    description = (
        "Delete a dashboard and its configuration. This cannot be undone: get "
        "the configuration with lovelace__get_config first if it may be needed "
        "again."
    )
    annotations = ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    integration = DOMAIN
    parameters = probatio.Schema(
        {
            probatio.Required(
                CONF_URL_PATH, description=_URL_PATH_DESCRIPTION
            ): _NON_EMPTY_STRING,
        }
    )

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Delete the dashboard."""
        url_path: str = self.parameters(tool_input.tool_args)[CONF_URL_PATH]
        dashboards, item_id = _get_collection_item(hass, url_path)
        try:
            await dashboards.async_delete_item(item_id)
        except collection.ItemNotFound as err:
            raise HomeAssistantError(str(err)) from err
        return ToolResult(data={"result": {CONF_URL_PATH: url_path}})


class ListResourcesTool(Tool):
    """LLM Tool to list the dashboard resources."""

    name = "lovelace__list_resources"
    title = "List dashboard resources"
    description = (
        "List the resources that are loaded with the dashboards: the JavaScript "
        "modules of custom cards and CSS files. A dashboard can only use a "
        "custom card when its resource is listed."
    )
    annotations = ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    integration = DOMAIN

    @override
    async def async_call(
        self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext
    ) -> ToolResult:
        """Return the dashboard resources."""
        resources = hass.data[LOVELACE_DATA].resources
        if hass.config.safe_mode:
            return ToolResult(data={"resources": []})
        if isinstance(resources, ResourceStorageCollection) and not resources.loaded:
            await resources.async_load()
            resources.loaded = True
        return ToolResult(
            data={
                "resources": [
                    {"type": resource["type"], "url": resource["url"]}
                    for resource in resources.async_items()
                ]
            }
        )


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: LLMContext, api_id: str
) -> LLMTools | None:
    """Return the Lovelace LLM tools for the Home Assistant API."""
    if api_id != LLM_API_HOME_ASSISTANT:
        return None

    return LLMTools(
        tools=[
            ListDashboardsTool(),
            GetConfigTool(),
            SaveConfigTool(),
            PatchConfigTool(),
            CreateDashboardTool(),
            UpdateDashboardTool(),
            DeleteDashboardTool(),
            ListResourcesTool(),
        ],
        guides=[_GUIDE],
    )
