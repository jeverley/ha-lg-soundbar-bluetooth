"""Speaker test for LG Soundbars via Bluetooth."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import override

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LGSoundbarConfigEntry
from .const import (
    CONF_FEATURES,
    FEATURE_LEVELS,
    FEATURE_REAR_STATE,
    FEATURE_SPEAKER_MUTE,
    FEATURE_WOOFER_STATE,
)
from .entity import LGSoundbarEntity, async_remove_unoffered
from .vendor.lg_soundbar_bluetooth import (
    LGSoundbar,
    LGSoundbarError,
    Speaker,
    UtilityCommand,
)

PARALLEL_UPDATES = 0

EVERY_SPEAKER = (
    Speaker.MAIN | Speaker.SUBWOOFER | Speaker.REAR_LEFT | Speaker.REAR_RIGHT
)
# How long a test plays one speaker before the others are unmuted.
TEST_SECONDS = 5.0


@dataclass(frozen=True, kw_only=True)
class SpeakerTestDescription(ButtonEntityDescription):
    """Describes a speaker test button."""

    speaker: Speaker


MAIN = SpeakerTestDescription(
    key="test_main", translation_key="test_main", speaker=Speaker.MAIN
)
SUBWOOFER = SpeakerTestDescription(
    key="test_subwoofer", translation_key="test_subwoofer", speaker=Speaker.SUBWOOFER
)
REARS = (
    SpeakerTestDescription(
        key="test_rear_left",
        translation_key="test_rear_left",
        speaker=Speaker.REAR_LEFT,
    ),
    SpeakerTestDescription(
        key="test_rear_right",
        translation_key="test_rear_right",
        speaker=Speaker.REAR_RIGHT,
    ),
    # Not in LG's app, which tests each rear on its own; the soundbar plays
    # both rears alone as well, which checks that they are in balance.
    SpeakerTestDescription(
        key="test_rears",
        translation_key="test_rears",
        speaker=Speaker.REAR_LEFT | Speaker.REAR_RIGHT,
    ),
)
ALL_KEYS = [MAIN.key, SUBWOOFER.key, *(description.key for description in REARS)]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LGSoundbarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the speaker test when the soundbar offers it."""
    features = entry.data.get(CONF_FEATURES, {})
    if not features.get(FEATURE_SPEAKER_MUTE):
        async_remove_unoffered(hass, entry, Platform.BUTTON, ALL_KEYS)
        return
    levels = set(features.get(FEATURE_LEVELS, []))
    descriptions = [MAIN]
    if UtilityCommand.WOOFER_LEVEL in levels or features.get(FEATURE_WOOFER_STATE):
        descriptions.append(SUBWOOFER)
    if UtilityCommand.REAR_LEVEL in levels or features.get(FEATURE_REAR_STATE):
        descriptions.extend(REARS)
    offered = {description.key for description in descriptions}
    async_remove_unoffered(
        hass, entry, Platform.BUTTON, [key for key in ALL_KEYS if key not in offered]
    )
    test = SpeakerTest(hass, entry.runtime_data.client)
    entry.async_on_unload(entry.runtime_data.connection.register_callback(test.update))
    entry.async_on_unload(test.async_stop)
    async_add_entities(
        SpeakerTestButton(entry, description, test) for description in descriptions
    )


class SpeakerTest:
    """Plays one speaker at a time, as the LG app's sound check does.

    The others are muted for a few seconds, then all are unmuted. A new test
    replaces one that is running, so only one speaker is ever played alone.
    Speakers the soundbar reports muted outside a test (left by a test whose
    connection dropped) are unmuted.
    """

    def __init__(self, hass: HomeAssistant, client: LGSoundbar) -> None:
        """Initialise the test."""
        self._hass = hass
        self._client = client
        self._task: asyncio.Task[None] | None = None
        # Whether this connection has had its reported mute undone, so a
        # soundbar that ignores the unmute is not asked again and again.
        self._unmuted = False

    async def async_play(self, speaker: Speaker) -> None:
        """Mute every speaker but this one, and unmute them all shortly after."""
        self._cancel()
        # Started first, so the soundbar's echo of the mute counts as a test.
        self._task = self._hass.async_create_background_task(
            self._async_unmute_later(), "lg_soundbar_bluetooth speaker test"
        )
        try:
            await self._client.mute_speakers(EVERY_SPEAKER & ~speaker)
        except LGSoundbarError:
            self._cancel()
            raise

    async def _async_unmute_later(self) -> None:
        await asyncio.sleep(TEST_SECONDS)
        await self._async_unmute()

    async def _async_unmute(self) -> None:
        if not self._client.connected:
            return
        with contextlib.suppress(LGSoundbarError):
            await self._client.mute_speakers(Speaker(0))

    @callback
    def update(self) -> None:
        """Unmute speakers the soundbar reports muted outside a test."""
        if not self._client.connected:
            self._unmuted = False
        elif (
            not self._unmuted
            and self._client.state.muted_speakers
            and (self._task is None or self._task.done())
        ):
            self._unmuted = True
            self._task = self._hass.async_create_background_task(
                self._async_unmute(), "lg_soundbar_bluetooth speaker unmute"
            )

    @callback
    def _cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._task = None

    async def async_stop(self) -> None:
        """Unmute a test that is still running, before unloading."""
        running = self._task is not None and not self._task.done()
        self._cancel()
        if running or self._client.state.muted_speakers:
            await self._async_unmute()


class SpeakerTestButton(LGSoundbarEntity, ButtonEntity):
    """Plays only one speaker for a few seconds, with whatever is playing."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    entity_description: SpeakerTestDescription

    def __init__(
        self,
        entry: LGSoundbarConfigEntry,
        description: SpeakerTestDescription,
        test: SpeakerTest,
    ) -> None:
        """Initialise the button."""
        super().__init__(entry, description.key)
        self.entity_description = description
        self._test = test

    @override
    async def async_press(self) -> None:
        """Play only this speaker for a few seconds."""
        await self._command(self._test.async_play(self.entity_description.speaker))
