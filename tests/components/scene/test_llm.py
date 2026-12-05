"""Tests for the scene LLM tools."""

from collections.abc import AsyncGenerator
import re
from typing import Any
from unittest.mock import ANY, patch

import probatio
import pytest
from pytest_homeassistant.common import MockUser

from homeassistant.components import config, llm as llm_component
from homeassistant.components.config import scene as config_scene
from homeassistant.components.scene import DOMAIN, Scene
from homeassistant.components.scene.const import DATA_COMPONENT
from homeassistant.components.scene.llm import (
    CreateSceneTool,
    DeleteSceneTool,
    GetConfigTool,
    ListScenesTool,
    UpdateSceneTool,
    async_get_tools,
)
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    entity_registry as er,
    label_registry as lr,
    llm,
)
from homeassistant.setup import async_setup_component
from homeassistant.util.json import JsonObjectType

from tests.components.config.conftest import mock_config_store

EXPECTED_SCENES = [
    {"entity_id": "scene.bedtime", "name": "Bedtime", "last_activated": None},
    {
        "entity_id": "scene.broken",
        "name": "Broken",
        "last_activated": None,
        "available": False,
    },
    {
        "entity_id": "scene.movie_night",
        "name": "Movie night",
        "last_activated": "2026-11-24T12:00:00+00:00",
        "area": "Living room",
        "category": "Evening",
        "labels": ["Cozy", "TV"],
    },
]


@pytest.fixture
def llm_context() -> llm.LLMContext:
    """Return an LLM context."""
    return llm.LLMContext(
        platform="test",
        context=None,
        language="*",
        assistant="conversation",
        device_id=None,
    )


@pytest.fixture
async def setup_scenes(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    category_registry: cr.CategoryRegistry,
    entity_registry: er.EntityRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    """Set up an activated scene, a scene never activated and an unavailable one."""
    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: [
                {
                    "id": "movie",
                    "name": "Movie night",
                    "icon": "mdi:movie",
                    "entities": {"light.tv": {"state": "on", "brightness": 50}},
                },
                {"name": "Bedtime", "entities": {"light.tv": "off"}},
            ]
        },
    )
    await hass.async_block_till_done()
    entity_registry.async_update_entity(
        "scene.movie_night",
        area_id=area_registry.async_create("Living room").id,
        categories={
            DOMAIN: category_registry.async_create(
                scope=DOMAIN, name="Evening"
            ).category_id
        },
        labels={label_registry.async_create(name).label_id for name in ("TV", "Cozy")},
    )
    await hass.services.async_call(
        DOMAIN, "turn_on", {"entity_id": "scene.movie_night"}, blocking=True
    )
    hass.states.async_set(
        "scene.broken", STATE_UNAVAILABLE, {"friendly_name": "Broken"}
    )


async def _call(
    hass: HomeAssistant, llm_context: llm.LLMContext, tool_args: JsonObjectType
) -> JsonObjectType:
    """Call the tool and return its result."""
    tool = ListScenesTool()
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, tool_args), llm_context
    )
    assert result.error is False
    return result.data


async def test_async_get_tools(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test the tool is only provided for the Home Assistant API."""
    assert async_get_tools(hass, llm_context, llm.LLM_API_ASSIST) is None

    tools = async_get_tools(hass, llm_context, llm.LLM_API_HOME_ASSISTANT)
    assert tools is not None
    assert [tool.name for tool in tools.tools] == [
        "scene__list_scenes",
        "scene__get_config",
    ]


@pytest.mark.freeze_time("2026-11-24 12:00:00+00:00")
@pytest.mark.usefixtures("setup_scenes")
async def test_list_scenes(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test listing the scenes sorted by name."""
    assert await _call(hass, llm_context, {}) == {
        "scenes": EXPECTED_SCENES,
        "total": 3,
    }


@pytest.mark.freeze_time("2026-11-24 12:00:00+00:00")
@pytest.mark.usefixtures("setup_scenes")
async def test_list_scenes_pages(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test the next_offset points to the next page."""
    with patch("homeassistant.components.scene.llm._LIMIT", 2):
        first = await _call(hass, llm_context, {})
        second = await _call(hass, llm_context, {"offset": first["next_offset"]})

    assert first == {"scenes": EXPECTED_SCENES[:2], "total": 3, "next_offset": 2}
    assert second == {"scenes": EXPECTED_SCENES[2:], "total": 3}


@pytest.mark.parametrize("offset", [-1, "first"])
async def test_invalid_offset(
    hass: HomeAssistant, llm_context: llm.LLMContext, offset: object
) -> None:
    """Test an invalid offset is rejected by the schema."""
    tool = ListScenesTool()
    with pytest.raises(probatio.Invalid):
        await tool.async_call(
            hass, llm.ToolInput(tool.name, {"offset": offset}), llm_context
        )


async def test_call_through_api(
    hass: HomeAssistant, hass_admin_user: MockUser, llm_context: llm.LLMContext
) -> None:
    """Test the tool is available through the Home Assistant API."""
    assert await async_setup_component(hass, DOMAIN, {})
    assert await async_setup_component(hass, "llm", {})
    llm_context.context = Context(user_id=hass_admin_user.id)

    api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)
    tool = next(tool for tool in api.tools if tool.name == "scene__list_scenes")
    assert tool.integration == DOMAIN
    assert await api.async_call_tool(llm.ToolInput(tool.name, {})) == llm.ToolResult(
        data={"scenes": [], "total": 0}
    )


@pytest.mark.usefixtures("setup_scenes")
async def test_get_config(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test getting the configuration of a scene made in Home Assistant."""
    tool = GetConfigTool()
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"entity_id": "scene.movie_night"}), llm_context
    )

    assert result == llm.ToolResult(
        data={
            "entity_id": "scene.movie_night",
            "config": {
                "name": "Movie night",
                "id": "movie",
                "icon": "mdi:movie",
                "entities": {"light.tv": {"state": "on", "brightness": 50}},
            },
        }
    )


@pytest.mark.usefixtures("setup_scenes")
async def test_get_config_attribute_named_state(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test an attribute named state does not hide the state the scene sets."""
    hass.states.async_set("sensor.mode", "eco", {"state": "attribute"})
    await hass.services.async_call(
        DOMAIN,
        "create",
        {"scene_id": "snapshot", "snapshot_entities": ["sensor.mode"]},
        blocking=True,
    )
    tool = GetConfigTool()
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"entity_id": "scene.snapshot"}), llm_context
    )

    assert result.data["config"]["entities"]["sensor.mode"]["state"] == "eco"


class _IntegrationScene(Scene):
    """A scene that comes from an integration."""

    _attr_name = "Hue scene"

    def activate(self, **kwargs: object) -> None:
        """Activate the scene."""


@pytest.mark.usefixtures("setup_scenes")
async def test_get_config_of_integration_scene(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test a scene that comes from an integration has no configuration."""
    await hass.data[DATA_COMPONENT].async_add_entities([_IntegrationScene()])
    tool = GetConfigTool()
    with pytest.raises(HomeAssistantError, match="comes from an integration"):
        await tool.async_call(
            hass,
            llm.ToolInput(tool.name, {"entity_id": "scene.hue_scene"}),
            llm_context,
        )


@pytest.mark.parametrize(
    ("entity_id", "error"),
    [
        ("scene.broken", HomeAssistantError),
        ("scene.unknown", HomeAssistantError),
        ("light.tv", probatio.Invalid),
    ],
)
@pytest.mark.usefixtures("setup_scenes")
async def test_get_config_not_found(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    entity_id: str,
    error: type[Exception],
) -> None:
    """Test an unknown scene or another domain is rejected."""
    tool = GetConfigTool()
    with pytest.raises(error):
        await tool.async_call(
            hass, llm.ToolInput(tool.name, {"entity_id": entity_id}), llm_context
        )


STORED_SCENES = [
    {
        "id": "movie",
        "name": "Movie night",
        "icon": "mdi:movie",
        "entities": {
            "light.tv": {"state": "on", "brightness": 50},
            "light.ceiling": "off",
        },
        "metadata": {"light.tv": {"entity_only": True}},
    },
    {"id": "bedtime", "name": "Bedtime", "entities": {"light.tv": "off"}},
]


@pytest.fixture
async def scenes_yaml(hass: HomeAssistant) -> AsyncGenerator[dict[str, Any]]:
    """Set up the scene editor with the scenes of scenes.yaml loaded."""
    with mock_config_store({"scenes.yaml": STORED_SCENES}) as store:
        assert await async_setup_component(hass, DOMAIN, {DOMAIN: STORED_SCENES})
        with patch.object(config, "SECTIONS", [config_scene]):
            assert await async_setup_component(hass, "config", {})
        await hass.async_block_till_done()
        yield store


async def _call_tool(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool: llm.Tool,
    tool_args: JsonObjectType,
) -> JsonObjectType:
    """Call the tool and return its result."""
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, tool_args), llm_context
    )
    assert result.error is False
    return result.data


@pytest.mark.usefixtures("scenes_yaml")
async def test_async_get_tools_with_editor(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test the tools that change scenes need the scene editor."""
    tools = async_get_tools(hass, llm_context, llm.LLM_API_HOME_ASSISTANT)
    assert tools is not None
    assert [tool.name for tool in tools.tools] == [
        "scene__list_scenes",
        "scene__get_config",
        "scene__create_scene",
        "scene__update_scene",
        "scene__delete_scene",
    ]


async def test_create_scene(
    hass: HomeAssistant, llm_context: llm.LLMContext, scenes_yaml: dict[str, Any]
) -> None:
    """Test creating a scene from given states and from current states."""
    hass.states.async_set("light.desk", "on", {"brightness": 200, "state": "attribute"})
    new_config = {
        "id": ANY,
        "name": "Work",
        "icon": "mdi:desk",
        "entities": {
            "light.tv": "off",
            "light.desk": {"state": "on", "brightness": 200},
        },
        "metadata": {
            "light.tv": {"entity_only": True},
            "light.desk": {"entity_only": True},
        },
    }

    result = await _call_tool(
        hass,
        llm_context,
        CreateSceneTool(),
        {
            "name": "Work",
            "icon": "mdi:desk",
            "entities": {"light.tv": "off"},
            "snapshot_entities": ["light.desk"],
        },
    )

    assert result == {"entity_id": "scene.work", "config": new_config}
    assert scenes_yaml["scenes.yaml"] == [*STORED_SCENES, new_config]
    state = hass.states.get("scene.work")
    assert state.attributes["id"] == scenes_yaml["scenes.yaml"][2]["id"]
    assert state.attributes["entity_id"] == ["light.tv", "light.desk"]


@pytest.mark.parametrize(
    ("tool_args", "error", "match"),
    [
        ({"name": "Empty"}, HomeAssistantError, "Set entities or snapshot_entities"),
        (
            {"name": "Unknown", "snapshot_entities": ["light.unknown"]},
            HomeAssistantError,
            "'light.unknown' not found",
        ),
        (
            {"name": "Invalid", "entities": {"light.tv": 5, "not an entity": "on"}},
            HomeAssistantError,
            "entities",
        ),
        ({"name": "", "entities": {"light.tv": "on"}}, probatio.Invalid, None),
        (
            {"name": "A", "icon": "movie", "entities": {"light.tv": "on"}},
            probatio.Invalid,
            None,
        ),
    ],
)
async def test_create_scene_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    scenes_yaml: dict[str, Any],
    tool_args: JsonObjectType,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test an invalid scene is not stored."""
    with pytest.raises(error, match=match):
        await _call_tool(hass, llm_context, CreateSceneTool(), tool_args)

    assert scenes_yaml["scenes.yaml"] == STORED_SCENES


async def test_update_scene_settings(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    entity_registry: er.EntityRegistry,
    scenes_yaml: dict[str, Any],
) -> None:
    """Test only the given settings change, also after a rename of the entity."""
    entity_registry.async_update_entity(
        "scene.movie_night", new_entity_id="scene.cinema"
    )
    await hass.async_block_till_done()
    new_config = {**STORED_SCENES[0], "name": "Cinema"}
    del new_config["icon"]

    result = await _call_tool(
        hass,
        llm_context,
        UpdateSceneTool(),
        {"entity_id": "scene.cinema", "name": "Cinema", "icon": None},
    )

    assert result == {"entity_id": "scene.cinema", "config": new_config}
    assert scenes_yaml["scenes.yaml"] == [new_config, STORED_SCENES[1]]
    assert hass.states.get("scene.cinema").name == "Cinema"
    assert hass.states.get("scene.bedtime") is not None


async def test_update_scene_entities(
    hass: HomeAssistant, llm_context: llm.LLMContext, scenes_yaml: dict[str, Any]
) -> None:
    """Test the given entities replace all entities and a snapshot is added."""
    hass.states.async_set("light.ceiling", "on", {"brightness": 10})
    hass.states.async_set("light.desk", "off")
    tool = UpdateSceneTool()

    result = await _call_tool(
        hass,
        llm_context,
        tool,
        {"entity_id": "scene.movie_night", "snapshot_entities": ["light.desk"]},
    )

    assert result["config"]["entities"] == {
        **STORED_SCENES[0]["entities"],
        "light.desk": {"state": "off"},
    }
    # The scene editor lists light.ceiling with its device, that must not change
    assert result["config"]["metadata"] == {
        "light.tv": {"entity_only": True},
        "light.desk": {"entity_only": True},
    }

    result = await _call_tool(
        hass,
        llm_context,
        tool,
        {
            "entity_id": "scene.movie_night",
            "entities": {"light.lamp": "on"},
            "snapshot_entities": ["light.ceiling"],
        },
    )

    assert result["config"] == {
        "id": "movie",
        "name": "Movie night",
        "icon": "mdi:movie",
        "entities": {
            "light.lamp": "on",
            "light.ceiling": {"state": "on", "brightness": 10},
        },
        "metadata": {"light.lamp": {"entity_only": True}},
    }
    assert scenes_yaml["scenes.yaml"] == [result["config"], STORED_SCENES[1]]
    assert hass.states.get("scene.movie_night").attributes["entity_id"] == [
        "light.lamp",
        "light.ceiling",
    ]


@pytest.mark.parametrize(
    ("tool", "tool_args"),
    [(UpdateSceneTool(), {"name": "New name"}), (DeleteSceneTool(), {})],
)
@pytest.mark.parametrize(
    ("entity_id", "error", "match"),
    [
        ("scene.unknown", HomeAssistantError, "not found"),
        ("scene.no_id", HomeAssistantError, "has no ID"),
        ("scene.in_yaml", HomeAssistantError, "defined in YAML"),
        ("scene.from_hue", HomeAssistantError, "comes from the hue integration"),
        ("script.movie_night", probatio.Invalid, None),
    ],
)
async def test_change_scene_not_stored(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    entity_registry: er.EntityRegistry,
    scenes_yaml: dict[str, Any],
    tool: llm.Tool,
    tool_args: JsonObjectType,
    entity_id: str,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test only a scene which is in scenes.yaml can be changed or deleted."""
    hass.states.async_set("scene.no_id", "unknown")
    entity_registry.async_get_or_create(
        DOMAIN, "homeassistant", "in_yaml", suggested_object_id="in_yaml"
    )
    entity_registry.async_get_or_create(
        DOMAIN, "hue", "1234", suggested_object_id="from_hue"
    )

    with pytest.raises(error, match=match):
        await _call_tool(hass, llm_context, tool, {"entity_id": entity_id, **tool_args})

    assert scenes_yaml["scenes.yaml"] == STORED_SCENES


async def test_delete_scene(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    entity_registry: er.EntityRegistry,
    scenes_yaml: dict[str, Any],
) -> None:
    """Test deleting a scene removes it and returns its configuration."""
    result = await _call_tool(
        hass, llm_context, DeleteSceneTool(), {"entity_id": "scene.movie_night"}
    )

    assert result == {
        "entity_id": "scene.movie_night",
        "deleted_config": STORED_SCENES[0],
    }
    assert scenes_yaml["scenes.yaml"] == [STORED_SCENES[1]]
    assert entity_registry.async_get("scene.movie_night") is None
    assert hass.states.get("scene.movie_night") is None
    assert hass.states.get("scene.bedtime") is not None


async def test_update_scene_disabled(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    entity_registry: er.EntityRegistry,
    scenes_yaml: dict[str, Any],
) -> None:
    """Test a scene with a disabled entity is stored without a wait for its state."""
    entity_registry.async_update_entity(
        "scene.bedtime", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.async_block_till_done()

    result = await _call_tool(
        hass,
        llm_context,
        UpdateSceneTool(),
        {"entity_id": "scene.bedtime", "name": "Sleep"},
    )

    assert result["entity_id"] == "scene.bedtime"
    assert scenes_yaml["scenes.yaml"][1]["name"] == "Sleep"


@pytest.mark.usefixtures("scenes_yaml")
async def test_create_scene_not_loaded(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test the result tells when the stored scene is not loaded in time."""
    with (
        patch("homeassistant.components.scene.llm._LOAD_TIMEOUT", 0),
        patch("homeassistant.components.homeassistant.scene._process_scenes_config"),
    ):
        result = await _call_tool(
            hass,
            llm_context,
            CreateSceneTool(),
            {"name": "Work", "entities": {"light.tv": "off"}},
        )

    assert "entity_id" not in result
    assert "not loaded" in result["warning"]


@pytest.mark.usefixtures("scenes_yaml")
async def test_guide(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test the guide is offered and names only tools that exist."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "search", {})
    assert await async_setup_component(hass, "llm", {})

    tools = await llm_component.async_get_tools(
        hass, llm_context, llm.LLM_API_HOME_ASSISTANT
    )
    assert [guide.topic for guide in tools.guides] == ["scenes"]
    tool = tools.tools[-1]
    assert tool.name == "llm__get_guide"
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"topic": "scenes"}), llm_context
    )
    guide = result.data["guide"]
    assert guide.startswith("# Scenes\n")
    assert set(re.findall(r"`(\w+__\w+)`", guide)) <= {
        tool.name for tool in tools.tools
    }
