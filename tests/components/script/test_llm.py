"""Tests for the script LLM tools platform."""

from collections.abc import AsyncGenerator
import re
from typing import Any
from unittest.mock import patch

import probatio
import pytest

from homeassistant.components import config, llm as llm_component
from homeassistant.components.config import script as config_script
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.script import llm as script_llm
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

ENTITY_ID = "script.test_script"


@pytest.fixture(autouse=True)
async def setup_integrations(hass: HomeAssistant) -> None:
    """Set up the integrations and expose a script."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})
    assert await async_setup_component(hass, "llm", {})
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "test_script": {
                    "alias": "test script",
                    "description": "This is a test script",
                    "sequence": [
                        {"variables": {"result": {"drinks": 2}}},
                        {"stop": True, "response_variable": "result"},
                    ],
                    "fields": {
                        "beer": {"description": "Number of beers", "required": True},
                    },
                },
                "unexposed_script": {"sequence": []},
                "123456": {"description": 0, "sequence": []},
            }
        },
    )
    async_expose_entity(hass, "conversation", ENTITY_ID, True)
    await hass.async_block_till_done()


def _llm_context() -> llm.LLMContext:
    """Return an LLM context for the conversation assistant."""
    return llm.LLMContext(
        platform="test_platform",
        context=Context(),
        language="*",
        assistant="conversation",
        device_id=None,
    )


async def test_script_tool_title(hass: HomeAssistant) -> None:
    """Test the script tool is titled with the name the user gave the script."""
    result = await llm_component.async_get_tools(hass, _llm_context(), "assist")
    tool = next(tool for tool in result.tools if tool.name == "script__test_script")
    assert tool.title == "test script"
    assert tool.integration == "script"


async def test_script_tool_only_exposed(hass: HomeAssistant) -> None:
    """Test only exposed scripts get a tool."""
    result = await llm_component.async_get_tools(hass, _llm_context(), "assist")
    names = [tool.name for tool in result.tools]
    assert "script__test_script" in names
    assert "unexposed_script" not in names


async def test_script_tool_not_exposed(hass: HomeAssistant) -> None:
    """Test no script tool is offered when the script is not exposed."""
    async_expose_entity(hass, "conversation", ENTITY_ID, False)
    result = await llm_component.async_get_tools(hass, _llm_context(), "assist")
    assert "script__test_script" not in [tool.name for tool in result.tools]
    assert script_llm.async_get_tools(hass, _llm_context(), "assist") is None


async def test_no_tools_for_other_api(hass: HomeAssistant) -> None:
    """Test the platform returns None for an unsupported API."""
    assert script_llm.async_get_tools(hass, _llm_context(), "other") is None


async def test_script_tool_call(hass: HomeAssistant) -> None:
    """Test calling the exposed script through its tool."""
    llm_context = _llm_context()
    result = await llm_component.async_get_tools(hass, llm_context, "assist")
    tool = next(tool for tool in result.tools if tool.name == "script__test_script")

    response = await tool.async_call(
        hass, llm.ToolInput("script__test_script", {"beer": 1}), llm_context
    )
    assert response == llm.ToolResult(data={"result": {"drinks": 2}})


async def test_script_tool_name_not_started_with_digit(hass: HomeAssistant) -> None:
    """Test a script whose id starts with a digit gets a valid tool name."""
    async_expose_entity(hass, "conversation", "script.123456", True)
    result = await llm_component.async_get_tools(hass, _llm_context(), "assist")
    assert "script__123456" in [tool.name for tool in result.tools]


async def test_script_tool_description_includes_aliases(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Test the script tool description is extended with the entity aliases."""
    entity_registry.async_update_entity(ENTITY_ID, aliases=["barkeep", "pour a drink"])
    result = await llm_component.async_get_tools(hass, _llm_context(), "assist")
    tool = next(tool for tool in result.tools if tool.name == "script__test_script")
    assert tool.description == (
        "This is a test script. Aliases: ['barkeep', 'pour a drink']"
    )


def _list_scripts_expected(last_triggered: str | None) -> list[JsonObjectType]:
    """Return the listed scripts of the fixture, sorted by name."""
    return [
        {
            "entity_id": "script.123456",
            "name": "123456",
            "state": "off",
            "last_triggered": None,
            "description": "0",
        },
        {
            "entity_id": ENTITY_ID,
            "name": "test script",
            "state": "off",
            "last_triggered": last_triggered,
            "description": "This is a test script",
        },
        {
            "entity_id": "script.unexposed_script",
            "name": "unexposed_script",
            "state": "off",
            "last_triggered": None,
        },
    ]


async def _list_scripts(
    hass: HomeAssistant, tool_args: JsonObjectType
) -> JsonObjectType:
    """Call the list scripts tool and return its result."""
    tool = script_llm.ListScriptsTool()
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, tool_args), _llm_context()
    )
    assert result.error is False
    return result.data


async def test_home_assistant_api_tools(hass: HomeAssistant) -> None:
    """Test the Home Assistant API gets the list tool, not the script tools."""
    tools = script_llm.async_get_tools(hass, _llm_context(), llm.LLM_API_HOME_ASSISTANT)
    assert tools is not None
    assert [tool.name for tool in tools.tools] == [
        "script__list_scripts",
        "script__get_config",
    ]


@pytest.mark.freeze_time("2026-11-24 12:00:00+00:00")
async def test_list_scripts(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    category_registry: cr.CategoryRegistry,
    entity_registry: er.EntityRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    """Test listing the scripts sorted by name, with their area, category and labels."""
    entity_registry.async_update_entity(
        ENTITY_ID,
        area_id=area_registry.async_create("Kitchen").id,
        categories={
            "script": category_registry.async_create(
                scope="script", name="Drinks"
            ).category_id
        },
        labels={
            label_registry.async_create(name).label_id for name in ("Party", "Bar")
        },
    )
    await hass.services.async_call(
        "script", "turn_on", {"entity_id": ENTITY_ID}, blocking=True
    )
    await hass.async_block_till_done()

    expected = _list_scripts_expected("2026-11-24T12:00:00+00:00")
    expected[1] |= {
        "area": "Kitchen",
        "category": "Drinks",
        "labels": ["Bar", "Party"],
    }
    assert await _list_scripts(hass, {}) == {"scripts": expected, "total": 3}


async def test_list_scripts_pages(hass: HomeAssistant) -> None:
    """Test the next_offset points to the next page."""
    with patch("homeassistant.components.script.llm._LIMIT", 2):
        first = await _list_scripts(hass, {})
        second = await _list_scripts(hass, {"offset": first["next_offset"]})

    assert first == {
        "scripts": _list_scripts_expected(None)[:2],
        "total": 3,
        "next_offset": 2,
    }
    assert second == {"scripts": _list_scripts_expected(None)[2:], "total": 3}


@pytest.mark.parametrize("offset", [-1, "first"])
async def test_list_scripts_invalid_offset(hass: HomeAssistant, offset: object) -> None:
    """Test an invalid offset is rejected by the schema."""
    tool = script_llm.ListScriptsTool()
    with pytest.raises(probatio.Invalid):
        await tool.async_call(
            hass, llm.ToolInput(tool.name, {"offset": offset}), _llm_context()
        )


async def test_get_config(hass: HomeAssistant) -> None:
    """Test getting the configuration of a script."""
    tool = script_llm.GetConfigTool()
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"entity_id": ENTITY_ID}), _llm_context()
    )

    assert result.data["entity_id"] == ENTITY_ID
    assert result.data["config"] == {
        "alias": "test script",
        "description": "This is a test script",
        "sequence": [
            {"variables": {"result": {"drinks": 2}}},
            {"stop": True, "response_variable": "result"},
        ],
        "fields": {"beer": {"description": "Number of beers", "required": True}},
    }


@pytest.mark.parametrize(
    ("entity_id", "error"),
    [
        ("script.unknown", HomeAssistantError),
        ("automation.test_script", probatio.Invalid),
    ],
)
async def test_get_config_not_found(
    hass: HomeAssistant, entity_id: str, error: type[Exception]
) -> None:
    """Test an unknown script or another domain is rejected."""
    tool = script_llm.GetConfigTool()
    with pytest.raises(error):
        await tool.async_call(
            hass, llm.ToolInput(tool.name, {"entity_id": entity_id}), _llm_context()
        )


async def test_get_config_of_blueprint_script(hass: HomeAssistant) -> None:
    """Test a script made from a blueprint returns the blueprint and its inputs."""
    use_blueprint = {
        "path": "test_service.yaml",
        "input": {"service_to_call": "test.script"},
    }
    with patch(
        "homeassistant.config.load_yaml_config_file",
        return_value={"script": {"from_blueprint": {"use_blueprint": use_blueprint}}},
    ):
        await hass.services.async_call("script", "reload", blocking=True)

    tool = script_llm.GetConfigTool()
    result = await tool.async_call(
        hass,
        llm.ToolInput(tool.name, {"entity_id": "script.from_blueprint"}),
        _llm_context(),
    )

    assert hass.states.get("script.from_blueprint").state == "off"
    assert result.data["config"] == {"use_blueprint": use_blueprint}


STORED_SCRIPTS = {
    "wake_up": {
        "alias": "Wake up",
        "sequence": [{"action": "light.turn_on", "target": {"area_id": "bedroom"}}],
    }
}


@pytest.fixture
async def scripts_yaml(hass: HomeAssistant) -> AsyncGenerator[dict[str, Any]]:
    """Set up the script editor with a script in scripts.yaml and load it."""
    with mock_config_store({"scripts.yaml": STORED_SCRIPTS}) as store:
        with patch.object(config, "SECTIONS", [config_script]):
            assert await async_setup_component(hass, "config", {})
        await hass.services.async_call("script", "reload", blocking=True)
        yield store


async def _call_tool(
    hass: HomeAssistant, tool: llm.Tool, tool_args: JsonObjectType
) -> JsonObjectType:
    """Call the tool and return its result."""
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, tool_args), _llm_context()
    )
    assert result.error is False
    return result.data


@pytest.mark.usefixtures("scripts_yaml")
async def test_home_assistant_api_tools_with_editor(hass: HomeAssistant) -> None:
    """Test the tools that change scripts need the script editor."""
    tools = script_llm.async_get_tools(hass, _llm_context(), llm.LLM_API_HOME_ASSISTANT)
    assert tools is not None
    assert [tool.name for tool in tools.tools] == [
        "script__list_scripts",
        "script__get_config",
        "script__create_script",
        "script__update_script",
        "script__delete_script",
    ]


async def test_create_script(hass: HomeAssistant, scripts_yaml: dict[str, Any]) -> None:
    """Test creating a script stores it, loads it, and makes its ID from the alias."""
    script_config = {
        "alias": "Good night",
        "mode": "restart",
        "sequence": [{"action": "light.turn_off", "target": {"floor_id": "upstairs"}}],
    }

    result = await _call_tool(
        hass, script_llm.CreateScriptTool(), {"config": script_config}
    )

    assert result == {
        "script_id": "good_night",
        "entity_id": "script.good_night",
        "state": "off",
    }
    assert scripts_yaml["scripts.yaml"] == {
        **STORED_SCRIPTS,
        "good_night": script_config,
    }
    assert hass.states.get("script.good_night").name == "Good night"


@pytest.mark.usefixtures("scripts_yaml")
async def test_create_script_id_in_use(hass: HomeAssistant) -> None:
    """Test an ID made from the alias is unique and a given ID must be free."""
    tool = script_llm.CreateScriptTool()
    script_config = {"alias": "Wake up", "sequence": []}

    result = await _call_tool(hass, tool, {"config": script_config})
    assert result["entity_id"] == "script.wake_up_2"

    result = await _call_tool(
        hass, tool, {"config": script_config, "script_id": "morning"}
    )
    assert result["entity_id"] == "script.morning"

    # The first is stored, the second is defined in configuration.yaml
    for script_id in ("morning", "test_script"):
        with pytest.raises(HomeAssistantError, match="exists"):
            await _call_tool(
                hass, tool, {"config": script_config, "script_id": script_id}
            )


@pytest.mark.parametrize(
    ("tool_args", "error", "match"),
    [
        ({"config": {"sequence": []}}, HomeAssistantError, "Set an alias"),
        ({"config": {"alias": "A"}, "script_id": "Not A Slug"}, probatio.Invalid, None),
        (
            {"config": {"alias": "A", "sequence": []}, "script_id": "turn_on"},
            HomeAssistantError,
            "must not be one of",
        ),
        (
            {
                "config": {
                    "alias": "A",
                    "mode": "sometimes",
                    "sequence": [{"action": "not an action"}, {"delay": "soon"}],
                }
            },
            HomeAssistantError,
            r"(?s)mode.*sequence.*0.*sequence.*1",
        ),
    ],
)
async def test_create_script_invalid(
    hass: HomeAssistant,
    scripts_yaml: dict[str, Any],
    tool_args: JsonObjectType,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test an invalid script is not stored and all its errors are returned."""
    with pytest.raises(error, match=match):
        await _call_tool(hass, script_llm.CreateScriptTool(), tool_args)

    assert scripts_yaml["scripts.yaml"] == STORED_SCRIPTS


async def test_update_script(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    scripts_yaml: dict[str, Any],
) -> None:
    """Test updating a script replaces its configuration, also after a rename."""
    entity_registry.async_update_entity(
        "script.wake_up", new_entity_id="script.morning"
    )
    await hass.async_block_till_done()
    script_config = {"alias": "Morning", "sequence": [{"delay": {"seconds": 1}}]}

    result = await _call_tool(
        hass,
        script_llm.UpdateScriptTool(),
        {"entity_id": "script.morning", "config": script_config},
    )

    assert result == {
        "script_id": "wake_up",
        "entity_id": "script.morning",
        "state": "off",
    }
    assert scripts_yaml["scripts.yaml"] == {"wake_up": script_config}
    assert hass.states.get("script.morning").name == "Morning"


@pytest.mark.parametrize(
    ("tool", "tool_args"),
    [
        (script_llm.UpdateScriptTool(), {"config": {"alias": "A", "sequence": []}}),
        (script_llm.DeleteScriptTool(), {}),
    ],
)
@pytest.mark.parametrize(
    ("entity_id", "error", "match"),
    [
        ("script.unknown", HomeAssistantError, "not found"),
        # Defined in configuration.yaml
        ("script.test_script", HomeAssistantError, "can't be changed"),
        ("scene.wake_up", probatio.Invalid, None),
    ],
)
async def test_change_script_not_stored(
    hass: HomeAssistant,
    scripts_yaml: dict[str, Any],
    tool: llm.Tool,
    tool_args: JsonObjectType,
    entity_id: str,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test only a script which is in scripts.yaml can be changed or deleted."""
    with pytest.raises(error, match=match):
        await _call_tool(hass, tool, {"entity_id": entity_id, **tool_args})

    assert scripts_yaml["scripts.yaml"] == STORED_SCRIPTS
    assert hass.states.get("script.test_script") is not None


async def test_update_script_invalid(
    hass: HomeAssistant, scripts_yaml: dict[str, Any]
) -> None:
    """Test an invalid configuration does not replace the stored one."""
    with pytest.raises(HomeAssistantError, match="sequence"):
        await _call_tool(
            hass,
            script_llm.UpdateScriptTool(),
            {"entity_id": "script.wake_up", "config": {"alias": "Wake up"}},
        )

    assert scripts_yaml["scripts.yaml"] == STORED_SCRIPTS


async def test_delete_script(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    scripts_yaml: dict[str, Any],
) -> None:
    """Test deleting a script removes it and returns its configuration."""
    result = await _call_tool(
        hass, script_llm.DeleteScriptTool(), {"entity_id": "script.wake_up"}
    )

    assert result == {
        "entity_id": "script.wake_up",
        "deleted_config": STORED_SCRIPTS["wake_up"],
    }
    assert scripts_yaml["scripts.yaml"] == {}
    assert entity_registry.async_get("script.wake_up") is None
    assert hass.states.get("script.wake_up") is None


@pytest.mark.usefixtures("scripts_yaml")
async def test_create_script_not_loaded(hass: HomeAssistant) -> None:
    """Test the result tells when the stored script is not loaded."""
    with (
        patch(
            "homeassistant.components.config.script.async_validate_config_item",
            return_value=None,
        ),
        patch.object(
            script_llm.er.EntityRegistry, "async_get_entity_id", return_value=None
        ),
    ):
        result = await _call_tool(
            hass,
            script_llm.CreateScriptTool(),
            {"config": {"alias": "A", "sequence": []}, "script_id": "new"},
        )

    assert result["script_id"] == "new"
    assert "entity_id" not in result
    assert "not loaded" in result["warning"]


@pytest.mark.usefixtures("scripts_yaml")
async def test_guide(hass: HomeAssistant) -> None:
    """Test the guide is offered and names only tools that exist."""
    assert await async_setup_component(hass, "search", {})

    tools = await llm_component.async_get_tools(
        hass, _llm_context(), llm.LLM_API_HOME_ASSISTANT
    )
    assert [guide.topic for guide in tools.guides] == ["scripts"]
    tool = tools.tools[-1]
    assert tool.name == "llm__get_guide"
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"topic": "scripts"}), _llm_context()
    )
    guide = result.data["guide"]
    assert guide.startswith("# Scripts\n")
    assert set(re.findall(r"`(\w+__\w+)`", guide)) <= {
        tool.name for tool in tools.tools
    }
