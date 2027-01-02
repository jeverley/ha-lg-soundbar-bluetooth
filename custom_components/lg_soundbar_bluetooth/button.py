"""Test build only: play test tones to the soundbar over Bluetooth audio.

Finds out whether Home Assistant can play to the soundbar at all. Each step
is logged with how long it took, so a failure points to one cause.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import logging
import os
import re
import time
from typing import Any, override

from bluetooth_classic import BluetoothClassic, BluetoothClassicError
from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

from homeassistant.components.button import ButtonEntity
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from lg_soundbar_bluetooth import current_function_name

from . import LGSoundbarConfigEntry
from .const import DOMAIN
from .entity import LGSoundbarEntity

_LOGGER = logging.getLogger(__name__)

# One tone at a time: a second press waits for the first to finish.
PARALLEL_UPDATES = 1

# The service a soundbar plays Bluetooth audio (A2DP) with.
AUDIO_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
# The Supervisor's audio service, as Home Assistant's container sees it.
PULSE_SERVER = "unix:/run/audio/pulse.sock"

# Each button's sound: pink noise, and the low tone LG's app tests a
# subwoofer with. Silence follows: ffmpeg disconnects without waiting for what
# it has buffered to play, so the silence is what gets cut off.
TONES = {
    "test_tone": (
        "anoisesrc=color=pink:amplitude=0.25:sample_rate=48000:duration=3"
        ",apad=pad_dur=1"
    ),
    "test_tone_subwoofer": (
        "sine=frequency=60:sample_rate=48000:duration=3.9,apad=pad_dur=1"
    ),
}
# In milliseconds. Without a short buffer, ffmpeg hands the whole tone over
# at once and disconnects before any of it plays.
BUFFER = "200"

CONNECT_TIMEOUT = 20.0
# PulseAudio can wait 3 seconds for a device's other profiles.
OUTPUT_TIMEOUT = 10.0
OUTPUT_INTERVAL = 0.5
# A tone and its silence take up to 5 seconds.
PLAY_TIMEOUT = 12.0
# When to look at the audio stream while the tone plays.
LOOK_AFTER = 1.5


class TestToneError(Exception):
    """A step of the test failed."""


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LGSoundbarConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the test tone buttons."""
    async_add_entities(TestToneButton(entry, key) for key in TONES)


class TestToneButton(LGSoundbarEntity, ButtonEntity):
    """Plays a tone to the whole soundbar over Bluetooth audio."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: LGSoundbarConfigEntry, key: str) -> None:
        """Initialise the button."""
        super().__init__(entry, key)
        self._attr_translation_key = key
        self._tone = TONES[key]
        self._started = 0.0
        self._last_seen = ""

    def _log(self, message: str, *args: object) -> None:
        """Log a step with the time since the press."""
        _LOGGER.debug(
            "Test tone +%.2f s: " + message, time.monotonic() - self._started, *args
        )

    def _seen(self) -> str:
        state = self.client.state
        return (
            f"input {current_function_name(state.function, state.selectable_functions)}"
            f", volume {state.volume}, control connection "
            f"{'open' if self.client.connected else 'closed'}"
        )

    @callback
    def _log_change(self) -> None:
        """Log the soundbar's input, volume or connection changing."""
        if (seen := self._seen()) != self._last_seen:
            self._last_seen = seen
            self._log("soundbar now: %s", seen)

    @override
    async def async_press(self) -> None:
        """Connect audio, play the tone and disconnect audio."""
        self._started = time.monotonic()
        self._last_seen = self._seen()
        self._log("pressed for %s; soundbar: %s", self._tone, self._last_seen)
        stop_watching = self.connection.register_callback(self._log_change)
        try:
            await self._async_play()
        except (BluetoothClassicError, TestToneError) as err:
            self._log("failed: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="test_tone_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            self._log("finished; soundbar: %s", self._seen())
            stop_watching()

    async def _async_play(self) -> None:
        # Test build only: connecting a profile belongs in bluetooth-classic.
        # It has no call for it yet, so its D-Bus connection is shared here.
        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as err:
            raise TestToneError(f"Could not connect to the system bus: {err}") from err
        try:
            async with BluetoothClassic(bus=bus) as bluetooth:
                device = await bluetooth.device(self.client.address)
            if device is None:
                raise TestToneError("BlueZ does not know the soundbar")
            async with self._audio(bus, device.path):
                output = await self._async_find_output()
                await self._async_play_to(output, bus, device.path)
        finally:
            bus.disconnect()

    @contextlib.asynccontextmanager
    async def _audio(self, bus: MessageBus, path: str) -> AsyncIterator[None]:
        """Have the soundbar's audio connected, and leave it as it was found."""
        streams = await _audio_streams(bus, path)
        self._log("audio streams before connecting: %s", streams or "none")
        if streams:
            self._log("audio is already connected, so it is left connected")
            yield
            return
        try:
            await _call(bus, path, "org.bluez.Device1", "ConnectProfile", AUDIO_SINK)
            self._log("audio profile connected")
            self._log("audio streams: %s", await _audio_streams(bus, path) or "none")
            yield
        finally:
            # Also after a failed or cancelled connect, which BlueZ may still
            # complete.
            try:
                await _call(
                    bus, path, "org.bluez.Device1", "DisconnectProfile", AUDIO_SINK
                )
                self._log("audio profile disconnected")
            except TestToneError as err:
                self._log("could not disconnect the audio profile: %s", err)

    async def _async_find_output(self) -> str:
        """Return the soundbar's output device on the audio server."""
        address = self.client.address.replace(":", "_").lower()
        usual = f"bluez_sink.{address.upper()}.a2dp_sink"
        deadline = time.monotonic() + OUTPUT_TIMEOUT
        while True:
            process = await self._async_ffmpeg("-sinks", "pulse")
            listing = await _async_output(process, OUTPUT_TIMEOUT)
            # Lines such as "* name [description] (none)".
            names: list[str] = re.findall(r"^[* ] (\S+) \[", listing, re.M)
            found = [name for name in names if address in name.lower()]
            if found or time.monotonic() > deadline:
                break
            await asyncio.sleep(OUTPUT_INTERVAL)
        self._log("ffmpeg's list of outputs: %s", listing)
        if not found:
            self._log("the soundbar is not listed; trying the usual name %s", usual)
            return usual
        self._log(
            "the soundbar's output is %s (%s the usual name)",
            found[0],
            "matches" if found[0] == usual else "not",
        )
        return found[0]

    async def _async_play_to(self, output: str, bus: MessageBus, path: str) -> None:
        self._log("starting ffmpeg to play to %s", output)
        started = time.monotonic()
        process = await self._async_ffmpeg(
            *("-nostdin", "-nostats", "-loglevel", "verbose"),
            *("-f", "lavfi", "-i", self._tone, "-ac", "2"),
            *("-f", "pulse", "-buffer_duration", BUFFER, "-device", output),
            "Home Assistant test tone",
        )
        playing = asyncio.create_task(_async_output(process, PLAY_TIMEOUT))
        try:
            await asyncio.wait([playing], timeout=LOOK_AFTER)
            if not playing.done():
                self._log(
                    "audio streams while playing: %s",
                    await _audio_streams(bus, path) or "none",
                )
            printed = await playing
        finally:
            playing.cancel()
            await asyncio.wait([playing])
        self._log(
            "ffmpeg ended with code %s after %.2f s: %s",
            process.returncode,
            time.monotonic() - started,
            printed,
        )
        if process.returncode != 0:
            raise TestToneError(f"ffmpeg could not play to {output}")

    async def _async_ffmpeg(self, *args: str) -> asyncio.subprocess.Process:
        try:
            return await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self.hass).binary,
                "-hide_banner",
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "PULSE_SERVER": PULSE_SERVER},
            )
        except OSError as err:
            raise TestToneError(f"Could not start ffmpeg: {err}") from err


async def _async_output(process: asyncio.subprocess.Process, timeout: float) -> str:
    """Wait for a process to end and return what it printed."""
    printed = bytearray()

    async def read() -> None:
        assert process.stdout
        while chunk := await process.stdout.read(4096):
            printed.extend(chunk)
        await process.wait()

    try:
        async with asyncio.timeout(timeout):
            await read()
    except TimeoutError as err:
        raise TestToneError(
            f"ffmpeg did not finish in {timeout:.0f} s; it printed: "
            f"{printed.decode(errors='replace')}"
        ) from err
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    return printed.decode(errors="replace").strip()


async def _audio_streams(bus: MessageBus, path: str) -> list[dict[str, Any]]:
    """Return BlueZ's audio streams with a device.

    A stream's state is "active" only while audio is being sent.
    """
    (objects,) = await _call(
        bus, "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"
    )
    return [
        {
            key: value.value
            for key, value in interfaces["org.bluez.MediaTransport1"].items()
            if key in ("UUID", "State", "Codec", "Volume")
        }
        for object_path, interfaces in objects.items()
        if object_path.startswith(f"{path}/")
        and "org.bluez.MediaTransport1" in interfaces
    ]


async def _call(
    bus: MessageBus, path: str, interface: str, member: str, *args: str
) -> list[Any]:
    """Call BlueZ and return the reply."""
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reply = await bus.call(
                Message(
                    destination="org.bluez",
                    path=path,
                    interface=interface,
                    member=member,
                    signature="s" * len(args),
                    body=list(args),
                )
            )
    except TimeoutError as err:
        raise TestToneError(
            f"{member} had no answer in {CONNECT_TIMEOUT:.0f} s"
        ) from err
    except Exception as err:
        raise TestToneError(f"{member} failed: {err}") from err
    if reply is None or reply.message_type == MessageType.ERROR:
        why = f"{reply.error_name} {reply.body}" if reply else "no reply"
        raise TestToneError(f"{member} failed: {why}")
    return list(reply.body)
