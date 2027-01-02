"""Tests for the test tone button, with BlueZ and ffmpeg faked."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from dbus_fast import Message, MessageType, Variant
from lg_soundbar_bluetooth.testing import ADDRESS, FakeSoundbar
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN, SERVICE_PRESS
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .test_init import setup

BUTTON = "button.lg_g1_xx_play_test_tone"
SUBWOOFER = "button.lg_g1_xx_play_subwoofer_test_tone"
MODULE = "custom_components.lg_soundbar_bluetooth.button"
DEVICE = f"/org/bluez/hci0/dev_{ADDRESS.upper().replace(':', '_')}"
OUTPUT = f"bluez_sink.{ADDRESS.upper().replace(':', '_')}.a2dp_sink"


class FakeBlueZ:
    """A system bus with BlueZ on it, which knows the soundbar."""

    def __init__(self) -> None:
        self.audio = False
        self.refuse: str | None = None
        self.calls: list[tuple[str, list[Any]]] = []
        self.open = False

    async def connect(self) -> FakeBlueZ:
        self.open = True
        return self

    def disconnect(self) -> None:
        self.open = False

    async def call(self, message: Message) -> SimpleNamespace:
        if message.member == "GetManagedObjects":
            return self._reply(self._objects())
        assert message.path == DEVICE
        self.calls.append((message.member, message.body))
        if message.member == "ConnectProfile":
            if self.refuse:
                return SimpleNamespace(
                    message_type=MessageType.ERROR, error_name=self.refuse, body=["no"]
                )
            self.audio = True
        else:
            self.audio = False
        return self._reply()

    def _reply(self, *body: Any) -> SimpleNamespace:
        return SimpleNamespace(
            message_type=MessageType.METHOD_RETURN, error_name=None, body=list(body)
        )

    def _objects(self) -> dict[str, Any]:
        objects: dict[str, Any] = {
            "/org/bluez/hci0": {"org.bluez.Adapter1": {}},
            DEVICE: {"org.bluez.Device1": {"Address": Variant("s", ADDRESS)}},
        }
        if self.audio:
            objects[f"{DEVICE}/fd0"] = {
                "org.bluez.MediaTransport1": {"State": Variant("s", "active")}
            }
        return objects

    @property
    def members(self) -> list[str]:
        return [member for member, _ in self.calls]


@pytest.fixture
def bluez() -> Generator[FakeBlueZ]:
    fake = FakeBlueZ()
    with patch(f"{MODULE}.MessageBus", return_value=fake):
        yield fake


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


@pytest.fixture
def ffmpeg(tmp_path: Path) -> Generator[FakeFfmpeg]:
    fake = FakeFfmpeg(tmp_path)
    with (
        patch(f"{MODULE}.get_ffmpeg_manager", return_value=fake),
        patch(f"{MODULE}.OUTPUT_TIMEOUT", 0.5),
        patch(f"{MODULE}.OUTPUT_INTERVAL", 0.01),
        patch(f"{MODULE}.LOOK_AFTER", 0.2),
        patch(f"{MODULE}.PLAY_TIMEOUT", 1.0),
    ):
        yield fake


async def press(hass: HomeAssistant, button: str = BUTTON) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {ATTR_ENTITY_ID: button}, blocking=True
    )


async def test_plays_to_the_soundbar_and_disconnects(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger=MODULE)
    ffmpeg.behave(play="sleep 0.5")
    await setup(hass, config_entry)
    await press(hass)
    assert bluez.calls == [
        ("ConnectProfile", ["0000110b-0000-1000-8000-00805f9b34fb"]),
        ("DisconnectProfile", ["0000110b-0000-1000-8000-00805f9b34fb"]),
    ]
    played = ffmpeg.played
    assert played[0] == "unix:/run/audio/pulse.sock"
    # The output goes in -device; ffmpeg takes the last argument as a name.
    assert played[played.index("-device") + 1] == OUTPUT
    assert played[-1] == "Home Assistant test tone"
    assert "audio streams while playing: [{'State': 'active'}]" in caplog.text
    assert "matches the usual name" in caplog.text
    assert not bluez.open


async def test_each_button_plays_its_own_tone(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    await setup(hass, config_entry)
    await press(hass)
    assert any("anoisesrc=color=pink" in arg for arg in ffmpeg.played)
    await press(hass, SUBWOOFER)
    assert any("sine=frequency=60" in arg for arg in ffmpeg.played)


async def test_audio_already_connected_is_left_connected(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.audio = True
    await setup(hass, config_entry)
    await press(hass)
    assert ffmpeg.played
    assert bluez.calls == []


async def test_bluez_refusing_audio_plays_nothing(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    bluez.refuse = "org.bluez.Error.NotAvailable"
    await setup(hass, config_entry)
    with pytest.raises(HomeAssistantError, match="NotAvailable"):
        await press(hass)
    assert ffmpeg.played == []
    assert bluez.members == ["ConnectProfile", "DisconnectProfile"]
    assert not bluez.open


async def test_an_output_not_listed_is_tried_by_its_usual_name(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    ffmpeg.behave(lists="alsa_output.hdmi", play="exit 1")
    await setup(hass, config_entry)
    with pytest.raises(HomeAssistantError, match=f"could not play to {OUTPUT}"):
        await press(hass)
    assert OUTPUT in ffmpeg.played
    assert bluez.members == ["ConnectProfile", "DisconnectProfile"]


async def test_ffmpeg_that_hangs_is_stopped(
    hass: HomeAssistant,
    mock_client: FakeSoundbar,
    config_entry: MockConfigEntry,
    bluez: FakeBlueZ,
    ffmpeg: FakeFfmpeg,
) -> None:
    ffmpeg.behave(play="echo stuck; exec sleep 60")
    await setup(hass, config_entry)
    with pytest.raises(HomeAssistantError, match="(?s)did not finish.*stuck"):
        await press(hass)
    assert bluez.members == ["ConnectProfile", "DisconnectProfile"]
