"""Tests for the usb LLM tools."""

from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    MockUser,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from homeassistant.components.usb import DOMAIN
from homeassistant.components.usb.models import SerialDevice, USBDevice
from homeassistant.components.usb.utils import usb_service_info_from_device
from homeassistant.config_entries import SOURCE_USB, ConfigFlow, ConfigFlowResult
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.service_info.usb import UsbServiceInfo
from homeassistant.setup import async_setup_component

from . import patch_scanned_serial_ports

TOOL_NAME = "usb__get_serial_ports"
TTY_USB0 = "/dev/ttyUSB0"
TTY_USB1 = "/dev/ttyUSB1"
ESPHOME_PORT = "esphome-hass://01JZ/uart0"

USB0_PORT = USBDevice(
    device=TTY_USB0,
    vid="10C4",
    pid="EA60",
    serial_number="001234",
    manufacturer="Silicon Labs",
    description="CP2102 USB to UART",
)


class MockUsbFlow(ConfigFlow):
    """Config flow that waits for the user after a USB discovery."""

    async def async_step_usb(self, discovery_info: UsbServiceInfo) -> ConfigFlowResult:
        """Handle a USB discovery."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for the user."""
        return self.async_show_form(step_id="confirm")


@pytest.fixture
async def llm_api(
    hass: HomeAssistant, hass_admin_user: MockUser, force_usb_polling_watcher: None
) -> AsyncGenerator[llm.APIInstance]:
    """Set up usb with serial ports and return the LLM API."""
    with (
        patch(
            "homeassistant.components.usb.async_get_usb",
            return_value=[{"domain": "test_usb", "vid": "10C4", "pid": "EA60"}],
        ),
        patch("homeassistant.components.usb.discovery_flow.async_create_flow"),
        patch_scanned_serial_ports(
            return_value=[
                USB0_PORT,
                SerialDevice(
                    device=ESPHOME_PORT,
                    serial_number="01JZ-uart0",
                    manufacturer="ESPHome",
                    description="Serial proxy",
                ),
            ]
        ),
    ):
        assert await async_setup_component(hass, DOMAIN, {"usb": {}})
        await hass.async_block_till_done()
        assert await async_setup_component(hass, "llm", {})
        llm_context = llm.LLMContext(
            platform="test",
            context=Context(user_id=hass_admin_user.id),
            language="*",
            assistant="conversation",
            device_id=None,
        )
        yield await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)


async def _call(llm_api: llm.APIInstance) -> llm.ToolResult:
    """Call the tool."""
    return await llm_api.async_call_tool(
        llm.ToolInput(tool_name=TOOL_NAME, tool_args={})
    )


async def test_tools(llm_api: llm.APIInstance) -> None:
    """Test the Home Assistant API has the tool."""
    assert TOOL_NAME in [tool.name for tool in llm_api.tools]


async def test_get_serial_ports(hass: HomeAssistant, llm_api: llm.APIInstance) -> None:
    """Test the serial ports with their integrations, flows and usage."""
    mock_integration(hass, MockModule("test_usb", dependencies=["usb"]))
    mock_platform(hass, "test_usb.config_flow", None)
    MockConfigEntry(
        domain="test_usb",
        title="Test USB",
        entry_id="01J00000000000000000001001",
        data={"device": ESPHOME_PORT},
    ).add_to_hass(hass)
    MockConfigEntry(
        domain="test_usb",
        title="Unplugged",
        entry_id="01J00000000000000000001002",
        data={"device": TTY_USB1},
    ).add_to_hass(hass)

    with mock_config_flow("test_usb", MockUsbFlow):
        flow = await hass.config_entries.flow.async_init(
            "test_usb",
            context={"source": SOURCE_USB},
            data=usb_service_info_from_device(USB0_PORT),
        )

        assert (await _call(llm_api)).data == {
            "serial_ports": [
                {
                    "device": TTY_USB0,
                    "description": "CP2102 USB to UART",
                    "manufacturer": "Silicon Labs",
                    "serial_number": "001234",
                    "vid": "10C4",
                    "pid": "EA60",
                    "integrations": ["test_usb"],
                    "flow_ids": [f"test_usb:{flow['flow_id'][-4:]}"],
                },
                {
                    "device": ESPHOME_PORT,
                    "description": "Serial proxy",
                    "manufacturer": "ESPHome",
                    "serial_number": "01JZ-uart0",
                    "used_by": [
                        {
                            "kind": "config_entry",
                            "title": "Test USB",
                            "active": False,
                            "integration": "test_usb",
                            "config_entry": "test_usb:1001",
                        }
                    ],
                },
                {
                    "device": TTY_USB1,
                    "present": False,
                    "used_by": [
                        {
                            "kind": "config_entry",
                            "title": "Unplugged",
                            "active": False,
                            "integration": "test_usb",
                            "config_entry": "test_usb:1002",
                        }
                    ],
                },
            ]
        }


async def test_get_serial_ports_error(llm_api: llm.APIInstance) -> None:
    """Test a failed scan of the serial ports."""
    with patch_scanned_serial_ports(side_effect=OSError("no access")):
        result = await _call(llm_api)
    assert result.error
    assert result.data == {"error": "Failed to list the serial ports: no access"}
