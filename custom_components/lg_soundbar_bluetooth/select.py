"""Speaker test for LG Soundbars via Bluetooth."""

from __future__ import annotations

import contextlib
from typing import override

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from lg_soundbar_bluetooth import LGSoundbarError, Speaker, UtilityCommand

from . import LGSoundbarConfigEntry
from .const import (
    CONF_FEATURES,
    FEATURE_LEVELS,
    FEATURE_REAR_STATE,
    FEATURE_SPEAKER_MUTE,
    FEATURE_WOOFER_STATE,
)
from .entity import LGSoundbarEntity, async_remove_unoffered

PARALLEL_UPDATES = 0

ALL = Speaker(0)
REARS = Speaker.REAR_LEFT | Speaker.REAR_RIGHT
EVERY_SPEAKER = Speaker.MAIN | Speaker.SUBWOOFER | REARS

# Each option, and the speakers it plays; the others are muted.
OPTION_ALL = "all"
PLAYED: dict[str, Speaker] = {
    "main": Speaker.MAIN,
    "subwoofer": Speaker.SUBWOOFER,
    "rear_left": Speaker.REAR_LEFT,
    "rear_right": Speaker.REAR_RIGHT,
    "rears": REARS,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LGSoundbarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the speaker test when the soundbar offers it."""
    features = entry.data.get(CONF_FEATURES, {})
    if not features.get(FEATURE_SPEAKER_MUTE):
        async_remove_unoffered(hass, entry, Platform.SELECT, ["speaker_test"])
        return
    levels = set(features.get(FEATURE_LEVELS, []))
    options = [OPTION_ALL, "main"]
    if UtilityCommand.WOOFER_LEVEL in levels or features.get(FEATURE_WOOFER_STATE):
        options.append("subwoofer")
    if UtilityCommand.REAR_LEVEL in levels or features.get(FEATURE_REAR_STATE):
        options += ["rear_left", "rear_right", "rears"]
    async_add_entities([LGSoundbarSpeakerTestSelect(entry, options)])


class LGSoundbarSpeakerTestSelect(LGSoundbarEntity, SelectEntity):
    """Plays only the chosen speakers, as the LG app's sound check does.

    The others are muted. Choosing "All speakers" unmutes them. Each new
    connection unmutes them too, in case one dropped while a speaker was
    muted, and so does removing the entity.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "speaker_test"

    def __init__(self, entry: LGSoundbarConfigEntry, options: list[str]) -> None:
        """Initialise the speaker test."""
        super().__init__(entry, "speaker_test")
        self._attr_options = options
        # Whether this connection has been unmuted yet.
        self._unmuted = False

    @property
    @override
    def current_option(self) -> str | None:
        """Return the speakers playing, as the soundbar echoed them."""
        muted = self.client.state.muted_speakers
        if not muted:
            return OPTION_ALL
        for option, played in PLAYED.items():
            if option in self.options and muted == EVERY_SPEAKER & ~played:
                return option
        return None

    @override
    async def async_select_option(self, option: str) -> None:
        """Mute every speaker but the chosen ones."""
        muted = ALL if option == OPTION_ALL else EVERY_SPEAKER & ~PLAYED[option]
        await self._command(self.client.mute_speakers(muted))

    @callback
    @override
    def _handle_update(self) -> None:
        if not self.client.connected:
            self._unmuted = False
        elif not self._unmuted and self.client.state.muted_speakers is None:
            # Not set on this connection: unmute, in case an earlier one
            # dropped with a speaker muted.
            self._unmuted = True
            self.hass.async_create_task(self._async_unmute())
        super()._handle_update()

    async def _async_unmute(self) -> None:
        with contextlib.suppress(LGSoundbarError):
            await self.client.mute_speakers(ALL)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Unmute the speakers before going away."""
        if self.client.connected and self.client.state.muted_speakers:
            await self._async_unmute()
