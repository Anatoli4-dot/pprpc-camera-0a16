"""Optional loopback test with go2rtc, FFmpeg and an artificial moving scene."""

import asyncio
from contextlib import asynccontextmanager, suppress
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import socket
import unittest

from PIL import Image, ImageDraw
import yaml

from custom_components.pprpc_camera_0a16.rtsp import publish_forever
from custom_components.pprpc_camera_0a16.video import stamp_jpeg


class Tone:
    @asynccontextmanager
    async def listen(self):
        queue = asyncio.Queue(maxsize=4)
        async def feed():
            while True:
                await queue.put((b"\x00\x30" * 8 + b"\x00\xd0" * 8) * 50)
                await asyncio.sleep(0.1)
        task = asyncio.create_task(feed())
        try:
            yield queue
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class MovingScene:
    def __init__(self, aspect="auto"):
        self.aspect = aspect

    @asynccontextmanager
    async def view(self):
        yield self

    async def next_jpeg(self):
        await asyncio.sleep(0.1)
        image = Image.new("RGB", (640, 480), "#aabbcc")
        x = int(asyncio.get_running_loop().time() * 200) % 560
        ImageDraw.Draw(image).rectangle((x, 150, x + 80, 350), fill="navy")
        data = BytesIO()
        image.save(data, "JPEG")
        # Match the 0A16's native unitless JFIF density, 640:480.
        jpeg = bytearray(data.getvalue())
        jpeg[14:18] = bytes.fromhex("028001e0")
        return await asyncio.to_thread(
            stamp_jpeg, bytes(jpeg), "2026-12-13 12:34:56", self.aspect
        )


EXAMPLE = Path(__file__).parents[1] / "examples" / "frigate.yaml"


class FrigateConfigTest(unittest.TestCase):
    def test_incoming_stream_survives_frigate_source_filter(self):
        cfg = yaml.safe_load(EXAMPLE.read_text())
        # Frigate removes lists with no remaining sources before starting go2rtc.
        self.assertEqual(cfg["go2rtc"]["streams"]["pprpc_0a16"], "")
        stream = cfg["cameras"]["pprpc_0a16"]["ffmpeg"]["inputs"][0]["path"]
        self.assertEqual(stream, "rtsp://127.0.0.1:8554/pprpc_0a16")


@unittest.skipUnless(os.getenv("GO2RTC") and shutil.which("ffmpeg"), "set GO2RTC to a binary")
class RtspTest(unittest.IsolatedAsyncioTestCase):
    async def test_publish_and_resume(self):
        await self.check_stream(Tone(), 2, "auto", b"4/3")

    async def test_video_only(self):
        await self.check_stream(None, 1, "4:3", b"1/1")

    async def test_widescreen(self):
        await self.check_stream(None, 1, "16:9", b"4/3")

    async def check_stream(self, source, attempts, aspect, expected_sar):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            address = "127.0.0.1:%d" % s.getsockname()[1]
        cfg = yaml.safe_load(EXAMPLE.read_text())
        stream = cfg["cameras"]["pprpc_0a16"]["ffmpeg"]["inputs"][0]["path"]
        url = stream.replace("127.0.0.1:8554", address)
        config = json.dumps({
            "api": {"listen": ""}, "webrtc": {"listen": ""},
            "rtsp": {"listen": address}, "streams": cfg["go2rtc"]["streams"],
        })
        task = None
        try:
            for attempt in range(attempts):
                server = await asyncio.create_subprocess_exec(
                    os.environ["GO2RTC"], "-c", config,
                )
                try:
                    await asyncio.sleep(0.5)
                    self.assertIsNone(server.returncode)
                    if task is None:
                        task = asyncio.create_task(publish_forever(MovingScene(aspect), "ffmpeg", url, source))
                    await asyncio.sleep(4 if attempt else 1.5)
                    reader = await asyncio.create_subprocess_exec(
                        "ffmpeg", "-v", "error", "-rtsp_transport", "tcp",
                        "-c:v", "h264", "-c:a", "aac", "-i", url, "-map", "0:v", "-map", "0:a?", "-frames:v", "6", "-f", "framemd5", "-",
                        stdout=asyncio.subprocess.PIPE,
                    )
                    try:
                        data, _ = await asyncio.wait_for(reader.communicate(), 12)
                    finally:
                        if reader.returncode is None:
                            reader.kill()
                            await reader.wait()
                    self.assertEqual(reader.returncode, 0)
                    self.assertIn(b"#dimensions 0: 640x480", data)
                    self.assertIn(b"#sar 0: " + expected_sar, data)
                    hashes = [line.split(b",")[-1] for line in data.splitlines() if line.startswith(b"0,")]
                    self.assertEqual(b"#media_type 1: audio" in data, bool(source))
                    self.assertEqual(any(line.startswith(b"1,") for line in data.splitlines()), bool(source))
                    self.assertEqual(len(hashes), 6)
                    self.assertGreater(len(set(hashes)), 1)
                finally:
                    if server.returncode is None:
                        server.terminate()
                    await server.wait()
        finally:
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
