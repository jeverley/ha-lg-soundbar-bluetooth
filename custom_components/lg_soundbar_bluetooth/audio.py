"""Plays sounds to the soundbar over Bluetooth audio.

For the speaker test. Test build: connecting a profile belongs in
bluetooth-classic, which has no call for it yet, so its D-Bus connection is
shared here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from typing import Any

from bluetooth_classic import BluetoothClassic, BluetoothClassicError
from dbus_fast import BusType, Message, MessageType
from dbus_fast.aio import MessageBus

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The service a soundbar plays Bluetooth audio (A2DP) with.
AUDIO_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
# The Supervisor's audio service, as Home Assistant's container sees it.
PULSE_SOCKET = "/run/audio/pulse.sock"
# In milliseconds. Without a short buffer, ffmpeg hands the whole sound over
# at once and disconnects before any of it plays.
BUFFER = "200"

CALL_TIMEOUT = 20.0
# PulseAudio can wait 3 seconds for a device's other profiles.
OUTPUT_TIMEOUT = 10.0
OUTPUT_INTERVAL = 0.5
# The longest sound and its silence take about 5 seconds.
PLAY_TIMEOUT = 12.0


class AudioError(Exception):
    """Sound could not be played to the soundbar."""


async def async_audio_available(hass: HomeAssistant) -> bool:
    """Return whether this installation has the Supervisor's audio service."""
    return await hass.async_add_executor_job(os.path.exists, PULSE_SOCKET)


class BluetoothAudio:
    """The soundbar's Bluetooth audio, connected from open to close."""

    def __init__(self, hass: HomeAssistant, address: str) -> None:
        """Initialise the audio, not connected yet."""
        self._hass = hass
        self._address = address
        self._bus: MessageBus | None = None
        self._path = ""
        # Whether audio was connected here, rather than found connected.
        self._connected_here = False
        self._output = ""

    async def open(self) -> None:
        """Connect audio, unless it is connected already."""
        try:
            self._bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        except Exception as err:
            raise AudioError(f"Could not connect to the system bus: {err}") from err
        try:
            async with BluetoothClassic(bus=self._bus) as bluetooth:
                device = await bluetooth.device(self._address)
        except BluetoothClassicError as err:
            raise AudioError(str(err)) from err
        if device is None:
            raise AudioError("BlueZ does not know the soundbar")
        self._path = device.path
        if await self._has_stream():
            _LOGGER.debug("Audio of %s is already connected", self._address)
            return
        # Before the call: BlueZ may still complete one that failed here.
        self._connected_here = True
        started = time.monotonic()
        await self._call(self._path, "org.bluez.Device1", "ConnectProfile", AUDIO_SINK)
        _LOGGER.debug(
            "Connected audio of %s in %.2f s",
            self._address,
            time.monotonic() - started,
        )

    async def close(self) -> None:
        """Disconnect audio if it was connected here."""
        if self._bus is None:
            return
        try:
            if self._connected_here:
                await self._call(
                    self._path, "org.bluez.Device1", "DisconnectProfile", AUDIO_SINK
                )
                _LOGGER.debug("Disconnected audio of %s", self._address)
        except AudioError as err:
            # Also when the soundbar disconnected it, as by leaving Bluetooth.
            _LOGGER.debug("Could not disconnect audio of %s: %s", self._address, err)
        finally:
            self._bus.disconnect()
            self._bus = None

    async def find_output(self) -> None:
        """Find the soundbar's output device on the audio server."""
        address = self._address.replace(":", "_").lower()
        deadline = time.monotonic() + OUTPUT_TIMEOUT
        while True:
            listing = await self._ffmpeg(OUTPUT_TIMEOUT, "-sinks", "pulse")
            # Lines such as "* name [description] (none)".
            names: list[str] = re.findall(r"^[* ] (\S+) \[", listing, re.M)
            found = [name for name in names if address in name.lower()]
            if found:
                self._output = found[0]
                _LOGGER.debug("Audio output of %s: %s", self._address, self._output)
                return
            if time.monotonic() > deadline:
                raise AudioError(
                    f"The audio service does not list the soundbar: {listing}"
                )
            await asyncio.sleep(OUTPUT_INTERVAL)

    async def play(self, sound: str) -> None:
        """Play a sound, given as an ffmpeg filter, to its end."""
        started = time.monotonic()
        printed = await self._ffmpeg(
            PLAY_TIMEOUT,
            *("-nostdin", "-nostats", "-f", "lavfi", "-i", sound, "-ac", "2"),
            *("-f", "pulse", "-buffer_duration", BUFFER, "-device", self._output),
            # ffmpeg takes this last argument as the stream's name.
            "Home Assistant speaker test",
        )
        _LOGGER.debug(
            "Played %s to %s in %.2f s: %s",
            sound,
            self._output,
            time.monotonic() - started,
            printed,
        )

    async def _ffmpeg(self, timeout: float, *args: str) -> str:
        """Run ffmpeg to its end and return what it printed."""
        try:
            process = await asyncio.create_subprocess_exec(
                get_ffmpeg_manager(self._hass).binary,
                "-hide_banner",
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "PULSE_SERVER": f"unix:{PULSE_SOCKET}"},
            )
        except OSError as err:
            raise AudioError(f"Could not start ffmpeg: {err}") from err
        try:
            async with asyncio.timeout(timeout):
                output, _ = await process.communicate()
        except TimeoutError as err:
            raise AudioError(f"ffmpeg did not finish in {timeout:.0f} s") from err
        finally:
            # Also when cancelled, so the sound stops.
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        printed = output.decode(errors="replace").strip()
        if process.returncode != 0:
            raise AudioError(f"ffmpeg failed: {printed}")
        return printed

    async def _has_stream(self) -> bool:
        """Return whether BlueZ has an audio stream with the soundbar."""
        (objects,) = await self._call(
            "/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"
        )
        return any(
            path.startswith(f"{self._path}/")
            and "org.bluez.MediaTransport1" in interfaces
            for path, interfaces in objects.items()
        )

    async def _call(
        self, path: str, interface: str, member: str, *args: str
    ) -> list[Any]:
        """Call BlueZ and return the reply."""
        assert self._bus is not None
        try:
            async with asyncio.timeout(CALL_TIMEOUT):
                reply = await self._bus.call(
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
            raise AudioError(f"{member} had no answer in {CALL_TIMEOUT:.0f} s") from err
        except Exception as err:
            raise AudioError(f"{member} failed: {err}") from err
        if reply is None or reply.message_type == MessageType.ERROR:
            why = f"{reply.error_name} {reply.body}" if reply else "no reply"
            raise AudioError(f"{member} failed: {why}")
        return list(reply.body)
