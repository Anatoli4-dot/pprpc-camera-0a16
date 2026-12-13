# Local 0A16 build uses a bundled aiopprpc with JPEG reassembly.
"""The PPRPC camera entity: MJPEG stream plus PTZ/reboot/talk services."""

from __future__ import annotations

from functools import cached_property

from . import _aiopprpc as aiopprpc
import voluptuous as vol
from homeassistant.components import camera as ha_camera
from aiohttp import web
from homeassistant.components.camera import (
    Camera,
    CameraEntityDescription,
    CameraEntityFeature,
)
from homeassistant.components.media_player import (
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    async_process_play_media_url,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import uuid

from .const import (
    ATTR_MEDIA,
    ATTR_PAN,
    ATTR_TILT,
    CONF_WEBRTC,
    DIR_DOWN,
    DIR_LEFT,
    DIR_RIGHT,
    DIR_UP,
    DOMAIN,
    LOGGER,
    SERVICE_PTZ,
    SERVICE_REBOOT,
    SERVICE_TALK,
)
from .device import PPRPCDevice
from .entity import PPRPCBaseEntity
from .webrtc import Peer

# Value produced by the `media` selector in the talk service.
MEDIA_SELECTOR_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_MEDIA_CONTENT_ID): cv.string,
        vol.Optional(ATTR_MEDIA_CONTENT_TYPE): cv.string,
    },
    extra=vol.ALLOW_EXTRA,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a PPRPC camera based on a config entry."""

    device: PPRPCDevice = hass.data[DOMAIN][config_entry.unique_id]

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_PTZ,
        {
            vol.Optional(ATTR_PAN): vol.In([DIR_LEFT, DIR_RIGHT]),
            vol.Optional(ATTR_TILT): vol.In([DIR_UP, DIR_DOWN]),
        },
        "async_perform_ptz",
    )
    platform.async_register_entity_service(
        SERVICE_REBOOT,
        None,
        "async_perform_reboot",
    )
    platform.async_register_entity_service(
        SERVICE_TALK,
        {vol.Required(ATTR_MEDIA): MEDIA_SELECTOR_SCHEMA},
        "async_perform_talk",
    )

    async_add_entities([PPRPCCamera(device)])


class PPRPCCamera(PPRPCBaseEntity, Camera):
    """An implementation of a PPRPC camera."""

    _attr_supported_features = CameraEntityFeature.ON_OFF
    description = CameraEntityDescription(key="camera", translation_key="camera")

    def __init__(self, device: PPRPCDevice) -> None:
        """Initialize a PPRPC camera."""
        PPRPCBaseEntity.__init__(self, device)
        Camera.__init__(self)

        self._attr_unique_id = f"{self.device.dev_id}_camera"
        self._peers: dict[str, Peer] = {}
        if device.config_entry.options.get(CONF_WEBRTC):
            self._attr_supported_features |= CameraEntityFeature.STREAM
            if hasattr(ha_camera, "CameraEntityCapabilities"):
                self._attr_camera_entity_capabilities = ha_camera.CameraEntityCapabilities(
                    two_way_audio=True
                )

    async def async_handle_async_webrtc_offer(self, offer_sdp, session_id, send_message):
        if not self.supported_features & CameraEntityFeature.STREAM:
            return await super().async_handle_async_webrtc_offer(offer_sdp, session_id, send_message)
        peer = Peer(self.device, lambda: self._peers.pop(session_id, None))
        self._peers[session_id] = peer
        await peer.answer(offer_sdp, send_message)

    async def async_on_webrtc_candidate(self, session_id, candidate):
        if peer := self._peers.get(session_id):
            await peer.candidate(candidate)

    @callback
    def close_webrtc_session(self, session_id):
        if peer := self._peers.get(session_id):
            peer.request_close()

    async def async_will_remove_from_hass(self):
        for peer in list(self._peers.values()):
            await peer.close()
        await super().async_will_remove_from_hass()

    async def async_added_to_hass(self) -> None:
        """Subscribe to availability (base) and streaming-state updates."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self.device.signal_streaming, self.async_write_ha_state
            )
        )

    @property
    def is_streaming(self) -> bool:
        """Return True only while video is actively being streamed."""
        dev = self.device.device
        return dev.is_connected and dev.is_video_requested

    async def async_turn_on(self) -> None:
        """Start streaming and keep the session open until turned off."""
        await self.device.video.set_hold(True)

    async def async_turn_off(self) -> None:
        """Release the explicit hold without disconnecting other viewers."""
        await self.device.video.set_hold(False)

    @cached_property
    def use_stream_for_stills(self) -> bool:
        """Whether to use stream to generate stills."""
        return False

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still image response from the camera."""
        try:
            async with self.device.video.view() as video:
                return await video.next_jpeg()
        except (TimeoutError, aiopprpc.PPRPCError) as err:
            LOGGER.warning("Camera snapshot failed: %r", err)
            return None

    async def handle_async_mjpeg_stream(
        self, request: web.Request
    ) -> web.StreamResponse:
        """Stream complete multipart JPEG parts until the viewer disconnects."""
        async with self.device.video.view() as video:
            boundary = "frame" + uuid.random_uuid_hex()
            response = web.StreamResponse(headers={
                "Content-Type": f"multipart/x-mixed-replace; boundary={boundary}",
                "Cache-Control": "no-store",
            })
            await response.prepare(request)
            try:
                while True:
                    jpeg = await video.next_jpeg()
                    header = (
                        f"--{boundary}\r\nContent-Type: image/jpeg\r\n"
                        f"Content-Length: {len(jpeg)}\r\n\r\n"
                    ).encode()
                    await response.write(header + jpeg + b"\r\n")
            except ConnectionError:
                pass
            except (TimeoutError, aiopprpc.PPRPCError) as err:
                LOGGER.warning("Camera stream interrupted: %r", err)
            return response

    async def async_perform_ptz(self, pan=None, tilt=None) -> None:
        """Perform a PTZ step on the camera.

        pan and tilt are independent axes; apply both when both are given.
        Each is a bounded step (PtzCtrl moves continuously until stopped, so
        the device helper issues move + wait + stop).
        """
        if pan:
            await self.device.async_ptz_step(pan.lower())
        if tilt:
            await self.device.async_ptz_step(tilt.lower())

    async def async_perform_reboot(self) -> None:
        """Reboot the camera."""
        # Go through the device helper so the session is (re)connected if it
        # was idle-closed.
        await self.device.async_reboot()

    async def async_perform_talk(self, media: dict) -> None:
        """Play a media/TTS source to the camera speaker (talk-back)."""
        from homeassistant.components import media_source

        media_id = media[ATTR_MEDIA_CONTENT_ID]
        if media_source.is_media_source_id(media_id):
            resolved = await media_source.async_resolve_media(
                self.hass, media_id, self.entity_id
            )
            media_id = resolved.url
        # media_source hands back a signed but *relative* URL
        # ("/media/local/x.mp3?authSig=..."); ffmpeg needs an absolute one.
        media_id = async_process_play_media_url(self.hass, media_id)
        try:
            await self.device.async_talk(media_id)
        except aiopprpc.PPRPCError as err:
            raise HomeAssistantError(f"Camera talk-back failed: {err}") from err
