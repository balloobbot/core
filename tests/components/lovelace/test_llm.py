"""Tests for the Lovelace LLM tools."""

from collections.abc import AsyncGenerator, Generator
from copy import deepcopy
import re
from typing import Any
from unittest.mock import MagicMock, patch

import probatio
import pytest
from pytest_homeassistant.common import MockUser, async_capture_events

from homeassistant.components import frontend, llm as llm_component
from homeassistant.components.lovelace import DOMAIN, dashboard
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.components.lovelace.llm import (
    CreateDashboardTool,
    DeleteDashboardTool,
    GetConfigTool,
    ListDashboardsTool,
    ListResourcesTool,
    PatchConfigTool,
    SaveConfigTool,
    UpdateDashboardTool,
    async_get_tools,
)
from homeassistant.const import EVENT_LOVELACE_UPDATED
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util.json import JsonObjectType

CONFIG = {
    "views": [
        {
            "title": "Home",
            "path": "home",
            "type": "sections",
            "badges": [{"type": "entity", "entity": "sensor.temperature"}],
            "sections": [
                {
                    "type": "grid",
                    "cards": [
                        {"type": "heading", "heading": "Lights"},
                        {"type": "tile", "entity": "light.kitchen"},
                        {"type": "tile", "entity": "light.desk"},
                    ],
                },
                {"type": "grid", "cards": []},
            ],
        },
        {"title": "Old", "cards": [{"type": "entities", "entities": ["sun.sun"]}]},
    ]
}
YAML_CONFIG = {"views": [{"title": "From YAML"}]}

ENERGY = {
    "url_path": "energy-view",
    "mode": "storage",
    "title": "Energy",
    "icon": "mdi:flash",
    "show_in_sidebar": True,
    "require_admin": False,
    "views": 2,
}
MAP = {
    "url_path": "map",
    "mode": "storage",
    "title": "Map",
    "show_in_sidebar": True,
    "require_admin": False,
    "strategy": "map",
}
EMPTY = {
    "url_path": "empty-view",
    "mode": "storage",
    "title": "Empty",
    "show_in_sidebar": False,
    "require_admin": True,
    "generated": True,
}
FROM_YAML = {
    "url_path": "yaml-view",
    "mode": "yaml",
    "title": "YAML",
    "show_in_sidebar": True,
    "require_admin": False,
    "views": 1,
}
DEFAULT = {"url_path": "lovelace", "mode": "storage", "generated": True}


@pytest.fixture(autouse=True)
def mock_onboarding_done() -> Generator[MagicMock]:
    """Mock that Home Assistant is onboarded, so no dashboard is created."""
    with patch(
        "homeassistant.components.onboarding.async_is_onboarded",
        return_value=True,
    ) as mock_onboarding:
        yield mock_onboarding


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
async def setup_dashboards(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> AsyncGenerator[None]:
    """Set up storage dashboards and a YAML dashboard."""
    hass_storage[dashboard.DASHBOARDS_STORAGE_KEY] = {
        "version": 1,
        "key": dashboard.DASHBOARDS_STORAGE_KEY,
        "data": {
            "items": [
                {
                    "id": "energy_view",
                    "url_path": "energy-view",
                    "title": "Energy",
                    "icon": "mdi:flash",
                    "show_in_sidebar": True,
                    "require_admin": False,
                    "mode": "storage",
                },
                {
                    "id": "map",
                    "url_path": "map",
                    "title": "Map",
                    "show_in_sidebar": True,
                    "require_admin": False,
                    "mode": "storage",
                },
                {
                    "id": "empty_view",
                    "url_path": "empty-view",
                    "title": "Empty",
                    "show_in_sidebar": False,
                    "require_admin": True,
                    "mode": "storage",
                },
            ]
        },
    }
    hass_storage["lovelace.energy_view"] = {
        "version": 1,
        "key": "lovelace.energy_view",
        "data": {"config": deepcopy(CONFIG)},
    }
    hass_storage["lovelace.map"] = {
        "version": 1,
        "key": "lovelace.map",
        "data": {"config": {"strategy": {"type": "map"}}},
    }
    hass_storage["lovelace_resources"] = {
        "version": 1,
        "key": "lovelace_resources",
        "data": {
            "items": [{"id": "abc", "type": "module", "url": "/local/card.js?v=1"}]
        },
    }
    with (
        patch(
            "homeassistant.components.lovelace.dashboard.load_yaml_dict",
            return_value=YAML_CONFIG,
        ),
        patch(
            "homeassistant.components.lovelace.dashboard.os.path.getmtime",
            return_value=0,
        ),
    ):
        assert await async_setup_component(
            hass,
            DOMAIN,
            {
                DOMAIN: {
                    "dashboards": {
                        "yaml-view": {
                            "mode": "yaml",
                            "title": "YAML",
                            "filename": "yaml-view.yaml",
                        }
                    }
                }
            },
        )
        yield


async def _call(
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


async def _stored_config(hass: HomeAssistant, url_path: str) -> dict[str, Any]:
    """Return the stored configuration of a dashboard."""
    return await hass.data[LOVELACE_DATA].dashboards[url_path].async_load(False)


async def _config_hash(
    hass: HomeAssistant, llm_context: llm.LLMContext, url_path: str
) -> str:
    """Return the config_hash of a dashboard."""
    result = await _call(hass, llm_context, GetConfigTool(), {"url_path": url_path})
    return result["config_hash"]


async def test_async_get_tools(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test the tools are only provided for the Home Assistant API."""
    assert async_get_tools(hass, llm_context, llm.LLM_API_ASSIST) is None

    tools = async_get_tools(hass, llm_context, llm.LLM_API_HOME_ASSISTANT)
    assert tools is not None
    assert [tool.name for tool in tools.tools] == [
        "lovelace__list_dashboards",
        "lovelace__get_config",
        "lovelace__save_config",
        "lovelace__patch_config",
        "lovelace__create_dashboard",
        "lovelace__update_dashboard",
        "lovelace__delete_dashboard",
        "lovelace__list_resources",
    ]
    assert all(tool.integration == DOMAIN for tool in tools.tools)


async def test_call_through_api(
    hass: HomeAssistant, hass_admin_user: MockUser, llm_context: llm.LLMContext
) -> None:
    """Test the tools are available through the Home Assistant API."""
    assert await async_setup_component(hass, DOMAIN, {})
    assert await async_setup_component(hass, "llm", {})
    llm_context.context = Context(user_id=hass_admin_user.id)

    api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)
    assert await api.async_call_tool(
        llm.ToolInput("lovelace__list_dashboards", {})
    ) == llm.ToolResult(data={"dashboards": [DEFAULT]})


@pytest.mark.usefixtures("setup_dashboards")
async def test_list_dashboards(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test listing the dashboards of all kinds."""
    assert await _call(hass, llm_context, ListDashboardsTool(), {}) == {
        "dashboards": [DEFAULT, FROM_YAML, ENERGY, MAP, EMPTY]
    }


async def test_list_dashboards_default_with_settings(
    hass: HomeAssistant, llm_context: llm.LLMContext, hass_storage: dict[str, Any]
) -> None:
    """Test the default dashboard is listed once when it has a configuration."""
    hass_storage[dashboard.CONFIG_STORAGE_KEY_DEFAULT] = {
        "version": 1,
        "key": dashboard.CONFIG_STORAGE_KEY_DEFAULT,
        "data": {"config": {"views": [{"title": "Home"}]}},
    }
    assert await async_setup_component(hass, DOMAIN, {})

    result = await _call(hass, llm_context, ListDashboardsTool(), {})

    assert result == {
        "dashboards": [
            {
                "url_path": "lovelace",
                "mode": "storage",
                "title": "Overview",
                "icon": "mdi:view-dashboard",
                "show_in_sidebar": True,
                "require_admin": False,
                "views": 1,
            }
        ]
    }


@pytest.mark.usefixtures("setup_dashboards")
async def test_list_dashboards_yaml_error(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test a YAML dashboard which can't be loaded is listed with the error."""
    with patch(
        "homeassistant.components.lovelace.dashboard.load_yaml_dict",
        side_effect=[FileNotFoundError, HomeAssistantError("Invalid YAML")],
    ):
        for error in ("The YAML file of the dashboard was not found.", "Invalid YAML"):
            hass.data[LOVELACE_DATA].dashboards["yaml-view"]._cache = None
            result = await _call(hass, llm_context, ListDashboardsTool(), {})
            assert result["dashboards"][1] == {
                key: value for key, value in FROM_YAML.items() if key != "views"
            } | {"error": error}


@pytest.mark.usefixtures("setup_dashboards")
async def test_get_config(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test getting the configuration, or a part of it."""
    tool = GetConfigTool()

    result = await _call(hass, llm_context, tool, {"url_path": "energy-view"})
    assert result == {
        "url_path": "energy-view",
        "mode": "storage",
        "config_hash": result["config_hash"],
        "config": CONFIG,
    }
    assert len(result["config_hash"]) == 16

    part = await _call(
        hass,
        llm_context,
        tool,
        {"url_path": "energy-view", "pointer": "/views/0/sections/0/cards/1"},
    )
    assert part == {
        "url_path": "energy-view",
        "mode": "storage",
        "config_hash": result["config_hash"],
        "pointer": "/views/0/sections/0/cards/1",
        "config": {"type": "tile", "entity": "light.kitchen"},
    }

    from_yaml = await _call(hass, llm_context, tool, {"url_path": "yaml-view"})
    assert from_yaml == {
        "url_path": "yaml-view",
        "mode": "yaml",
        "config_hash": from_yaml["config_hash"],
        "config": YAML_CONFIG,
    }
    assert from_yaml["config_hash"] != result["config_hash"]


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize("url_path", ["lovelace", "empty-view"])
async def test_get_config_generated(
    hass: HomeAssistant, llm_context: llm.LLMContext, url_path: str
) -> None:
    """Test a dashboard without a configuration."""
    result = await _call(hass, llm_context, GetConfigTool(), {"url_path": url_path})

    assert result["generated"] is True
    assert "config" not in result
    assert "config_hash" not in result
    assert "lovelace__save_config" in result["instructions"]


@pytest.mark.usefixtures("setup_dashboards")
async def test_get_config_outline(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test a large configuration is returned as an outline of its views."""
    with patch("homeassistant.components.lovelace.llm._MAX_CONFIG_SIZE", 100):
        result = await _call(
            hass, llm_context, GetConfigTool(), {"url_path": "energy-view"}
        )
        part = await _call(
            hass,
            llm_context,
            GetConfigTool(),
            {"url_path": "energy-view", "pointer": "/views/1"},
        )

    assert "config" not in result
    assert result["outline"] == {
        "views": [
            {
                "pointer": "/views/0",
                "size": 290,
                "title": "Home",
                "path": "home",
                "type": "sections",
                "badges": 1,
                "sections": 2,
            },
            {"pointer": "/views/1", "size": 68, "title": "Old", "cards": 1},
        ]
    }
    assert "pointer" in result["instructions"]
    assert part["config"] == CONFIG["views"][1]


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    ("tool_args", "error", "match"),
    [
        ({"url_path": "unknown-view"}, HomeAssistantError, "not found"),
        ({"url_path": ""}, probatio.Invalid, None),
        (
            {"url_path": "energy-view", "pointer": "/views/2"},
            HomeAssistantError,
            "index 2 is out of range, the list has 2",
        ),
        (
            {"url_path": "energy-view", "pointer": "/views/0/cards"},
            HomeAssistantError,
            "'cards' not found",
        ),
        (
            {"url_path": "energy-view", "pointer": "views"},
            HomeAssistantError,
            "must be empty or start with '/'",
        ),
    ],
)
async def test_get_config_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool_args: JsonObjectType,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test an unknown dashboard or part is rejected."""
    with pytest.raises(error, match=match):
        await _call(hass, llm_context, GetConfigTool(), tool_args)


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize("url_path", ["energy-view", "empty-view", "lovelace"])
@pytest.mark.parametrize(
    "new_config",
    [
        {"views": [{"title": "New", "type": "sections", "sections": []}]},
        {"strategy": {"type": "home"}},
    ],
)
async def test_save_config(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    url_path: str,
    new_config: dict[str, Any],
) -> None:
    """Test the configuration of a storage dashboard is replaced."""
    events = async_capture_events(hass, EVENT_LOVELACE_UPDATED)

    result = await _call(
        hass,
        llm_context,
        SaveConfigTool(),
        {"url_path": url_path, "config": new_config},
    )

    assert result == {
        "url_path": url_path,
        "config_hash": await _config_hash(hass, llm_context, url_path),
    }
    stored_url_path = None if url_path == "lovelace" else url_path
    assert await _stored_config(hass, stored_url_path) == new_config
    assert len(events) == 1


@pytest.mark.usefixtures("setup_dashboards")
async def test_save_config_hash(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test a given config_hash must be the hash of the stored configuration."""
    tool = SaveConfigTool()
    new_config = {"views": []}

    for url_path in ("energy-view", "empty-view"):
        with pytest.raises(HomeAssistantError, match="changed since it was read"):
            await _call(
                hass,
                llm_context,
                tool,
                {"url_path": url_path, "config": new_config, "config_hash": "old"},
            )
    assert await _stored_config(hass, "energy-view") == CONFIG

    await _call(
        hass,
        llm_context,
        tool,
        {
            "url_path": "energy-view",
            "config": new_config,
            "config_hash": await _config_hash(hass, llm_context, "energy-view"),
        },
    )
    assert await _stored_config(hass, "energy-view") == new_config


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    ("tool_args", "match"),
    [
        ({"url_path": "unknown-view", "config": {"views": []}}, "not found"),
        ({"url_path": "yaml-view", "config": {"views": []}}, "defined in YAML"),
        ({"url_path": "energy-view", "config": {}}, "must have views"),
        ({"url_path": "energy-view", "config": {"views": {}}}, "must have views"),
        ({"url_path": "energy-view", "config": {"views": ["a"]}}, "must have views"),
        (
            {"url_path": "energy-view", "config": {"strategy": "map"}},
            "must be an object with a type",
        ),
        (
            {"url_path": "energy-view", "config": {"strategy": {"a": 1}}},
            "must be an object with a type",
        ),
        (
            {
                "url_path": "energy-view",
                "config": {"strategy": {"type": "map"}, "views": []},
            },
            "can't have views",
        ),
    ],
)
async def test_save_config_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool_args: JsonObjectType,
    match: str,
) -> None:
    """Test a configuration which the frontend can't show is not stored."""
    with pytest.raises(HomeAssistantError, match=match):
        await _call(hass, llm_context, SaveConfigTool(), tool_args)

    assert await _stored_config(hass, "energy-view") == CONFIG


def _patched(operations: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the configuration which the test expects after the operations."""
    config = deepcopy(CONFIG)
    cards = config["views"][0]["sections"][0]["cards"]
    match operations[0]["op"], operations[0]["path"]:
        case "add", "/views/0/sections/0/cards/-":
            cards.append(operations[0]["value"])
        case "add", "/views/0/sections/0/cards/1":
            cards.insert(1, operations[0]["value"])
        case "add", "/views/0/icon":
            config["views"][0]["icon"] = "mdi:home"
        case "remove", "/views/0/sections/0/cards/1":
            del cards[1]
            if len(operations) > 1:
                del cards[1]
        case "remove", "/views/0/badges":
            del config["views"][0]["badges"]
        case "replace", "/views/0/sections/0/cards/2":
            cards[2] = operations[0]["value"]
        case "replace", "/views/0/title":
            config["views"][0]["title"] = "Start"
        case "replace", "":
            config = operations[0]["value"]
        case "move", "/views/0/sections/1/cards/0":
            config["views"][0]["sections"][1]["cards"].append(cards.pop(2))
        case "move", "/views/0":
            config["views"].reverse()
        case "copy", "/views/1/cards/-":
            config["views"][1]["cards"].append(cards[1])
        case "test", "/views/0/title":
            config["views"][0]["path"] = "start"
    return config


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    "operations",
    [
        [
            {
                "op": "add",
                "path": "/views/0/sections/0/cards/-",
                "value": {"type": "tile", "entity": "light.lamp"},
            }
        ],
        [
            {
                "op": "add",
                "path": "/views/0/sections/0/cards/1",
                "value": {"type": "tile", "entity": "light.lamp"},
            }
        ],
        [{"op": "add", "path": "/views/0/icon", "value": "mdi:home"}],
        [{"op": "remove", "path": "/views/0/sections/0/cards/1"}],
        # The first removal moves the next card to the same index
        [
            {"op": "remove", "path": "/views/0/sections/0/cards/1"},
            {"op": "remove", "path": "/views/0/sections/0/cards/1"},
        ],
        [{"op": "remove", "path": "/views/0/badges"}],
        [
            {
                "op": "replace",
                "path": "/views/0/sections/0/cards/2",
                "value": {"type": "tile", "entity": "light.lamp"},
            }
        ],
        [{"op": "replace", "path": "/views/0/title", "value": "Start"}],
        [{"op": "replace", "path": "", "value": {"strategy": {"type": "map"}}}],
        [
            {
                "op": "move",
                "from": "/views/0/sections/0/cards/2",
                "path": "/views/0/sections/1/cards/0",
            }
        ],
        [{"op": "move", "from": "/views/1", "path": "/views/0"}],
        [
            {
                "op": "copy",
                "from": "/views/0/sections/0/cards/1",
                "path": "/views/1/cards/-",
            }
        ],
        [
            {"op": "test", "path": "/views/0/title", "value": "Home"},
            {"op": "replace", "path": "/views/0/path", "value": "start"},
        ],
    ],
)
async def test_patch_config(
    hass: HomeAssistant, llm_context: llm.LLMContext, operations: list[dict[str, Any]]
) -> None:
    """Test the operations of a patch."""
    events = async_capture_events(hass, EVENT_LOVELACE_UPDATED)
    config_hash = await _config_hash(hass, llm_context, "energy-view")

    result = await _call(
        hass,
        llm_context,
        PatchConfigTool(),
        {
            "url_path": "energy-view",
            "config_hash": config_hash,
            "operations": operations,
        },
    )

    expected = _patched(operations)
    assert expected != CONFIG
    stored = await _stored_config(hass, "energy-view")
    assert stored == expected
    assert [list(view) for view in stored.get("views", [])] == [
        list(view) for view in expected.get("views", [])
    ]
    assert result == {
        "url_path": "energy-view",
        "changed": True,
        "config_hash": await _config_hash(hass, llm_context, "energy-view"),
    }
    assert result["config_hash"] != config_hash
    assert len(events) == 1


@pytest.mark.usefixtures("setup_dashboards")
async def test_patch_config_unchanged(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test a patch which changes nothing is not stored."""
    events = async_capture_events(hass, EVENT_LOVELACE_UPDATED)
    config_hash = await _config_hash(hass, llm_context, "energy-view")

    result = await _call(
        hass,
        llm_context,
        PatchConfigTool(),
        {
            "url_path": "energy-view",
            "config_hash": config_hash,
            "operations": [
                {"op": "replace", "path": "/views/0/title", "value": "Home"}
            ],
        },
    )

    assert result == {
        "url_path": "energy-view",
        "changed": False,
        "config_hash": config_hash,
    }
    assert not events


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    ("operations", "match"),
    [
        (
            [{"op": "add", "path": "/views/0/sections/0/cards/4", "value": {}}],
            r"Operation 1 \(add '/views/0/sections/0/cards/4'\) failed: index 4 is "
            "out of range, the list has 3. No changes were stored.",
        ),
        (
            [
                {"op": "replace", "path": "/views/0/title", "value": "Start"},
                {"op": "remove", "path": "/views/0/sections/0/cards/3"},
            ],
            r"Operation 2 \(remove .*index 3 is out of range",
        ),
        ([{"op": "remove", "path": "/views/0/icon"}], "'icon' not found"),
        ([{"op": "remove", "path": "/views/0/title/x"}], "'x' not found"),
        ([{"op": "remove", "path": ""}], "can't be removed"),
        ([{"op": "remove", "path": "/views/00"}], "'00' is not an index"),
        ([{"op": "remove", "path": "/views/-"}], "'-' is not an index"),
        ([{"op": "remove", "path": "/views/-1"}], "'-1' is not an index"),
        ([{"op": "remove", "path": "views/0"}], "must be empty or start with"),
        ([{"op": "replace", "path": "/views/0/icon", "value": "a"}], "'icon' not"),
        ([{"op": "replace", "path": "/views/2", "value": {}}], "out of range"),
        ([{"op": "replace", "path": "/views/0"}], "needs a value"),
        ([{"op": "add", "path": "/views/0/title/x", "value": 1}], "can't be added"),
        ([{"op": "add", "path": "/views/3/title", "value": 1}], "out of range"),
        ([{"op": "move", "path": "/views/0"}], "needs from"),
        (
            [{"op": "move", "from": "/views/0", "path": "/views/0/cards/0"}],
            "can't be moved into itself",
        ),
        ([{"op": "copy", "from": "/views/5", "path": "/views/0"}], "out of range"),
        (
            [{"op": "test", "path": "/views/0/title", "value": "Start"}],
            "the value is not equal",
        ),
        # The result must be a configuration that the frontend can show
        ([{"op": "remove", "path": "/views"}], "must have views"),
        ([{"op": "replace", "path": "", "value": []}], "must be an object"),
        (
            [{"op": "add", "path": "/strategy", "value": {"type": "map"}}],
            "can't have views",
        ),
    ],
)
async def test_patch_config_fails(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    operations: list[dict[str, Any]],
    match: str,
) -> None:
    """Test nothing is stored when an operation fails."""
    events = async_capture_events(hass, EVENT_LOVELACE_UPDATED)

    with pytest.raises(HomeAssistantError, match=match):
        await _call(
            hass,
            llm_context,
            PatchConfigTool(),
            {
                "url_path": "energy-view",
                "config_hash": await _config_hash(hass, llm_context, "energy-view"),
                "operations": operations,
            },
        )

    assert await _stored_config(hass, "energy-view") == CONFIG
    assert not events


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    ("tool_args", "error", "match"),
    [
        (
            {"url_path": "energy-view", "config_hash": "old"},
            HomeAssistantError,
            "changed since it was read",
        ),
        (
            {"url_path": "empty-view", "config_hash": "old"},
            HomeAssistantError,
            "changed since it was read",
        ),
        (
            {"url_path": "yaml-view", "config_hash": "old"},
            HomeAssistantError,
            "defined in YAML",
        ),
        ({"url_path": "energy-view"}, probatio.Invalid, None),
        (
            {"url_path": "energy-view", "config_hash": "old", "operations": []},
            probatio.Invalid,
            None,
        ),
        (
            {
                "url_path": "energy-view",
                "config_hash": "old",
                "operations": [{"op": "merge", "path": "/views"}],
            },
            probatio.Invalid,
            None,
        ),
    ],
)
async def test_patch_config_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool_args: JsonObjectType,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test a patch needs the current config_hash and valid operations."""
    operations = [{"op": "replace", "path": "/views", "value": []}]
    with pytest.raises(error, match=match):
        await _call(
            hass, llm_context, PatchConfigTool(), {"operations": operations} | tool_args
        )

    assert await _stored_config(hass, "energy-view") == CONFIG


@pytest.mark.usefixtures("setup_dashboards")
async def test_create_dashboard(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test creating a dashboard with and without a configuration."""
    tool = CreateDashboardTool()

    result = await _call(
        hass,
        llm_context,
        tool,
        {
            "url_path": "living-room",
            "title": "Living room",
            "icon": "mdi:sofa",
            "require_admin": True,
            "config": CONFIG,
        },
    )

    assert result == {
        "result": {
            "url_path": "living-room",
            "mode": "storage",
            "title": "Living room",
            "icon": "mdi:sofa",
            "show_in_sidebar": True,
            "require_admin": True,
            "views": 2,
        }
    }
    assert await _stored_config(hass, "living-room") == CONFIG
    panel = hass.data[frontend.DATA_PANELS]["living-room"]
    assert panel.sidebar_title == "Living room"
    assert panel.require_admin is True

    result = await _call(
        hass, llm_context, tool, {"url_path": "no-config", "title": "No config"}
    )

    assert result == {
        "result": {
            "url_path": "no-config",
            "mode": "storage",
            "title": "No config",
            "show_in_sidebar": True,
            "require_admin": False,
            "generated": True,
        }
    }


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize(
    ("tool_args", "error", "match"),
    [
        ({"url_path": "energy-view"}, HomeAssistantError, "energy-view"),
        ({"url_path": "config"}, probatio.Invalid, "hyphen"),
        ({"url_path": "My-Dashboard"}, probatio.Invalid, "invalid slug"),
        ({"url_path": "lovelace"}, HomeAssistantError, "default dashboard"),
        ({"url_path": "new-view", "title": ""}, probatio.Invalid, None),
        ({"url_path": "new-view", "icon": "flash"}, probatio.Invalid, None),
        (
            {"url_path": "new-view", "config": {"cards": []}},
            HomeAssistantError,
            "must have views",
        ),
    ],
)
async def test_create_dashboard_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool_args: JsonObjectType,
    error: type[Exception],
    match: str | None,
) -> None:
    """Test an invalid dashboard is not created."""
    with pytest.raises(error, match=match):
        await _call(
            hass, llm_context, CreateDashboardTool(), {"title": "New"} | tool_args
        )

    assert "new-view" not in hass.data[LOVELACE_DATA].dashboards


@pytest.mark.usefixtures("setup_dashboards")
async def test_update_dashboard(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test only the given settings of a dashboard change."""
    result = await _call(
        hass,
        llm_context,
        UpdateDashboardTool(),
        {
            "url_path": "energy-view",
            "title": "Power",
            "icon": None,
            "show_in_sidebar": False,
        },
    )

    assert result == {
        "result": {
            "url_path": "energy-view",
            "mode": "storage",
            "title": "Power",
            "show_in_sidebar": False,
            "require_admin": False,
            "views": 2,
        }
    }
    panel = hass.data[frontend.DATA_PANELS]["energy-view"]
    assert panel.sidebar_title == "Power"
    assert panel.sidebar_icon == "mdi:view-dashboard"
    assert await _stored_config(hass, "energy-view") == CONFIG


@pytest.mark.usefixtures("setup_dashboards")
@pytest.mark.parametrize("tool", [UpdateDashboardTool(), DeleteDashboardTool()])
@pytest.mark.parametrize(
    ("url_path", "match"),
    [
        ("unknown-view", "not found"),
        ("yaml-view", "defined in YAML"),
        ("lovelace", "has no settings"),
    ],
)
async def test_change_dashboard_invalid(
    hass: HomeAssistant,
    llm_context: llm.LLMContext,
    tool: llm.Tool,
    url_path: str,
    match: str,
) -> None:
    """Test only a storage dashboard with settings can be changed or deleted."""
    with pytest.raises(HomeAssistantError, match=match):
        await _call(hass, llm_context, tool, {"url_path": url_path})


@pytest.mark.usefixtures("setup_dashboards")
async def test_delete_dashboard(
    hass: HomeAssistant, llm_context: llm.LLMContext, hass_storage: dict[str, Any]
) -> None:
    """Test deleting a dashboard removes its panel and its configuration."""
    result = await _call(
        hass, llm_context, DeleteDashboardTool(), {"url_path": "energy-view"}
    )

    assert result == {"result": {"url_path": "energy-view"}}
    assert "energy-view" not in hass.data[LOVELACE_DATA].dashboards
    assert "energy-view" not in hass.data[frontend.DATA_PANELS]
    assert "lovelace.energy_view" not in hass_storage


async def test_change_dashboard_recovery_mode(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test dashboards can't be created in recovery mode."""
    hass.config.recovery_mode = True
    assert await async_setup_component(hass, DOMAIN, {})

    with pytest.raises(HomeAssistantError, match="recovery mode"):
        await _call(
            hass,
            llm_context,
            CreateDashboardTool(),
            {"url_path": "new-view", "title": "New"},
        )


@pytest.mark.usefixtures("setup_dashboards")
async def test_list_resources(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test listing the resources, which are not loaded in safe mode."""
    tool = ListResourcesTool()

    assert await _call(hass, llm_context, tool, {}) == {
        "resources": [{"type": "module", "url": "/local/card.js?v=1"}]
    }

    hass.config.safe_mode = True
    assert await _call(hass, llm_context, tool, {}) == {"resources": []}


async def test_list_resources_yaml(
    hass: HomeAssistant, llm_context: llm.LLMContext
) -> None:
    """Test listing the resources which are defined in YAML."""
    resources = [{"type": "css", "url": "/local/style.css"}]
    assert await async_setup_component(
        hass, DOMAIN, {DOMAIN: {"resource_mode": "yaml", "resources": resources}}
    )

    assert await _call(hass, llm_context, ListResourcesTool(), {}) == {
        "resources": resources
    }


@pytest.mark.usefixtures("setup_dashboards")
async def test_guide(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Test the guide is offered and names only tools that exist."""
    assert await async_setup_component(hass, "search", {})
    assert await async_setup_component(hass, "llm", {})

    tools = await llm_component.async_get_tools(
        hass, llm_context, llm.LLM_API_HOME_ASSISTANT
    )
    assert [guide.topic for guide in tools.guides] == ["dashboards"]
    tool = tools.tools[-1]
    assert tool.name == "llm__get_guide"
    result = await tool.async_call(
        hass, llm.ToolInput(tool.name, {"topic": "dashboards"}), llm_context
    )
    guide = result.data["guide"]
    assert guide.startswith("# Dashboards\n")
    assert set(re.findall(r"`(\w+__\w+)`", guide)) <= {
        tool.name for tool in tools.tools
    }
