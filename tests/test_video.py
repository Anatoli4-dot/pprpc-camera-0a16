import asyncio
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image
import voluptuous as vol

from custom_components.pprpc_camera_0a16._aiopprpc import VideoFrame
from custom_components.pprpc_camera_0a16._aiopprpc.session import SharedFrameBuffer
from custom_components.pprpc_camera_0a16.camera import PPRPCCamera
from custom_components.pprpc_camera_0a16.const import CONF_TIMESTAMP
from custom_components.pprpc_camera_0a16.device import PPRPCDevice
from custom_components.pprpc_camera_0a16.rtsp import validate_rtsp_url
from custom_components.pprpc_camera_0a16.sensor import _measure_video
from custom_components.pprpc_camera_0a16.video import stamp_jpeg


class CameraStub:
    dev_id = "test"
    is_connected = True
    is_video_requested = False

    def __init__(self):
        self.frames = SharedFrameBuffer()
        self.commands = []
        self.close = AsyncMock()

    async def start_video(self):
        self.commands.append("play")
        await asyncio.sleep(0)
        self.is_video_requested = True

    async def stop_video(self):
        self.commands.append("stop")
        self.is_video_requested = False

    async def get_video_frame(self):
        return await self.frames.get()


class TestVideo(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hass = SimpleNamespace(data={}, async_add_executor_job=AsyncMock(side_effect=asyncio.to_thread))
        self.entry = SimpleNamespace(entry_id="entry", options={CONF_TIMESTAMP: False})
        self.cam = CameraStub()
        self.setup_camera()

    def setup_camera(self):
        self.device = PPRPCDevice(self.hass, self.entry)
        self.device.device = self.cam
        self.entity = PPRPCCamera(self.device)
        self.addAsyncCleanup(self.device.async_stop)

    async def test_snapshot_and_live_race(self):
        response = AsyncMock()
        response.write.side_effect = [None, ConnectionResetError()]
        with patch("custom_components.pprpc_camera_0a16.camera.web.StreamResponse", return_value=response) as factory:
            snapshot = asyncio.create_task(self.entity.async_camera_image())
            stream = asyncio.create_task(self.entity.handle_async_mjpeg_stream(None))
            async with asyncio.timeout(2):
                while not response.prepare.called:
                    await asyncio.sleep(0)
                await self.cam.frames.publish(VideoFrame(1, b"first"))
                self.assertEqual(await snapshot, b"first")
                self.assertEqual(self.cam.commands, ["play"])
                self.assertTrue(self.entity.is_streaming)
                await self.cam.frames.publish(VideoFrame(2, b"second"))
                await stream
        self.assertEqual(self.cam.commands, ["play", "stop"])
        self.assertEqual(self.device._connected_num, 0)
        boundary = factory.call_args.kwargs["headers"]["Content-Type"].split("boundary=")[1]
        for call, frame in zip(response.write.await_args_list, (b"first", b"second"), strict=True):
            self.assertTrue(call.args[0].startswith(f"--{boundary}\r\n".encode()))
            self.assertTrue(call.args[0].endswith(b"\r\n\r\n" + frame + b"\r\n"))

    async def test_manual_hold_does_not_stop_viewer(self):
        await asyncio.gather(self.entity.async_turn_on(), self.entity.async_turn_on())
        async with self.device.video.view():
            await self.entity.async_turn_off()
            await self.entity.async_turn_off()
            self.assertEqual(self.cam.commands, ["play"])
        self.assertEqual(self.cam.commands, ["play", "stop"])
        self.assertEqual(self.device._connected_num, 0)

    async def test_cancelled_viewer_and_failed_start_release_refs(self):
        self.cam.start_video = AsyncMock(side_effect=TimeoutError())
        with self.assertRaises(TimeoutError):
            await self.entity.async_turn_on()
        self.assertEqual(self.device._connected_num, 0)
        del self.cam.start_video
        task = asyncio.create_task(self.entity.async_camera_image())
        async with asyncio.timeout(2):
            while not self.cam.is_video_requested:
                await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.cam.commands, ["play", "stop"])
        self.assertEqual(self.device._connected_num, 0)

    async def test_overlay_rendered_once_per_frame(self):
        self.entry.options.clear()
        self.setup_camera()
        buf = BytesIO()
        Image.new("RGB", (640, 480), "black").save(buf, format="JPEG")
        frame = VideoFrame(1, buf.getvalue())
        self.cam.get_video_frame = AsyncMock(return_value=frame)
        first, second = await asyncio.gather(self.entity.async_camera_image(), self.entity.async_camera_image())
        self.hass.async_add_executor_job.assert_awaited_once()
        self.assertEqual(self.hass.async_add_executor_job.call_args.args[0], stamp_jpeg)
        self.assertEqual(first, second)
        with Image.open(BytesIO(first)) as decoded:
            self.assertEqual(decoded.size, (640, 480))
            self.assertGreater(decoded.crop((0, 0, 300, 40)).convert("L").getextrema()[1], 200)

    async def test_video_diagnostics(self):
        buf = BytesIO()
        Image.new("RGB", (640, 480)).save(buf, format="JPEG")
        self.cam.frames.latest_frame = VideoFrame(1, buf.getvalue())
        self.cam.properties = {}
        self.cam.is_video_requested = True
        self.cam.session = SimpleNamespace(video_frames=1, video_bytes=1000, frame_buffer=self.cam.frames)

        async def tick(_):
            if self.cam.session.video_frames == 1:
                self.cam.session.video_frames += 100
                self.cam.session.video_bytes += 1_500_000
            else:
                raise asyncio.CancelledError

        module = "custom_components.pprpc_camera_0a16.sensor"
        with (
            patch(module + ".asyncio", SimpleNamespace(sleep=tick)),
            patch(module + ".async_dispatcher_send"),
            patch(module + ".monotonic", side_effect=[1, 11]),
            self.assertRaises(asyncio.CancelledError),
        ):
            await _measure_video(self.device)
        self.assertEqual(self.cam.properties, {
            "resolution": "640×480", "video_fps": 10, "video_bitrate": 1200,
        })

    def test_destinations(self):
        self.assertEqual(validate_rtsp_url(" "), "")
        url = "rtsp://127.0.0.1:8554/door"
        self.assertEqual(validate_rtsp_url(url), url)
        for bad in ("https://host/path", "rtsp://host", "rtsp://host:123456/path", "rtsp:///camera"):
            with self.assertRaises(vol.Invalid):
                validate_rtsp_url(bad)
