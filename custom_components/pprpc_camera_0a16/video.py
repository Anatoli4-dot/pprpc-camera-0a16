"""Share the camera's single live view across snapshots, MJPEG and RTSP."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util
from PIL import Image, ImageDraw, ImageFont

from ._aiopprpc import PPRPCError
from .const import CONF_TIMESTAMP, LOGGER

if TYPE_CHECKING:
    from .device import PPRPCDevice


def stamp_jpeg(data: bytes, label: str) -> bytes:
    """Render HA local time off the event loop."""
    with Image.open(BytesIO(data), formats=["JPEG"]) as image:
        font = ImageFont.load_default(size=max(14, image.width // 36))
        draw = ImageDraw.Draw(image)
        draw.text((8, 6), label, font=font, fill="white", stroke_width=2, stroke_fill="black")
        output = BytesIO()
        image.save(output, "JPEG", quality=95)
        return output.getvalue()


class VideoSource:
    """Serialize start/stop only. All viewers can wait for a frame concurrently."""

    def __init__(self, owner: PPRPCDevice) -> None:
        self.owner = owner
        self._lock = asyncio.Lock()
        self._viewers = 0
        self._hold = False
        self._timestamp = owner.config_entry.options.get(CONF_TIMESTAMP, True)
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
        if not self._timestamp:
            return frame.data

        # The frame buffer broadcasts the same object to every waiting viewer.
        async with self._render_lock:
            if frame is not self._frame:
                label = dt_util.now().strftime("%Y-%m-%d %H:%M:%S")
                try:
                    self._jpeg = await self.owner.hass.async_add_executor_job(
                        stamp_jpeg, frame.data, label
                    )
                except (OSError, ValueError) as err:
                    LOGGER.debug("Cannot timestamp JPEG: %s", err)
                    self._jpeg = frame.data
                self._frame = frame
            return self._jpeg
