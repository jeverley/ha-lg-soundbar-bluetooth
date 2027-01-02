"""Speaker test for LG Soundbars via Bluetooth.

Plays a sound from Home Assistant on one speaker at a time, over Bluetooth
audio, as the LG app's sound check does from a phone. Without the
Supervisor's audio service, plays only that speaker for a few seconds, with
whatever the soundbar is playing.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
import logging
from typing import override

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LGSoundbarConfigEntry
from .audio import AudioError, BluetoothAudio, async_audio_missing
from .connection import LGSoundbarConnection
from .const import (
    CONF_FEATURES,
    DOMAIN,
    FEATURE_LEVELS,
    FEATURE_REAR_STATE,
    FEATURE_SPEAKER_MUTE,
    FEATURE_WOOFER_STATE,
)
from .entity import LGSoundbarEntity, async_remove_unoffered
from .vendor.lg_soundbar_bluetooth import (
    Function,
    LGSoundbarError,
    SoundCheckItem,
    Speaker,
    UtilityCommand,
)

_LOGGER = logging.getLogger(__name__)

# A press must not wait for the one before it, which it interrupts.
PARALLEL_UPDATES = 0

EVERY_SPEAKER = (
    Speaker.MAIN | Speaker.SUBWOOFER | Speaker.REAR_LEFT | Speaker.REAR_RIGHT
)
# The sounds, as ffmpeg filters, as long as the LG app's. Silence follows:
# ffmpeg disconnects without waiting for what it has buffered to play, so the
# silence is what gets cut off.
# Low pink noise, as LG's app's sound check plays, and its low tone for a
# subwoofer. The levels suit the low volume of the sound check, and are loud at
# a higher one.
LOW_NOISE = (
    "anoisesrc=color=pink:amplitude=1:sample_rate=48000:duration=3.4"
    ",lowpass=f=200:poles=1,volume=-2.5dB,afade=t=in:d=1,apad=pad_dur=1"
)
LOW_TONE = (
    "sine=frequency=60:sample_rate=48000:duration=3.9,volume=17.9dB,apad=pad_dur=1"
)
# How long the soundbar stays on Bluetooth after a test, for testing another
# speaker, before it goes back to the input it was on.
FOLLOW_UP_SECONDS = 5.0
# How long one speaker plays alone without a sound of our own.
CURRENT_SOUND_SECONDS = 5.0
# How long the soundbar has to say what its sound check needs.
INFO_WAIT = 3.0
# How long it has to be ready for the sound, and how often it is asked, as in
# the LG app.
READY_WAIT = 5.0
READY_INTERVAL = 0.2
# How long an input has to report its volume after switching to it.
VOLUME_WAIT = 1.0
# Buttons of an earlier test build.
OBSOLETE_KEYS = ["test_tone", "test_tone_subwoofer"]


@dataclass(frozen=True, kw_only=True)
class SpeakerTestDescription(ButtonEntityDescription):
    """Describes a speaker test button."""

    speaker: Speaker
    sound: str = LOW_NOISE


MAIN = SpeakerTestDescription(
    key="test_main", translation_key="test_main", speaker=Speaker.MAIN
)
SUBWOOFER = SpeakerTestDescription(
    key="test_subwoofer",
    translation_key="test_subwoofer",
    speaker=Speaker.SUBWOOFER,
    sound=LOW_TONE,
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
    async_remove_unoffered(hass, entry, Platform.BUTTON, OBSOLETE_KEYS)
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
    test = SpeakerTest(hass, entry.runtime_data.connection)
    entry.async_on_unload(entry.runtime_data.connection.register_callback(test.update))
    entry.async_on_unload(test.async_stop)
    async_add_entities(
        SpeakerTestButton(entry, description, test) for description in descriptions
    )


@dataclass
class _Session:
    """Tests in a row, which share one audio connection."""

    # None without the audio service: what is playing is the sound.
    audio: BluetoothAudio | None
    # The volume and mute to put back.
    volume: int | None = None
    muted: bool = False
    # The volume the sound check needs, once the soundbar has said so.
    test_volume: int | None = None
    # Whether the sound check was started.
    started: bool = False
    # Whether the soundbar has reported everything the sound check needs.
    ready: bool = False
    # Whether the soundbar has reached Bluetooth since the session began.
    on_bluetooth: bool = False
    # Set when the soundbar leaves Bluetooth or the connection drops, or when
    # something else needs the soundbar.
    over: asyncio.Event = field(default_factory=asyncio.Event)


class SpeakerTest:
    """Plays a sound on one speaker at a time, as the LG app's sound check does.

    Starts the soundbar's sound check, which moves it to Bluetooth at a low
    volume, connects audio, mutes the other speakers, plays the sound and
    unmutes them. The soundbar then stays on Bluetooth for a few seconds, so
    another speaker can be tested at once, before audio is disconnected and
    the input and volume are put back. An input or volume chosen in the
    meantime is left alone. Speakers the soundbar reports muted outside a test
    (left by a test whose connection dropped) are unmuted.
    """

    def __init__(self, hass: HomeAssistant, connection: LGSoundbarConnection) -> None:
        """Initialise the test."""
        self._hass = hass
        self._connection = connection
        self._client = connection.client
        self._lock = asyncio.Lock()
        self._session: _Session | None = None
        # Set to have the latest press give way to a newer one.
        self._replaced = asyncio.Event()
        self._ending: asyncio.Task[None] | None = None
        self._unmuting: asyncio.Task[None] | None = None
        # Whether this connection has had its reported mute undone, so a
        # soundbar that ignores the unmute is not asked again and again.
        self._unmuted = False

    async def async_play(self, speaker: Speaker, sound: str) -> bool:
        """Play a sound on this speaker only, instead of one still playing.

        Returns False without the audio service: the speaker then plays what
        the soundbar is playing, and the others are unmuted shortly after.
        """
        self._replaced.set()
        self._replaced = replaced = asyncio.Event()
        async with self._lock:
            if replaced.is_set():
                return True
            self._cancel_ending()
            if self._session is not None and self._session.over.is_set():
                await self._async_end()
            finished = False
            try:
                session = self._session or await self._async_begin()
                if session.audio is None:
                    await self._client.mute_speakers(EVERY_SPEAKER & ~speaker)
                elif not replaced.is_set():
                    await self._async_play_on(
                        session, session.audio, speaker, sound, replaced
                    )
                finished = not session.over.is_set()
            finally:
                if finished:
                    self._ending = self._hass.async_create_background_task(
                        self._async_end_later(session),
                        "lg_soundbar_bluetooth speaker test end",
                    )
                else:
                    await self._async_end()
            return session.audio is not None

    async def _async_begin(self) -> _Session:
        """Have the soundbar ready to play, if this system can play to it."""
        if missing := await async_audio_missing(self._hass):
            _LOGGER.debug("No Bluetooth audio: %s", missing)
            audio = None
        else:
            audio = BluetoothAudio(self._hass, self._client.address)
        session = _Session(audio)
        self._session = session
        self._connection.borrow_input(self.async_stop)
        if audio is None:
            return session
        state = self._client.state
        if state.volume is None or state.muted is None:
            raise AudioError("The soundbar has not reported its volume")
        session.volume, session.muted = state.volume, state.muted
        needs = await self._async_ask_needs(session)
        session.test_volume = needs[SoundCheckItem.VOLUME]
        if not self._is_ready(needs):
            session.started = True
            await self._client.start_sound_check()
        await self._async_wait_ready(session, needs)
        await audio.open()
        await audio.find_output()
        # Again, in case connecting audio changed the volume.
        await self._async_wait_ready(session, needs)
        session.ready = True
        return session

    async def _async_ask_needs(self, session: _Session) -> dict[int, int]:
        """Return the input, volume and mute the sound check needs."""
        await self._client.ask_sound_check()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + INFO_WAIT
        while (needs := self._client.state.sound_check) is None:
            if session.over.is_set() or loop.time() > deadline:
                raise AudioError("The soundbar did not say what its sound check needs")
            await asyncio.sleep(0.05)
        _LOGGER.debug("The sound check needs %s", needs)
        if (
            needs.get(SoundCheckItem.INPUT) != Function.BLUETOOTH
            or SoundCheckItem.VOLUME not in needs
            or SoundCheckItem.MUTE not in needs
        ):
            raise AudioError(f"The sound check needs something unknown: {needs}")
        return needs

    def _is_ready(self, needs: dict[int, int]) -> bool:
        """Return whether the soundbar is as the sound check needs it."""
        state = self._client.state
        return (
            state.function == needs[SoundCheckItem.INPUT]
            and state.volume == needs[SoundCheckItem.VOLUME]
            and state.muted == bool(needs[SoundCheckItem.MUTE])
        )

    async def _async_wait_ready(self, session: _Session, needs: dict[int, int]) -> None:
        """Ask until the soundbar is ready; nothing plays before that."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + READY_WAIT
        while True:
            await self._client.ask_volume()
            await asyncio.sleep(READY_INTERVAL)
            session.on_bluetooth = session.on_bluetooth or self._on_bluetooth
            if session.over.is_set():
                raise AudioError("The soundbar was needed for something else")
            if self._is_ready(needs):
                return
            if loop.time() > deadline:
                state = self._client.state
                raise AudioError(
                    "The soundbar did not get ready for its sound check: "
                    f"volume {state.volume}, muted {state.muted}, "
                    f"{'' if self._on_bluetooth else 'not '}on Bluetooth"
                )

    async def _async_restore_volume(self, session: _Session) -> None:
        """Put the volume and mute back on the input now selected."""
        if session.volume is None or not session.started:
            return
        # The input may keep a volume of its own, which it then reports.
        await self._client.ask_volume()
        await asyncio.sleep(VOLUME_WAIT)
        volume = self._client.state.volume
        if volume == session.volume:
            _LOGGER.debug("The volume is back at %s by itself", volume)
        elif volume == session.test_volume or not session.ready:
            _LOGGER.debug(
                "Putting the volume back from %s to %s", volume, session.volume
            )
            await self._client.set_volume(session.volume)
        if session.muted and not self._client.state.muted:
            await self._client.set_mute(True)

    @property
    def _on_bluetooth(self) -> bool:
        return self._client.state.function == Function.BLUETOOTH

    async def _async_play_on(
        self,
        session: _Session,
        audio: BluetoothAudio,
        speaker: Speaker,
        sound: str,
        replaced: asyncio.Event,
    ) -> None:
        """Play the sound with the other speakers muted, until it is over."""
        try:
            await self._client.mute_speakers(EVERY_SPEAKER & ~speaker)
            playing = asyncio.create_task(audio.play(sound))
            stops = [
                asyncio.create_task(event.wait()) for event in (session.over, replaced)
            ]
            try:
                await asyncio.wait(
                    [playing, *stops], return_when=asyncio.FIRST_COMPLETED
                )
                if playing.done():
                    playing.result()
            finally:
                playing.cancel()
                for stop in stops:
                    stop.cancel()
                await asyncio.wait([playing, *stops])
        finally:
            await self._async_unmute()

    async def _async_end_later(self, session: _Session) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(
                CURRENT_SOUND_SECONDS if session.audio is None else FOLLOW_UP_SECONDS
            ):
                await session.over.wait()
        async with self._lock:
            self._ending = None
            await self._async_end()

    async def _async_end(self) -> None:
        """Put the volume and input back, or without audio unmute the speakers."""
        session, self._session = self._session, None
        if session is None:
            return
        # A volume chosen during the test is kept.
        chosen = session.ready and self._client.state.volume != session.test_volume
        on_bluetooth = self._on_bluetooth
        try:
            if session.audio is None:
                await self._async_unmute()
            else:
                await session.audio.close()
        finally:
            # An input chosen since is left alone.
            await self._connection.async_return_input(
                switch=session.audio is not None and on_bluetooth
            )
        if not self._client.connected:
            return
        try:
            if session.started and self._on_bluetooth:
                # The soundbar was on Bluetooth before. Selecting an input is
                # how the LG app ends the sound check; whether this does is
                # unconfirmed.
                _LOGGER.debug("Selecting Bluetooth again to end the sound check")
                await self._client.select_function(Function.BLUETOOTH)
            if chosen:
                _LOGGER.debug("Keeping volume %s", self._client.state.volume)
            else:
                await self._async_restore_volume(session)
        except LGSoundbarError as err:
            _LOGGER.debug("Could not put the soundbar back as it was: %s", err)

    async def _async_unmute(self) -> None:
        if not self._client.connected:
            return
        with contextlib.suppress(LGSoundbarError):
            await self._client.mute_speakers(Speaker(0))

    @callback
    def update(self) -> None:
        """Follow the soundbar: end a test it leaves, and undo a stray mute."""
        session = self._session
        if session is not None:
            if not self._client.connected or (
                session.on_bluetooth and not self._on_bluetooth
            ):
                session.over.set()
            return
        if not self._client.connected:
            self._unmuted = False
        elif (
            not self._unmuted
            and not self._lock.locked()
            and self._client.state.muted_speakers
        ):
            self._unmuted = True
            self._unmuting = self._hass.async_create_background_task(
                self._async_unmute(), "lg_soundbar_bluetooth speaker unmute"
            )

    @callback
    def _cancel_ending(self) -> None:
        if self._ending is not None:
            self._ending.cancel()
            self._ending = None

    async def async_stop(self) -> None:
        """End a test now, and put the input back."""
        self._replaced.set()
        if self._session is not None:
            self._session.over.set()
        async with self._lock:
            self._cancel_ending()
            await self._async_end()


class SpeakerTestButton(LGSoundbarEntity, ButtonEntity):
    """Plays a sound on one speaker."""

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
        """Play the sound on this speaker only."""
        try:
            played = await self._async_play()
        except AudioError as err:
            _LOGGER.debug("Speaker test failed: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="speaker_test_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not played:
            # Shown while the speaker plays alone.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="no_bluetooth_audio"
            )

    async def _async_play(self) -> bool:
        description = self.entity_description
        try:
            return await self._test.async_play(description.speaker, description.sound)
        except LGSoundbarError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
