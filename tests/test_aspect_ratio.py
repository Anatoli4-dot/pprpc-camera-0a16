"""Display proportions must not change the dimensions of a camera frame."""

from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, PropertyMock, patch

from PIL import Image
import voluptuous as vol

from custom_components.pprpc_camera_0a16.config_flow import PPRPCCameraOptionsFlowHandler
from custom_components.pprpc_camera_0a16.const import CONF_ASPECT_RATIO, CONF_TIMESTAMP
from custom_components.pprpc_camera_0a16.video import VideoSource, stamp_jpeg


def jpeg(size=(640, 480)):
    buf = BytesIO()
    Image.new("RGB", size, "navy").save(buf, "JPEG")
    return buf.getvalue()


class AspectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        data = bytearray(jpeg())
        # Native 0A16 APP0 is unitless, with Xdensity=640, Ydensity=480.
        data[13:18] = bytes.fromhex("00 0280 01e0")
        self.original = bytes(data)

    def test_timestamp_preserves_auto_and_sets_explicit_ratios(self):
        for mode, density in (("auto", (640, 480)), ("4:3", (1, 1)), ("16:9", (4, 3))):
            with self.subTest(mode=mode):
                result = stamp_jpeg(self.original, "2026-12-13 16:00:00", mode)
                with Image.open(BytesIO(result)) as image:
                    self.assertEqual(image.size, (640, 480))
                    self.assertEqual(image.info["jfif_unit"], 0)
                    self.assertEqual(image.info["jfif_density"], density)
                    image.verify()

    def test_auto_without_timestamp_is_byte_identical(self):
        self.assertIs(stamp_jpeg(self.original, None), self.original)

    def test_density_uses_actual_frame_dimensions(self):
        raw = jpeg((1280, 720))
        result = stamp_jpeg(raw, None, "4:3")
        with Image.open(BytesIO(result)) as image:
            self.assertEqual(image.size, (1280, 720))
            self.assertEqual(image.info["jfif_density"], (3, 4))
        self.assertEqual(result[18:], raw[18:])

    def test_missing_jfif_keeps_scan_intact(self):
        bare = self.original[:2] + self.original[20:]
        result = stamp_jpeg(bare, None, "16:9")
        self.assertEqual(result[20:], bare[2:])
        with Image.open(BytesIO(result)) as image:
            self.assertEqual(image.info["jfif_density"], (4, 3))
            image.load()

    async def test_explicit_mode_without_overlay_is_metadata_only(self):
        owner = SimpleNamespace(
            config_entry=SimpleNamespace(options={CONF_ASPECT_RATIO: "4:3", CONF_TIMESTAMP: False}),
            device=SimpleNamespace(get_video_frame=AsyncMock(return_value=SimpleNamespace(data=self.original))),
            hass=SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args))),
        )
        video = VideoSource(owner)
        result = await video.next_jpeg()
        self.assertEqual(result[13:18], bytes.fromhex("00 0001 0001"))
        self.assertEqual(result[:13] + result[18:], self.original[:13] + self.original[18:])
        self.assertIs(await video.next_jpeg(), result)
        owner.hass.async_add_executor_job.assert_awaited_once()

    async def test_options_default_and_validation(self):
        entry = SimpleNamespace(options={"host": "camera.test"})
        with patch.object(PPRPCCameraOptionsFlowHandler, "config_entry", new_callable=PropertyMock,
                          return_value=entry):
            flow = PPRPCCameraOptionsFlowHandler()
            flow.hass = SimpleNamespace(data={})
            schema = (await flow.async_step_init())["data_schema"]
            self.assertEqual(schema({})[CONF_ASPECT_RATIO], "auto")
            with self.assertRaises(vol.Invalid):
                schema({CONF_ASPECT_RATIO: "3:2"})
            for mode in ("auto", "4:3", "16:9"):
                result = await flow.async_step_init(schema({CONF_ASPECT_RATIO: mode}))
                self.assertEqual(result["data"][CONF_ASPECT_RATIO], mode)
                self.assertEqual(result["data"]["host"], "camera.test")
