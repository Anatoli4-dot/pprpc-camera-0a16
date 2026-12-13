"""Share the camera's single live view across snapshots, MJPEG and RTSP."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from fractions import Fraction
from io import BytesIO
from struct import pack
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util
from PIL import Image, ImageDraw, ImageFont

from ._aiopprpc import PPRPCError
from .const import ASPECT_RATIOS, CONF_ASPECT_RATIO, CONF_TIMESTAMP, DEFAULT_ASPECT_RATIO, LOGGER

if TYPE_CHECKING:
    from .device import PPRPCDevice


def _with_density(data: bytes, unit: int, x: int, y: int) -> bytes:
    """Replace JFIF density, preserving the compressed scan and other markers."""
    if not (0 < x <= 65535 and 0 < y <= 65535):
        raise ValueError("Invalid JFIF density")
    density = pack(">BHH", unit, x, y)
    offset = 2  # skip SOI
    while offset + 4 <= len(data) and data[offset] == 0xFF:
        marker = data[offset + 1]
        if marker in (0xDA, 0xD9):  # start of scan or end of image
            break
        size = int.from_bytes(data[offset + 2:offset + 4], "big")
        if size < 2 or offset + 2 + size > len(data):
            raise ValueError("Invalid JPEG segment")
        if marker == 0xE0 and size >= 16 and data.startswith(b"JFIF\x00", offset + 4):
            pos = offset + 11
            return data[:pos] + density + data[pos + 5:]
        offset += size + 2
    # Some cameras emit JPEG without an APP0/JFIF segment.
    jfif = b"\xff\xe0\x00\x10JFIF\x00\x01\x01" + density + b"\x00\x00"
    return data[:2] + jfif + data[2:]


def stamp_jpeg(data: bytes, label: str | None, aspect: str = DEFAULT_ASPECT_RATIO) -> bytes:
    """Optionally stamp and set display metadata. Never resize the image."""
    if not label and aspect == DEFAULT_ASPECT_RATIO:
        return data
    with Image.open(BytesIO(data), formats=["JPEG"]) as image:
        if aspect in ASPECT_RATIOS:
            # Pixel aspect = target display aspect / coded frame aspect.
            w, h = map(int, aspect.split(":"))
            ratio = Fraction(w * image.height, h * image.width)
            unit, x, y = 0, ratio.numerator, ratio.denominator
        else:
            unit = image.info.get("jfif_unit", 0)
            x, y = image.info.get("jfif_density", (1, 1))
        if not label:
            return _with_density(data, unit, x, y)

        font = ImageFont.load_default(size=max(14, image.width // 36))
        draw = ImageDraw.Draw(image)
        draw.text((8, 6), label, font=font, fill="white", stroke_width=2, stroke_fill="black")
        output = BytesIO()
        image.save(output, "JPEG", quality=95)
        # Pillow resets JFIF density to 1:1 when saving without explicit DPI.
        if not x or not y:
            return output.getvalue()
        return _with_density(output.getvalue(), unit, x, y)


class VideoSource:
    """Serialize start/stop only. All viewers can wait for a frame concurrently."""

    def __init__(self, owner: PPRPCDevice) -> None:
        self.owner = owner
        self._lock = asyncio.Lock()
        self._viewers = 0
        self._hold = False
        self._timestamp = owner.config_entry.options.get(CONF_TIMESTAMP, True)
        self._aspect = owner.config_entry.options.get(CONF_ASPECT_RATIO, DEFAULT_ASPECT_RATIO)
        self._render_lock = asyncio.Lock()
        self._frame = None
        self._jpeg = None

    async def _acquire(self) -> None:
        await self.owner.connect()
        try:
            if not self.owner.device.is_video_requested:
                await self.owner.device.start_video()
        except (Exception, asyncio.CancelledError):
            await self.owner.close()
            raise
        self._viewers += 1

    async def _release(self) -> None:
        self._viewers -= 1
        try:
            if not self._viewers and self.owner.device.is_connected:
                await self.owner.device.stop_video()
        except (PPRPCError, OSError) as err:
            LOGGER.debug("Could not stop video: %s", err)
        finally:
            await self.owner.close()

    async def set_hold(self, enabled: bool) -> None:
        """camera.turn_on owns one reference independent of HTTP clients."""
        async with self._lock:
            if self._hold:
                if enabled and self.owner.device.is_connected:
                    if not self.owner.device.is_video_requested:
                        await self.owner.device.start_video()
                    return
                self._hold = False
                await self._release()
            if enabled:
                await self._acquire()
                self._hold = True

    @asynccontextmanager
    async def view(self):
        async with self._lock:
            await self._acquire()
        try:
            yield self
        finally:
            async with self._lock:
                await self._release()

    async def next_jpeg(self) -> bytes:
        """Allow the session watchdog to complete its two recovery attempts."""
        async with asyncio.timeout(15):
            frame = await self.owner.device.get_video_frame()
        if not self._timestamp and self._aspect == DEFAULT_ASPECT_RATIO:
            return frame.data

        # The frame buffer broadcasts the same object to every waiting viewer.
        async with self._render_lock:
            if frame is not self._frame:
                label = dt_util.now().strftime("%Y-%m-%d %H:%M:%S") if self._timestamp else None
                try:
                    self._jpeg = await self.owner.hass.async_add_executor_job(
                        stamp_jpeg, frame.data, label, self._aspect
                    )
                except (OSError, ValueError) as err:
                    LOGGER.debug("Cannot process JPEG: %s", err)
                    self._jpeg = frame.data
                self._frame = frame
            return self._jpeg
