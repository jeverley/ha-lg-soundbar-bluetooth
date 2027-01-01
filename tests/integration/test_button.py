"""Tests for the speaker test buttons."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lg_soundbar_bluetooth.const import CONF_FEATURES
from custom_components.lg_soundbar_bluetooth.vendor.lg_soundbar_bluetooth.testing import (
    FakeSoundbar,
    Frame,
)
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FEATURES
from .test_init import setup, wait_for

MAIN = "button.lg_g1_xx_test_main_speaker"
SUBWOOFER = "button.lg_g1_xx_test_subwoofer"
REAR_LEFT = "button.lg_g1_xx_test_rear_left_speaker"
REAR_RIGHT = "button.lg_g1_xx_test_rear_right_speaker"
REARS = "button.lg_g1_xx_test_rear_speakers"
MUTE = (0x0D, 0x44)


@pytest.fixture
def s65tr(soundbar: FakeSoundbar) -> FakeSoundbar:
    """Give the fake the flags of a soundbar with the speaker by speaker check."""
    flags = bytearray(soundbar.feature_flags)
    flags[9] |= 0x80
    soundbar.feature_flags = bytes(flags)
    # Subwoofer and rear speaker state notifications, no speaker mute flag.
    soundbar.feature_flags_2 = bytes([0x03])
    return soundbar


@pytest.fixture
def offered(config_entry: MockConfigEntry) -> MockConfigEntry:
    """Return an entry that stores the speaker test as offered."""
    return MockConfigEntry(
        domain=config_entry.domain,
        title=config_entry.title,
        unique_id=config_entry.unique_id,
        data={
            **config_entry.data,
            CONF_FEATURES: {**FEATURES, "speaker_mute": True},
        },
        options=config_entry.options,
    )


async def press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: entity_id}, blocking=True
    )


def mutes(soundbar: FakeSoundbar) -> list[bytes]:
    """Return the masks sent, leaving out queries for the muted speakers."""
    return [
        f.payload for f in soundbar.sent if (f.major, f.minor) == MUTE and f.payload
    ]


@pytest.mark.usefixtures("mock_client")
async def test_a_button_plays_only_its_speaker_then_unmutes(
    hass: HomeAssistant, s65tr: FakeSoundbar, offered: MockConfigEntry
) -> None:
    with patch("custom_components.lg_soundbar_bluetooth.button.TEST_SECONDS", 0.1):
        await setup(hass, offered)
        # The test build asks for the muted speakers; nothing is muted.
        assert Frame(0x0D, 0x44) in s65tr.sent
        assert mutes(s65tr) == []
        for entity_id, mask in (
            (MAIN, 0x1A),
            (SUBWOOFER, 0x19),
            (REAR_LEFT, 0x13),
            (REAR_RIGHT, 0x0B),
            (REARS, 0x03),
        ):
            s65tr.sent.clear()
            await press(hass, entity_id)
            await wait_for(lambda m=mask: mutes(s65tr) == [bytes([m]), b"\x00"])
    assert s65tr.muted_speakers == 0
    await hass.config_entries.async_unload(offered.entry_id)


@pytest.mark.usefixtures("mock_client")
async def test_a_new_test_replaces_a_running_one(
    hass: HomeAssistant, s65tr: FakeSoundbar, offered: MockConfigEntry
) -> None:
    with patch("custom_components.lg_soundbar_bluetooth.button.TEST_SECONDS", 0.3):
        await setup(hass, offered)
        await press(hass, MAIN)
        await press(hass, SUBWOOFER)
        await wait_for(lambda: s65tr.muted_speakers == 0)
    # No unmute between the two: the subwoofer test took over.
    assert mutes(s65tr) == [b"\x1a", b"\x19", b"\x00"]
    await hass.config_entries.async_unload(offered.entry_id)


@pytest.mark.usefixtures("mock_client")
async def test_unloading_unmutes_a_running_test(
    hass: HomeAssistant, s65tr: FakeSoundbar, offered: MockConfigEntry
) -> None:
    with patch("custom_components.lg_soundbar_bluetooth.button.TEST_SECONDS", 60):
        await setup(hass, offered)
        await press(hass, REAR_LEFT)
        await wait_for(lambda: s65tr.muted_speakers == 0x13)
        await hass.config_entries.async_unload(offered.entry_id)
    assert s65tr.muted_speakers == 0


@pytest.mark.usefixtures("mock_client")
async def test_speakers_reported_muted_outside_a_test_are_unmuted(
    hass: HomeAssistant, s65tr: FakeSoundbar, offered: MockConfigEntry
) -> None:
    # With the speaker mute flag, the muted speakers are asked for at start-up.
    s65tr.feature_flags_2 = bytes([0x07])
    s65tr.muted_speakers = 0x1A
    await setup(hass, offered)
    await wait_for(lambda: s65tr.muted_speakers == 0)
    await hass.config_entries.async_unload(offered.entry_id)


@pytest.mark.usefixtures("mock_client")
async def test_a_g1_has_no_speaker_test(
    hass: HomeAssistant,
    soundbar: FakeSoundbar,
    config_entry: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    await setup(hass, config_entry)
    await hass.async_block_till_done()
    assert hass.states.get(MAIN) is None
    assert not config_entry.data[CONF_FEATURES]["speaker_mute"]
    assert mutes(soundbar) == []
    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.usefixtures("mock_client")
async def test_buttons_follow_the_speakers(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    offered: MockConfigEntry,
    entity_registry: er.EntityRegistry,
) -> None:
    # No rear level and no rear speaker state flag: no rear buttons.
    flags = bytearray(s65tr.feature_flags)
    flags[3] &= ~0x80
    s65tr.feature_flags = bytes(flags)
    s65tr.feature_flags_2 = bytes([0x01])
    await setup(hass, offered)
    # The stored features change, so the entry reloads with them.
    await wait_for(
        lambda: (
            hass.states.get(REAR_LEFT) is None
            and hass.states.get(SUBWOOFER) is not None
        ),
        timeout=5,
    )
    assert hass.states.get(MAIN) is not None
    assert entity_registry.async_get(REAR_RIGHT) is None
    assert entity_registry.async_get(REARS) is None
    entry = entity_registry.async_get(MAIN)
    assert entry is not None
    assert entry.entity_category == er.EntityCategory.DIAGNOSTIC
    await hass.config_entries.async_unload(offered.entry_id)
