"""Tests for the speaker test buttons, with BlueZ and ffmpeg faked."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from dbus_fast import Message, MessageType, Variant
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lg_soundbar_bluetooth.const import (
    CONF_FEATURES,
    CONF_LAST_INPUT,
)
from custom_components.lg_soundbar_bluetooth.vendor.lg_soundbar_bluetooth.testing import (
    ADDRESS,
    FakeSoundbar,
    Frame,
)
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.components.media_player import (
    ATTR_INPUT_SOURCE,
    DOMAIN as MP_DOMAIN,
    SERVICE_SELECT_SOURCE,
)
from homeassistant.const import ATTR_ENTITY_ID, SERVICE_TURN_OFF
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .conftest import FEATURES
from .test_init import MEDIA_PLAYER, setup, wait_for

MAIN = "button.lg_g1_xx_test_main_speaker"
SUBWOOFER = "button.lg_g1_xx_test_subwoofer"
REAR_LEFT = "button.lg_g1_xx_test_rear_left_speaker"
REAR_RIGHT = "button.lg_g1_xx_test_rear_right_speaker"
REARS = "button.lg_g1_xx_test_rear_speakers"
MUTE = (0x0D, 0x44)
BLUETOOTH = 0x07
EARC = 0xC4
USB = 0x40
CONNECTION = "custom_components.lg_soundbar_bluetooth.connection"
BUTTONS = "custom_components.lg_soundbar_bluetooth.button"
AUDIO = "custom_components.lg_soundbar_bluetooth.audio"
NAME = ADDRESS.upper().replace(":", "_")
DEVICE = f"/org/bluez/hci0/dev_{NAME}"
SOURCE = "0000110a-0000-1000-8000-00805f9b34fb"
OUTPUT = f"bluez_sink.{NAME}.a2dp_sink"


class FakeBlueZ:
    """A system bus with BlueZ on it, which knows the soundbar."""

    def __init__(self) -> None:
        # Whether an audio service can play to Bluetooth.
        self.source = True
        self.audio = False
        self.refuse: str | None = None
        self.calls: list[str] = []
        # Whether connecting audio never gets an answer.
        self.hangs = False
        self.open = False
        # Called when audio connects.
        self.connected: Callable[[], None] = lambda: None

    async def connect(self) -> FakeBlueZ:
        self.open = True
        return self

    def disconnect(self) -> None:
        self.open = False

    async def call(self, message: Message) -> SimpleNamespace:
        if message.member == "GetManagedObjects":
            return self._reply(self._objects())
        assert message.path == DEVICE
        assert message.body == ["0000110b-0000-1000-8000-00805f9b34fb"]
        self.calls.append(message.member)
        if message.member == "ConnectProfile" and self.hangs:
            await asyncio.Event().wait()
        if message.member == "ConnectProfile" and self.refuse:
            return SimpleNamespace(
                message_type=MessageType.ERROR, error_name=self.refuse, body=["no"]
            )
        self.audio = message.member == "ConnectProfile"
        if self.audio:
            self.connected()
        return self._reply()

    def _reply(self, *body: Any) -> SimpleNamespace:
        return SimpleNamespace(
            message_type=MessageType.METHOD_RETURN, error_name=None, body=list(body)
        )

    def _objects(self) -> dict[str, Any]:
        objects: dict[str, Any] = {
            "/org/bluez/hci0": {
                "org.bluez.Adapter1": {
                    "UUIDs": Variant("as", [SOURCE] if self.source else [])
                }
            },
            DEVICE: {"org.bluez.Device1": {"Address": Variant("s", ADDRESS)}},
        }
        if self.audio:
            objects[f"{DEVICE}/fd0"] = {"org.bluez.MediaTransport1": {}}
        return objects


class FakeFfmpeg:
    """A program in ffmpeg's place, which notes what it was asked to play."""

    def __init__(self, path: Path) -> None:
        self.binary = str(path / "ffmpeg")
        self._played = path / "played"
        self.behave()

    def behave(self, *, lists: str = OUTPUT, play: str = "exit 0") -> None:
        program = Path(self.binary)
        program.write_text(
            "#!/bin/sh\n"
            'if [ "$2" = "-sinks" ]; then\n'
            "  echo 'Auto-detected sinks for pulse:'\n"
            "  echo '* other [Null Output] (none)'\n"
            f"  echo '  {lists} [LG G1] (none)'\n"
            "  exit 0\n"
            "fi\n"
            f"printf '%s\\n' \"$PULSE_SERVER\" \"$@\" > '{self._played}'\n"
            f"{play}\n"
        )
        program.chmod(0o755)

    @property
    def played(self) -> list[str]:
        return self._played.read_text().splitlines() if self._played.exists() else []


def move(soundbar: FakeSoundbar, function: int) -> None:
    """Move the soundbar to another input, which it reports."""
    soundbar.function = function
    if soundbar.link is not None:
        soundbar.link.deliver(Frame(0x00, 0x0B, bytes([function])).encode())


def turn_up(soundbar: FakeSoundbar, volume: int) -> None:
    """Change the volume on the soundbar, which it reports."""
    soundbar.volume = volume
    if soundbar.link is not None:
        soundbar.link.deliver(
            Frame(soundbar.function, 0x02, bytes([40, volume])).encode()
        )


@pytest.fixture(autouse=True)
def bluez() -> Generator[FakeBlueZ]:
    fake = FakeBlueZ()
    with patch(f"{AUDIO}.MessageBus", return_value=fake):
        yield fake


@pytest.fixture(autouse=True)
def ffmpeg(tmp_path: Path) -> Generator[FakeFfmpeg]:
    fake = FakeFfmpeg(tmp_path)
    (tmp_path / "pulse.sock").touch()
    with (
        patch(f"{AUDIO}.get_ffmpeg_manager", return_value=fake),
        patch(f"{AUDIO}.OUTPUT_TIMEOUT", 0.5),
        patch(f"{AUDIO}.PULSE_SOCKET", str(tmp_path / "pulse.sock")),
        patch(f"{AUDIO}.OUTPUT_INTERVAL", 0.01),
        patch(f"{AUDIO}.PLAY_TIMEOUT", 1.0),
        patch(f"{BUTTONS}.INFO_WAIT", 0.3),
        patch(f"{BUTTONS}.READY_WAIT", 0.3),
        patch(f"{BUTTONS}.READY_INTERVAL", 0.02),
        patch(f"{BUTTONS}.VOLUME_WAIT", 0.05),
        patch(f"{BUTTONS}.FOLLOW_UP_SECONDS", 0.3),
    ):
        yield fake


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


@pytest.fixture
async def ready(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    s65tr: FakeSoundbar,
    offered: MockConfigEntry,
) -> MockConfigEntry:
    """Set up, connected and on eARC."""
    await setup(hass, offered)
    await wait_for(lambda: s65tr.function == EARC)
    await hass.async_block_till_done()
    s65tr.sent.clear()
    return offered


def last_input(entry: MockConfigEntry) -> str:
    return entry.data[CONF_LAST_INPUT]["input"]


def slow_follow_up() -> Any:
    """Keep the soundbar on Bluetooth until something ends the test."""
    return patch(f"{BUTTONS}.FOLLOW_UP_SECONDS", 60)


@pytest.mark.parametrize(
    ("entity_id", "mask", "sound"),
    [
        (MAIN, 0x1A, "anoisesrc=color=pink"),
        (SUBWOOFER, 0x19, "sine=frequency=60"),
        (REAR_LEFT, 0x13, "anoisesrc=color=pink"),
        (REAR_RIGHT, 0x0B, "anoisesrc=color=pink"),
        (REARS, 0x03, "anoisesrc=color=pink"),
    ],
)
async def test_a_button_plays_its_sound_on_its_speaker(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
    entity_id: str,
    mask: int,
    sound: str,
) -> None:
    await press(hass, entity_id)
    assert mutes(s65tr) == [bytes([mask]), b"\x00"]
    played = ffmpeg.played
    assert played[0].endswith("/pulse.sock")
    assert played[played.index("-i") + 1].startswith(sound)
    # The output goes in -device; ffmpeg takes the last argument as a name.
    assert played[played.index("-device") + 1] == OUTPUT
    # Still on Bluetooth, for a follow-up; then back where it was.
    assert s65tr.function == BLUETOOTH
    assert bluez.calls == ["ConnectProfile"]
    await wait_for(lambda: s65tr.function == EARC)
    assert bluez.calls == ["ConnectProfile", "DisconnectProfile"]
    await wait_for(lambda: not bluez.open)
    # The test's Bluetooth is not remembered as the soundbar's input.
    assert last_input(ready) == "Optical/HDMI ARC"


def volumes(soundbar: FakeSoundbar) -> list[int]:
    return [f.payload[1] for f in soundbar.sent if f.minor == 0x02 and f.payload]


async def test_sounds_play_at_the_test_volume(
    hass: HomeAssistant, s65tr: FakeSoundbar, ready: MockConfigEntry
) -> None:
    s65tr.sent.clear()
    await press(hass, MAIN)
    assert s65tr.volume == 10
    # Started before the mute that precedes the sound.
    kinds = [(f.major, f.minor) for f in s65tr.sent if f.payload]
    assert kinds.index((0x0D, 0x24)) < kinds.index(MUTE)
    await press(hass, SUBWOOFER)
    await wait_for(lambda: s65tr.function == EARC)
    await wait_for(lambda: s65tr.volume == 15)
    assert volumes(s65tr) == [15]
    # Once for the two tests.
    assert s65tr.sent.count(Frame(0x0D, 0x24, b"\x00\x00")) == 1


START = Frame(0x0D, 0x24, b"\x00\x00")


async def test_a_volume_changed_between_tests_is_undone(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    ffmpeg: FakeFfmpeg,
) -> None:
    with slow_follow_up():
        await press(hass, MAIN)
        turn_up(s65tr, 30)
        s65tr.sent.clear()
        await press(hass, SUBWOOFER)
    # The sound check is started again before the sound, for its volume.
    assert s65tr.sent.index(START) < s65tr.sent.index(Frame(*MUTE, b"\x19"))
    assert s65tr.volume == 10
    # And a change after the last test is undone as well.
    turn_up(s65tr, 12)
    await hass.config_entries.async_unload(ready.entry_id)
    assert s65tr.function == EARC
    assert s65tr.volume == 15


async def test_connecting_audio_may_change_the_volume(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.connected = lambda: turn_up(s65tr, 30)
    await press(hass, MAIN)
    assert ffmpeg.played
    assert s65tr.sent.count(START) == 2
    assert s65tr.volume == 10
    await wait_for(lambda: s65tr.volume == 15)


async def test_a_loud_soundbar_plays_nothing_and_is_turned_back_down(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    def connected() -> None:
        s65tr.sound_check = False
        turn_up(s65tr, 30)

    bluez.connected = connected
    with pytest.raises(HomeAssistantError, match="did not get ready.*volume 30"):
        await press(hass, MAIN)
    assert ffmpeg.played == []
    # Started again once, not over and over.
    assert s65tr.sent.count(START) == 2
    assert s65tr.function == EARC
    assert s65tr.volume == 15


async def test_a_follow_up_uses_the_same_audio_connection(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
) -> None:
    await press(hass, MAIN)
    await press(hass, SUBWOOFER)
    assert s65tr.function == BLUETOOTH
    assert bluez.calls == ["ConnectProfile"]
    assert mutes(s65tr) == [b"\x1a", b"\x00", b"\x19", b"\x00"]
    # Back to the input before the first test, not the Bluetooth between.
    await wait_for(lambda: s65tr.function == EARC)
    assert bluez.calls == ["ConnectProfile", "DisconnectProfile"]
    # And a later test starts afresh.
    await wait_for(lambda: not bluez.open)
    await press(hass, MAIN)
    assert bluez.calls.count("ConnectProfile") == 2
    await wait_for(lambda: s65tr.function == EARC)


async def test_a_press_during_a_sound_plays_instead_of_it(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    ffmpeg.behave(play="exec sleep 60")
    with patch(f"{AUDIO}.PLAY_TIMEOUT", 30):
        first = hass.async_create_task(press(hass, MAIN))
        await wait_for(lambda: bool(ffmpeg.played))
        ffmpeg.behave()
        # Pressed together, only the last of these plays.
        skipped = hass.async_create_task(press(hass, REAR_LEFT))
        last = hass.async_create_task(press(hass, SUBWOOFER))
        for pressing in (first, skipped, last):
            await pressing
    assert mutes(s65tr) == [b"\x1a", b"\x00", b"\x19", b"\x00"]
    assert any("sine=frequency=60" in arg for arg in ffmpeg.played)
    # On Bluetooth throughout, then back.
    assert bluez.calls == ["ConnectProfile"]
    await wait_for(lambda: s65tr.function == EARC)
    await wait_for(lambda: s65tr.volume == 15)


async def test_nothing_plays_unless_the_soundbar_gets_ready(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    s65tr.sound_check = False
    with pytest.raises(HomeAssistantError, match="did not get ready.*volume 15"):
        await press(hass, MAIN)
    assert ffmpeg.played == []
    assert bluez.calls == []
    assert s65tr.function == EARC
    assert s65tr.volume == 15


@pytest.mark.parametrize(
    ("info", "error"),
    [
        (None, "did not say what its sound check needs"),
        ("0007", "needs something unknown"),
        ("00c4010a0200", "needs something unknown"),
    ],
)
async def test_the_soundbar_is_left_alone_if_its_needs_are_not_known(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    ffmpeg: FakeFfmpeg,
    info: str | None,
    error: str,
) -> None:
    s65tr.sound_check_info = None if info is None else bytes.fromhex(info)
    with pytest.raises(HomeAssistantError, match=error):
        await press(hass, MAIN)
    assert ffmpeg.played == []
    assert s65tr.function == EARC
    assert volumes(s65tr) == []


async def test_a_muted_soundbar_is_muted_again_afterwards(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    ffmpeg: FakeFfmpeg,
) -> None:
    client = ready.runtime_data.client
    await client.set_mute(True)
    await wait_for(lambda: client.state.muted)
    await press(hass, MAIN)
    assert ffmpeg.played
    assert not s65tr.muted
    await wait_for(lambda: s65tr.muted)
    assert s65tr.function == EARC
    assert s65tr.volume == 15


async def test_a_soundbar_that_is_ready_is_not_started(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    move(s65tr, BLUETOOTH)
    client = ready.runtime_data.client
    await wait_for(lambda: client.state.function == BLUETOOTH)
    await client.set_volume(10)
    await wait_for(lambda: client.state.volume == 10)
    s65tr.sent.clear()
    await press(hass, MAIN)
    await wait_for(lambda: not bluez.open)
    await hass.async_block_till_done()
    assert ffmpeg.played
    assert Frame(0x0D, 0x24, b"\x00\x00") not in s65tr.sent
    assert s65tr.function == BLUETOOTH
    assert volumes(s65tr) == []


async def test_a_soundbar_already_playing_bluetooth_is_left_on_it(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.audio = True
    move(s65tr, BLUETOOTH)
    await wait_for(lambda: last_input(ready) == "Bluetooth")
    await press(hass, MAIN)
    assert ffmpeg.played
    await wait_for(lambda: not bluez.open)
    assert bluez.calls == []
    assert s65tr.function == BLUETOOTH
    # Selected again, to end the sound check.
    await wait_for(lambda: Frame(0x00, 0x01, b"\x07") in s65tr.sent)
    await wait_for(lambda: s65tr.volume == 15)


async def test_an_input_chosen_after_a_test_is_kept(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
) -> None:
    with slow_follow_up():
        await press(hass, MAIN)
        move(s65tr, USB)
        await wait_for(lambda: not bluez.open)
    await hass.async_block_till_done()
    assert s65tr.function == USB
    assert last_input(ready) == "USB"


async def test_choosing_an_input_stops_the_sound(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    ffmpeg.behave(play="exec sleep 60")
    with patch(f"{AUDIO}.PLAY_TIMEOUT", 30):
        pressing = hass.async_create_task(press(hass, MAIN))
        await wait_for(lambda: bool(ffmpeg.played))
        move(s65tr, USB)
        await pressing
    assert s65tr.muted_speakers == 0
    assert not bluez.open
    assert s65tr.function == USB


async def test_turning_off_puts_the_input_back_first(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
) -> None:
    with slow_follow_up():
        await press(hass, MAIN)
        await hass.services.async_call(
            MP_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: MEDIA_PLAYER}, blocking=True
        )
    assert not bluez.open
    assert s65tr.switched_off_on == EARC
    assert s65tr.volume == 15


async def turn_off(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        MP_DOMAIN, SERVICE_TURN_OFF, {ATTR_ENTITY_ID: MEDIA_PLAYER}, blocking=True
    )


async def test_stopping_waits_for_a_move_under_way(
    hass: HomeAssistant, s65tr: FakeSoundbar, ready: MockConfigEntry
) -> None:
    # It moves only after the test was stopped.
    s65tr.sound_check = False
    with patch(f"{BUTTONS}.READY_WAIT", 5):
        pressing = hass.async_create_task(press(hass, MAIN))
        await wait_for(lambda: START in s65tr.sent)
        turning_off = hass.async_create_task(turn_off(hass))
        await asyncio.sleep(0.2)
        assert s65tr.switched_off_on is None
        move(s65tr, BLUETOOTH)
        turn_up(s65tr, 10)
        with pytest.raises(HomeAssistantError, match="needed for something else"):
            await pressing
        await turning_off
    assert s65tr.switched_off_on == EARC
    assert s65tr.volume == 15
    assert last_input(ready) == "Optical/HDMI ARC"


async def test_turning_off_does_not_wait_for_audio_to_connect(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.hangs = True
    pressing = hass.async_create_task(press(hass, MAIN))
    await wait_for(lambda: bluez.calls == ["ConnectProfile"])
    async with asyncio.timeout(5):
        await turn_off(hass)
    with pytest.raises(HomeAssistantError, match="needed for something else"):
        await pressing
    # BlueZ may connect it after all.
    assert bluez.calls == ["ConnectProfile", "DisconnectProfile"]
    assert not bluez.open
    assert ffmpeg.played == []
    assert s65tr.switched_off_on == EARC


async def test_a_test_can_be_stopped_while_checking_for_audio(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    ffmpeg: FakeFfmpeg,
) -> None:
    checking = asyncio.Event()

    async def check(hass: HomeAssistant) -> None:
        checking.set()
        await asyncio.Event().wait()

    with patch(f"{BUTTONS}.async_audio_missing", check):
        pressing = hass.async_create_task(press(hass, MAIN))
        await checking.wait()
        async with asyncio.timeout(5):
            await turn_off(hass)
        with pytest.raises(HomeAssistantError, match="needed for something else"):
            await pressing
    assert START not in s65tr.sent
    assert s65tr.muted_speakers == 0
    assert s65tr.switched_off_on == EARC


async def test_bluetooth_is_not_remembered_if_the_input_does_not_go_back(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
) -> None:
    s65tr.ignored_modes = set(range(256))
    with patch(f"{CONNECTION}.SWITCH_WAIT", 0.1):
        await press(hass, MAIN)
        await wait_for(lambda: s65tr.volume == 15)
    turn_up(s65tr, 16)
    await hass.async_block_till_done()
    assert s65tr.function == BLUETOOTH
    assert last_input(ready) == "Optical/HDMI ARC"


@pytest.mark.parametrize(
    ("source", "function"), [("Bluetooth", BLUETOOTH), ("USB", USB)]
)
async def test_an_input_chosen_in_home_assistant_is_kept(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    source: str,
    function: int,
) -> None:
    with slow_follow_up():
        await press(hass, MAIN)
        await hass.services.async_call(
            MP_DOMAIN,
            SERVICE_SELECT_SOURCE,
            {ATTR_ENTITY_ID: MEDIA_PLAYER, ATTR_INPUT_SOURCE: source},
            blocking=True,
        )
    assert not bluez.open
    await wait_for(lambda: last_input(ready) == source)
    assert s65tr.function == function
    assert s65tr.volume == 15


async def test_nothing_plays_on_an_old_volume_report(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    def connected() -> None:
        # Louder, without saying so.
        s65tr.volume = 30
        s65tr.answers_volume = False

    bluez.connected = connected
    with pytest.raises(HomeAssistantError, match="volume not reported"):
        await press(hass, MAIN)
    assert ffmpeg.played == []
    assert s65tr.function == EARC


async def test_unloading_ends_a_test(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    ffmpeg.behave(play="exec sleep 60")
    with patch(f"{AUDIO}.PLAY_TIMEOUT", 30):
        pressing = hass.async_create_task(press(hass, REAR_LEFT))
        await wait_for(lambda: s65tr.muted_speakers == 0x13)
        await hass.config_entries.async_unload(ready.entry_id)
        await pressing
    assert s65tr.muted_speakers == 0
    assert s65tr.function == EARC
    assert s65tr.volume == 15
    assert not bluez.open


async def test_a_dropped_connection_ends_a_test(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
) -> None:
    with slow_follow_up():
        await press(hass, MAIN)
        assert s65tr.link is not None
        s65tr.link.drop()
        await wait_for(lambda: not bluez.open)
    assert bluez.calls == ["ConnectProfile", "DisconnectProfile"]
    assert last_input(ready) == "Optical/HDMI ARC"


async def test_without_the_audio_service_what_is_playing_is_the_sound(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    with (
        patch(f"{BUTTONS}.async_audio_missing", return_value="no audio"),
        patch(f"{BUTTONS}.CURRENT_SOUND_SECONDS", 0.3),
    ):
        for button, mask in ((MAIN, 0x1A), (SUBWOOFER, 0x19)):
            with pytest.raises(
                ServiceValidationError, match="Bluetooth audio unavailable"
            ):
                await press(hass, button)
            await wait_for(lambda m=mask: s65tr.muted_speakers == m)
        await wait_for(lambda: s65tr.muted_speakers == 0)
    # The second test took over from the first, with no unmute between.
    assert mutes(s65tr) == [b"\x1a", b"\x19", b"\x00"]
    assert s65tr.function == EARC
    assert bluez.calls == []
    assert ffmpeg.played == []


async def test_unloading_unmutes_without_the_audio_service(
    hass: HomeAssistant, s65tr: FakeSoundbar, ready: MockConfigEntry
) -> None:
    with (
        patch(f"{BUTTONS}.async_audio_missing", return_value="no audio"),
        patch(f"{BUTTONS}.CURRENT_SOUND_SECONDS", 60),
    ):
        with pytest.raises(ServiceValidationError):
            await press(hass, REAR_LEFT)
        await hass.config_entries.async_unload(ready.entry_id)
    assert s65tr.muted_speakers == 0


@pytest.mark.parametrize("missing", ["service", "source", "ffmpeg", "server", "pulse"])
async def test_a_system_without_bluetooth_audio_leaves_the_input_and_volume(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    caplog.set_level("DEBUG", logger=BUTTONS)
    if missing == "service":
        (tmp_path / "pulse.sock").unlink()
    elif missing == "source":
        bluez.source = False
    elif missing == "ffmpeg":
        Path(ffmpeg.binary).unlink()
    else:
        # As ffmpeg says it, ending without an error.
        said = (
            "Auto-detected sinks for pulse:\nCannot list sinks: Generic error"
            if missing == "server"
            else ""
        )
        Path(ffmpeg.binary).write_text(f"#!/bin/sh\necho '{said}'\n")
    with (
        patch(f"{BUTTONS}.CURRENT_SOUND_SECONDS", 0.2),
        pytest.raises(ServiceValidationError, match="testing with current audio"),
    ):
        await press(hass, MAIN)
    await wait_for(lambda: mutes(s65tr) == [b"\x1a", b"\x00"])
    reason = {
        "service": "there is no audio service",
        "source": "does not list this system as an audio source",
    }.get(missing, "ffmpeg")
    assert any(
        record.levelname == "DEBUG"
        and "No Bluetooth audio" in record.getMessage()
        and reason in record.getMessage()
        for record in caplog.records
    )
    # Nothing but the mute and unmute.
    assert all((f.major, f.minor) == MUTE for f in s65tr.sent)
    assert s65tr.function == EARC
    assert s65tr.volume == 15
    assert bluez.calls == []
    assert not bluez.open


async def test_bluez_refusing_audio_plays_nothing(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.refuse = "org.bluez.Error.NotAvailable"
    with pytest.raises(HomeAssistantError, match="NotAvailable"):
        await press(hass, MAIN)
    assert ffmpeg.played == []
    assert mutes(s65tr) == []
    assert not bluez.open
    assert s65tr.function == EARC
    assert s65tr.volume == 15


@pytest.mark.parametrize(
    ("behaviour", "error"),
    [
        ({"lists": "alsa_output.hdmi"}, "does not list the soundbar"),
        ({"play": "echo broken; exit 1"}, "broken"),
        ({"play": "exec sleep 60"}, "did not finish"),
    ],
)
async def test_a_failed_test_puts_everything_back_at_once(
    hass: HomeAssistant,
    s65tr: FakeSoundbar,
    ready: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
    behaviour: dict[str, str],
    error: str,
) -> None:
    ffmpeg.behave(**behaviour)
    with slow_follow_up(), pytest.raises(HomeAssistantError, match=error):
        await press(hass, MAIN)
    assert s65tr.muted_speakers == 0
    assert s65tr.function == EARC
    assert s65tr.volume == 15
    assert not bluez.open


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
    # A button of an earlier test build, which a G1 no longer gets.
    config_entry.add_to_hass(hass)
    old = entity_registry.async_get_or_create(
        BUTTON_DOMAIN,
        config_entry.domain,
        f"{ADDRESS}_test_tone",
        config_entry=config_entry,
    )
    await setup(hass, config_entry)
    await hass.async_block_till_done()
    assert entity_registry.async_get(old.entity_id) is None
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
