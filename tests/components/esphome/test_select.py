"""Test ESPHome selects."""

from unittest.mock import call

from aioesphomeapi import APIClient, SelectInfo, SelectState, VoiceAssistantFeature
from aioesphomeapi.core import TimeoutAPIError
import pytest

from homeassistant.components.assist_pipeline import indexed_select_key
from homeassistant.components.assist_satellite import (
    AssistSatelliteConfiguration,
    AssistSatelliteWakeWord,
)
from homeassistant.components.esphome.const import (
    DOMAIN,
    NO_WAKE_WORD,
    VOICE_ASSISTANT_SELECT_COUNT,
    VOICE_ASSISTANT_SELECT_KEYS,
    WAKE_WORD_SELECT_KEY,
)
from homeassistant.components.select import (
    DOMAIN as SELECT_DOMAIN,
    SelectService,
    SelectServiceArgument,
)
from homeassistant.const import Platform, TargetKey
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .common import get_satellite_entity
from .conftest import (
    MockESPHomeDeviceType,
    MockGenericDeviceEntryType,
    reconnect_with_updated_entity_info,
)

# The satellite waits for the configuration of a device that announces
WAKE_WORD_FLAGS = VoiceAssistantFeature.VOICE_ASSISTANT | VoiceAssistantFeature.ANNOUNCE
WAKE_WORD_SELECT_KEYS = tuple(
    indexed_select_key(WAKE_WORD_SELECT_KEY, index)
    for index in range(VOICE_ASSISTANT_SELECT_COUNT)
)
WAKE_WORD_ENTITY_IDS = ("select.test_wake_word", "select.test_wake_word_2")


def _config_with_wake_words() -> AssistSatelliteConfiguration:
    """Return the configuration of a device that has wake words."""
    return AssistSatelliteConfiguration(
        available_wake_words=[
            AssistSatelliteWakeWord("okay_nabu", "Okay Nabu", ["en"]),
            AssistSatelliteWakeWord("hey_jarvis", "Hey Jarvis", ["en"]),
        ],
        active_wake_words=["okay_nabu"],
        max_active_wake_words=1,
    )


def _config_without_wake_words() -> AssistSatelliteConfiguration:
    """Return the configuration of a device that has no wake words."""
    return AssistSatelliteConfiguration(
        available_wake_words=[], active_wake_words=[], max_active_wake_words=0
    )


async def test_voice_assistant_select_keys_match_the_entities(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test VOICE_ASSISTANT_SELECT_KEYS names every select the platform builds."""
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()

    # The device offers no selects of its own, so these are the voice assistant's
    assert {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(
            entity_registry, device.entry.entry_id
        )
        if entry.domain == Platform.SELECT
    } == {
        f"{device.device_info.mac_address}-{key}" for key in VOICE_ASSISTANT_SELECT_KEYS
    }


async def test_selects_keep_their_choice_when_a_voice_assistant_returns(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test a re-added select restores the option that was chosen before."""
    flags = VoiceAssistantFeature.VOICE_ASSISTANT
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": flags},
    )
    await hass.async_block_till_done()

    unique_id = f"{device.device_info.mac_address}-vad_sensitivity"
    entity_id = entity_registry.async_get_entity_id(Platform.SELECT, DOMAIN, unique_id)
    await hass.services.async_call(
        SELECT_DOMAIN,
        SelectService.SELECT_OPTION,
        {
            TargetKey.ENTITY_ID: entity_id,
            SelectServiceArgument.OPTION: "aggressive",
        },
        blocking=True,
    )
    assert hass.states.get(entity_id).state == "aggressive"

    await reconnect_with_updated_entity_info(
        hass, device, [], device_info={"voice_assistant_feature_flags": 0}
    )
    assert (
        entity_registry.async_get_entity_id(Platform.SELECT, DOMAIN, unique_id) is None
    )

    await reconnect_with_updated_entity_info(
        hass, device, [], device_info={"voice_assistant_feature_flags": flags}
    )
    # The registry entry went, but RestoreEntity keeps the choice by entity id
    assert hass.states.get(entity_id).state == "aggressive"


async def test_selects_added_when_a_voice_assistant_appears(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the voice assistant selects are added when a device gains one.

    The device has a select of its own, so the platform is already set up when
    the voice assistant appears and is not forwarded a second time.
    """
    entity_info = [
        SelectInfo(object_id="myselect", key=1, name="my select", options=["a", "b"])
    ]
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        entity_info=entity_info,
        states=[SelectState(key=1, state="a")],
        device_info={},
    )
    await hass.async_block_till_done()
    assert hass.states.get("select.test_my_select") is not None
    assert hass.states.get("select.test_assistant") is None

    await reconnect_with_updated_entity_info(
        hass,
        device,
        entity_info,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )

    for entity_id in (
        "select.test_assistant",
        "select.test_assistant_2",
        "select.test_finished_speaking_detection",
        "select.test_wake_word",
        "select.test_wake_word_2",
    ):
        assert hass.states.get(entity_id) is not None, entity_id


async def test_selects_removed_when_the_platform_was_never_forwarded(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test selects left by an earlier run go on a device that offers nothing.

    The select platform is only forwarded for a device that offers a voice
    assistant or has selects of its own, so a device with neither has nothing of
    this module running to remove what it left behind.
    """
    mac_address = "11:22:33:44:55:AA"
    for key in VOICE_ASSISTANT_SELECT_KEYS:
        entity_registry.async_get_or_create(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )

    device = await mock_esphome_device(mock_client=mock_client, device_info={})
    await hass.async_block_till_done()

    # The device has no selects of its own either, so the platform really is
    # never forwarded and nothing in select.py runs for this entry
    assert Platform.SELECT not in device.entry.runtime_data.loaded_platforms

    for key in VOICE_ASSISTANT_SELECT_KEYS:
        assert not entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key


async def test_selects_restored_when_a_voice_assistant_returns(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the selects come back when a device offers a voice assistant again."""
    entity_info = [
        SelectInfo(object_id="myselect", key=1, name="my select", options=["a", "b"])
    ]
    flags = WAKE_WORD_FLAGS
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        entity_info=entity_info,
        states=[SelectState(key=1, state="a")],
        device_info={"voice_assistant_feature_flags": flags},
    )
    await hass.async_block_till_done()
    mac_address = device.device_info.mac_address

    await reconnect_with_updated_entity_info(
        hass, device, entity_info, device_info={"voice_assistant_feature_flags": 0}
    )
    for key in VOICE_ASSISTANT_SELECT_KEYS:
        assert not entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key

    await reconnect_with_updated_entity_info(
        hass, device, entity_info, device_info={"voice_assistant_feature_flags": flags}
    )
    for key in VOICE_ASSISTANT_SELECT_KEYS:
        assert entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key

    # A registry row is not an entity: the re-added select has to be live
    assert hass.states.get("select.test_wake_word") is not None


async def test_selects_removed_when_a_voice_assistant_goes_away(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the voice assistant selects go when a device stops offering one."""
    entity_info = [
        SelectInfo(object_id="myselect", key=1, name="my select", options=["a", "b"])
    ]
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        entity_info=entity_info,
        states=[SelectState(key=1, state="a")],
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()

    mac_address = device.device_info.mac_address
    for key in VOICE_ASSISTANT_SELECT_KEYS:
        assert entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key

    await reconnect_with_updated_entity_info(
        hass, device, entity_info, device_info={"voice_assistant_feature_flags": 0}
    )

    for key in VOICE_ASSISTANT_SELECT_KEYS:
        assert not entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key

    # The device's own select is untouched: nothing is unloaded or reloaded
    state = hass.states.get("select.test_my_select")
    assert state is not None
    assert state.state == "a"


@pytest.mark.usefixtures("mock_voice_assistant_v1_entry")
async def test_pipeline_selector(
    hass: HomeAssistant,
) -> None:
    """Test assist pipeline selector."""

    state = hass.states.get("select.test_assistant")
    assert state is not None
    assert state.state == "preferred"


@pytest.mark.usefixtures("mock_voice_assistant_v1_entry")
async def test_secondary_pipeline_selector(
    hass: HomeAssistant,
) -> None:
    """Test secondary assist pipeline selector."""

    state = hass.states.get("select.test_assistant_2")
    assert state is not None
    assert state.state == "preferred"


@pytest.mark.usefixtures("mock_voice_assistant_v1_entry")
async def test_vad_sensitivity_select(
    hass: HomeAssistant,
) -> None:
    """Test VAD sensitivity select.

    Functionality is tested in assist_pipeline/test_select.py.
    This test is only to ensure it is set up.
    """
    state = hass.states.get("select.test_finished_speaking_detection")
    assert state is not None
    assert state.state == "default"


@pytest.mark.parametrize(
    ("device_config", "expected_states"),
    [
        (_config_with_wake_words(), ("Okay Nabu", NO_WAKE_WORD)),
        (_config_without_wake_words(), (None, None)),
    ],
)
async def test_wake_word_selects_when_the_device_does_not_announce(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
    device_config: AssistSatelliteConfiguration,
    expected_states: tuple[str | None, str | None],
) -> None:
    """Test a device that does not announce is asked for its wake words."""
    mac_address = "11:22:33:44:55:AA"
    for key in WAKE_WORD_SELECT_KEYS:
        entity_registry.async_get_or_create(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
    mock_client.get_voice_assistant_configuration.return_value = device_config

    await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
        },
    )
    # The satellite does not wait for the configuration of this device
    await hass.async_block_till_done(wait_background_tasks=True)

    for key, expected_state in zip(WAKE_WORD_SELECT_KEYS, expected_states, strict=True):
        entity_id = entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
        if expected_state is None:
            assert entity_id is None, key
        else:
            assert entity_id is not None, key
            assert hass.states.get(entity_id).state == expected_state


async def test_select_generic_entity(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_generic_device_entry: MockGenericDeviceEntryType,
) -> None:
    """Test a generic select entity."""
    entity_info = [
        SelectInfo(
            object_id="myselect",
            key=1,
            name="my select",
            options=["a", "b"],
        )
    ]
    states = [SelectState(key=1, state="a")]
    user_service = []
    await mock_generic_device_entry(
        mock_client=mock_client,
        entity_info=entity_info,
        user_service=user_service,
        states=states,
    )
    state = hass.states.get("select.test_my_select")
    assert state is not None
    assert state.state == "a"

    await hass.services.async_call(
        SELECT_DOMAIN,
        SelectService.SELECT_OPTION,
        {
            TargetKey.ENTITY_ID: "select.test_my_select",
            SelectServiceArgument.OPTION: "b",
        },
        blocking=True,
    )
    mock_client.select_command.assert_has_calls([call(1, "b", device_id=0)])


async def test_wake_word_select_no_wake_words(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test there are no wake word selects when there are no available wake words."""
    device_config = AssistSatelliteConfiguration(
        available_wake_words=[],
        active_wake_words=[],
        max_active_wake_words=1,
    )
    mock_client.get_voice_assistant_configuration.return_value = device_config

    mock_device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE
        },
    )
    await hass.async_block_till_done()

    satellite = get_satellite_entity(hass, mock_device.device_info.mac_address)
    assert satellite is not None
    assert not satellite.async_get_configuration().available_wake_words

    for entity_id in WAKE_WORD_ENTITY_IDS:
        assert hass.states.get(entity_id) is None, entity_id
        assert entity_registry.async_get(entity_id) is None, entity_id


async def test_wake_word_select_zero_max_wake_words(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test there are no wake word selects when max wake words is zero."""
    device_config = AssistSatelliteConfiguration(
        available_wake_words=[
            AssistSatelliteWakeWord("okay_nabu", "Okay Nabu", ["en"]),
        ],
        active_wake_words=[],
        max_active_wake_words=0,
    )
    mock_client.get_voice_assistant_configuration.return_value = device_config

    mock_device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE
        },
    )
    await hass.async_block_till_done()

    satellite = get_satellite_entity(hass, mock_device.device_info.mac_address)
    assert satellite is not None
    assert satellite.async_get_configuration().max_active_wake_words == 0

    for entity_id in WAKE_WORD_ENTITY_IDS:
        assert hass.states.get(entity_id) is None, entity_id
        assert entity_registry.async_get(entity_id) is None, entity_id


async def test_wake_word_select_no_active_wake_words(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test wake word select has no wake word selected if none are active."""
    device_config = AssistSatelliteConfiguration(
        available_wake_words=[
            AssistSatelliteWakeWord("okay_nabu", "Okay Nabu", ["en"]),
            AssistSatelliteWakeWord("hey_jarvis", "Hey Jarvis", ["en"]),
        ],
        active_wake_words=[],
        max_active_wake_words=1,
    )
    mock_client.get_voice_assistant_configuration.return_value = device_config

    mock_device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE
        },
    )
    await hass.async_block_till_done()

    satellite = get_satellite_entity(hass, mock_device.device_info.mac_address)
    assert satellite is not None
    assert not satellite.async_get_configuration().active_wake_words

    # No wake words should be selected
    for entity_id in ("select.test_wake_word", "select.test_wake_word_2"):
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.state == NO_WAKE_WORD


async def test_wake_word_select_first_active_wake_word(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test wake word select uses first available wake word if one is active."""
    device_config = AssistSatelliteConfiguration(
        available_wake_words=[
            AssistSatelliteWakeWord("okay_nabu", "Okay Nabu", ["en"]),
            AssistSatelliteWakeWord("hey_jarvis", "Hey Jarvis", ["en"]),
        ],
        active_wake_words=["okay_nabu"],
        max_active_wake_words=1,
    )
    mock_client.get_voice_assistant_configuration.return_value = device_config

    mock_device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": VoiceAssistantFeature.VOICE_ASSISTANT
            | VoiceAssistantFeature.ANNOUNCE
        },
    )
    await hass.async_block_till_done()

    satellite = get_satellite_entity(hass, mock_device.device_info.mac_address)
    assert satellite is not None

    # First wake word should be selected
    state = hass.states.get("select.test_wake_word")
    assert state is not None
    assert state.state == "Okay Nabu"

    # Second wake word should not be selected
    state_2 = hass.states.get("select.test_wake_word_2")
    assert state_2 is not None
    assert state_2.state == NO_WAKE_WORD


async def test_wake_word_selects_removed_from_registry_without_wake_words(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test selects left by an earlier run go when the device has no wake words."""
    mac_address = "11:22:33:44:55:AA"
    for key in WAKE_WORD_SELECT_KEYS:
        entity_registry.async_get_or_create(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_without_wake_words()
    )

    await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()

    for key in WAKE_WORD_SELECT_KEYS:
        assert not entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        ), key
    # The other voice assistant selects stay
    assert hass.states.get("select.test_assistant") is not None


@pytest.mark.parametrize(
    "flags", [WAKE_WORD_FLAGS, VoiceAssistantFeature.VOICE_ASSISTANT]
)
async def test_wake_word_selects_kept_in_registry_without_configuration(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
    flags: VoiceAssistantFeature,
) -> None:
    """Test selects stay in the registry when the device does not answer.

    Without a configuration it is not known whether the device has wake words.
    """
    mac_address = "11:22:33:44:55:AA"
    for key in WAKE_WORD_SELECT_KEYS:
        entity_registry.async_get_or_create(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
    mock_client.get_voice_assistant_configuration.side_effect = TimeoutAPIError

    await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": flags},
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    mock_client.get_voice_assistant_configuration.assert_called_once()
    assert get_satellite_entity(hass, mac_address) is not None
    for key in WAKE_WORD_SELECT_KEYS:
        entity_id = entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
        assert entity_id is not None, key
        assert hass.states.get(entity_id) is None, key


async def test_wake_word_selects_added_when_wake_words_arrive(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the wake word selects are added when a device gains wake words."""
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_without_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()
    for entity_id in WAKE_WORD_ENTITY_IDS:
        assert hass.states.get(entity_id) is None, entity_id

    # A firmware update makes the device reconnect with a new configuration
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    await reconnect_with_updated_entity_info(hass, device, [])

    state = hass.states.get("select.test_wake_word")
    assert state is not None
    assert state.state == "Okay Nabu"
    assert state.attributes["options"] == [NO_WAKE_WORD, "Hey Jarvis", "Okay Nabu"]
    state_2 = hass.states.get("select.test_wake_word_2")
    assert state_2 is not None
    assert state_2.state == NO_WAKE_WORD


async def test_wake_word_selects_removed_when_wake_words_go_away(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the wake word selects go when a device loses its wake words."""
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()
    assert hass.states.get("select.test_wake_word").state == "Okay Nabu"

    mock_client.get_voice_assistant_configuration.return_value = (
        _config_without_wake_words()
    )
    await reconnect_with_updated_entity_info(hass, device, [])

    for entity_id in WAKE_WORD_ENTITY_IDS:
        assert hass.states.get(entity_id) is None, entity_id
        assert entity_registry.async_get(entity_id) is None, entity_id
    assert not device.entry.runtime_data.assist_satellite_wake_words
    assert hass.states.get("select.test_assistant") is not None

    # The selects come back with the wake words
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    await reconnect_with_updated_entity_info(hass, device, [])

    assert hass.states.get("select.test_wake_word").state == "Okay Nabu"
    assert hass.states.get("select.test_wake_word_2").state == NO_WAKE_WORD


async def test_wake_word_selects_updated_when_wake_words_change(
    hass: HomeAssistant,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the wake word selects follow a device that changes its wake words."""
    mock_client.get_voice_assistant_configuration.return_value = (
        _config_with_wake_words()
    )
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={"voice_assistant_feature_flags": WAKE_WORD_FLAGS},
    )
    await hass.async_block_till_done()
    assert hass.states.get("select.test_wake_word").state == "Okay Nabu"

    mock_client.get_voice_assistant_configuration.return_value = (
        AssistSatelliteConfiguration(
            available_wake_words=[
                AssistSatelliteWakeWord("hey_mycroft", "Hey Mycroft", ["en"]),
            ],
            active_wake_words=[],
            max_active_wake_words=1,
        )
    )
    await reconnect_with_updated_entity_info(hass, device, [])

    for entity_id in WAKE_WORD_ENTITY_IDS:
        state = hass.states.get(entity_id)
        assert state is not None, entity_id
        assert state.state == NO_WAKE_WORD
        assert state.attributes["options"] == [NO_WAKE_WORD, "Hey Mycroft"]


@pytest.mark.parametrize(
    ("esphome_version", "max_active_wake_words", "expected_states"),
    [
        ("2027.1.0", 1, ("Okay Nabu", None)),
        ("2027.1.0", 2, ("Okay Nabu", NO_WAKE_WORD)),
        ("2027.1.0", 3, ("Okay Nabu", NO_WAKE_WORD)),
        # Older firmware reports 1, but it activates each wake word it gets
        ("2026.12.0", 1, ("Okay Nabu", NO_WAKE_WORD)),
    ],
)
async def test_wake_word_select_count_follows_the_device(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
    esphome_version: str,
    max_active_wake_words: int,
    expected_states: tuple[str | None, str | None],
) -> None:
    """Test there is one wake word select for each wake word that can be active."""
    mac_address = "11:22:33:44:55:AA"
    for key in WAKE_WORD_SELECT_KEYS:
        entity_registry.async_get_or_create(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
    device_config = _config_with_wake_words()
    device_config.max_active_wake_words = max_active_wake_words
    mock_client.get_voice_assistant_configuration.return_value = device_config

    await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": WAKE_WORD_FLAGS,
            "esphome_version": esphome_version,
        },
    )
    await hass.async_block_till_done()

    for key, expected_state in zip(WAKE_WORD_SELECT_KEYS, expected_states, strict=True):
        entity_id = entity_registry.async_get_entity_id(
            Platform.SELECT, DOMAIN, f"{mac_address}-{key}"
        )
        if expected_state is None:
            assert entity_id is None, key
        else:
            assert entity_id is not None, key
            assert hass.states.get(entity_id).state == expected_state


async def test_wake_word_select_count_changes_with_the_firmware(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    mock_client: APIClient,
    mock_esphome_device: MockESPHomeDeviceType,
) -> None:
    """Test the second wake word select goes when the device allows one wake word."""
    device_config = _config_with_wake_words()
    mock_client.get_voice_assistant_configuration.return_value = device_config
    device = await mock_esphome_device(
        mock_client=mock_client,
        device_info={
            "voice_assistant_feature_flags": WAKE_WORD_FLAGS,
            "esphome_version": "2026.12.0",
        },
    )
    await hass.async_block_till_done()

    # Both selects use the wake word that stays active on the device
    await hass.services.async_call(
        SELECT_DOMAIN,
        SelectService.SELECT_OPTION,
        {
            TargetKey.ENTITY_ID: "select.test_wake_word_2",
            SelectServiceArgument.OPTION: "Okay Nabu",
        },
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    wake_words = device.entry.runtime_data.assist_satellite_wake_words
    assert wake_words == {0: "okay_nabu", 1: "okay_nabu"}

    await reconnect_with_updated_entity_info(
        hass, device, [], device_info={"esphome_version": "2027.1.0"}
    )

    assert hass.states.get("select.test_wake_word").state == "Okay Nabu"
    assert hass.states.get("select.test_wake_word_2") is None
    assert entity_registry.async_get("select.test_wake_word_2") is None
    assert wake_words == {0: "okay_nabu"}

    device_config.max_active_wake_words = 2
    await reconnect_with_updated_entity_info(hass, device, [])

    assert hass.states.get("select.test_wake_word").state == "Okay Nabu"
    # The select that returns restores its choice, which is still active
    assert hass.states.get("select.test_wake_word_2").state == "Okay Nabu"
    assert wake_words == {0: "okay_nabu", 1: "okay_nabu"}
