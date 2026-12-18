"""Tests for the speaker test."""

from __future__ import annotations

from lg_soundbar_bluetooth.testing import FakeSoundbar, Frame
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lg_soundbar_bluetooth.const import CONF_FEATURES
from homeassistant.components.select import (
    ATTR_OPTION,
    ATTR_OPTIONS,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FEATURES
from .test_init import setup, update, wait_for

SPEAKER_TEST = "select.lg_g1_xx_speaker_test"


async def select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: SPEAKER_TEST, ATTR_OPTION: option},
        blocking=True,
    )


@pytest.mark.usefixtures("mock_client")
async def test_speaker_test_plays_only_the_chosen_speakers(
    hass: HomeAssistant, soundbar: FakeSoundbar, config_entry: MockConfigEntry
) -> None:
    await setup(hass, config_entry)
    # Unmuted as the connection opened.
    await wait_for(lambda: Frame(0x0D, 0x44, b"\x00") in soundbar.sent)
    await hass.async_block_till_done()
    state = hass.states.get(SPEAKER_TEST)
    assert state is not None
    assert state.state == "all"
    # The G1 has a woofer level and a rear level.
    assert state.attributes[ATTR_OPTIONS] == [
        "all",
        "main",
        "subwoofer",
        "rear_left",
        "rear_right",
        "rears",
    ]

    for option, mask in (
        ("main", 0x1A),
        ("subwoofer", 0x19),
        ("rear_left", 0x13),
        ("rear_right", 0x0B),
        ("rears", 0x03),
        ("all", 0x00),
    ):
        await select(hass, option)
        assert soundbar.sent[-1] == Frame(0x0D, 0x44, bytes((mask,)))
        # Shown as the soundbar echoed it.
        await wait_for(
            lambda option=option: hass.states.get(SPEAKER_TEST).state == option
        )


@pytest.mark.usefixtures("mock_client")
async def test_speaker_test_without_rear_speakers(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    features = {**FEATURES, "levels": [0x1A, 0x1B, 0x26, 0x2B]}
    update(hass, config_entry, data={**config_entry.data, CONF_FEATURES: features})
    await setup(hass, config_entry, connected=False)
    state = hass.states.get(SPEAKER_TEST)
    assert state is not None
    assert state.attributes[ATTR_OPTIONS] == ["all", "main", "subwoofer"]


@pytest.mark.usefixtures("mock_client")
async def test_speaker_test_is_not_offered_without_the_flag(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        SELECT_DOMAIN,
        "lg_soundbar_bluetooth",
        f"{config_entry.unique_id}_speaker_test",
        config_entry=config_entry,
    )
    features = {**FEATURES, "speaker_mute": False}
    update(hass, config_entry, data={**config_entry.data, CONF_FEATURES: features})
    await setup(hass, config_entry, connected=False)
    assert hass.states.get(SPEAKER_TEST) is None
    assert (
        registry.async_get_entity_id(
            SELECT_DOMAIN,
            "lg_soundbar_bluetooth",
            f"{config_entry.unique_id}_speaker_test",
        )
        is None
    )


@pytest.mark.usefixtures("mock_client")
async def test_speakers_are_unmuted_on_unload(
    hass: HomeAssistant, soundbar: FakeSoundbar, config_entry: MockConfigEntry
) -> None:
    await setup(hass, config_entry)
    await select(hass, "subwoofer")
    await wait_for(lambda: hass.states.get(SPEAKER_TEST).state == "subwoofer")
    soundbar.sent.clear()
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert Frame(0x0D, 0x44, b"\x00") in soundbar.sent
