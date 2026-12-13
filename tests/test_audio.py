import asyncio
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import av
from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription

from custom_components.pprpc_camera_0a16._aiopprpc import DeviceDescriptor, Session, PPRPCError
from custom_components.pprpc_camera_0a16._aiopprpc.session import _ALAW
from custom_components.pprpc_camera_0a16.audio import CameraAudio
from custom_components.pprpc_camera_0a16.webrtc import Peer, SoundTrack


class AudioTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session(DeviceDescriptor("test", "127.0.0.1"))
        self.session.send_command = AsyncMock(return_value={5: 21})
        self.owner = SimpleNamespace(device=SimpleNamespace(session=self.session))
        self.owner.audio = CameraAudio(self.owner)

    def test_g711_all_codes_match_ffmpeg(self):
        decoder = av.CodecContext.create("pcm_alaw", "r")
        decoder.sample_rate = 8000
        decoder.layout = "mono"
        frame = decoder.decode(av.Packet(bytes(range(256))))[0]
        self.assertEqual(b"".join(_ALAW), bytes(frame.planes[0])[:512])

    async def test_shared_audio_and_exclusive_speaker(self):
        audio = self.owner.audio
        async with audio.listen() as q1, audio.listen() as q2:
            async with audio.talk():
                with self.assertRaises(PPRPCError):
                    async with audio.talk():
                        self.fail("accepted concurrent speakers")
                self.session._decode_av = lambda packet: bytes([0xd5, 0x55]) * 400
                packet = SimpleNamespace(media_format=21, sequence=3)
                await self.session.handle_incoming_media_packet(packet)
                self.assertEqual(q1.get_nowait(), b"\x08\x00\xf8\xff" * 400)
                self.assertEqual(q2.qsize(), 1)
            self.assertTrue(self.session.is_audio_requested)
        self.assertFalse(self.session.is_audio_requested)
        self.assertFalse(self.session.audio_listeners)
        self.assertEqual([c.args[0] for c in self.session.send_command.await_args_list],
                         [2614, 2616, 2617, 2615])

    @unittest.skipUnless(os.getenv("WEBRTC_TEST"), "set WEBRTC_TEST for loopback")
    async def test_webrtc_duplex(self):
        from tests.test_rtsp import MovingScene
        scene = MovingScene()
        self.owner.video = scene
        self.owner.hass = SimpleNamespace(
            async_add_executor_job=asyncio.to_thread, async_create_task=asyncio.create_task,
            async_create_background_task=lambda coro, name: asyncio.create_task(coro, name=name))
        self.session.send_audio = AsyncMock()
        peer = Peer(self.owner, lambda: None)
        client = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.addAsyncCleanup(client.close)
        self.addAsyncCleanup(peer.close)
        client.addTransceiver("video", direction="recvonly")
        mic = asyncio.Queue()
        client.addTrack(SoundTrack(mic))
        received = {}
        client.on("track", lambda t: received.update({t.kind: t}))
        await client.setLocalDescription(await client.createOffer())
        messages = []
        await peer.answer(client.localDescription.sdp, messages.append)
        await client.setRemoteDescription(RTCSessionDescription(messages[0].answer, "answer"))
        async with asyncio.timeout(10):
            for _ in range(30):
                mic.put_nowait((bytes.fromhex("ff3f") * 8 + bytes.fromhex("00c0") * 8) * 10)
                for q in self.session.audio_listeners:
                    if not q.full():
                        q.put_nowait((bytes.fromhex("0011") * 8 + bytes.fromhex("00ee") * 8) * 10)
                await asyncio.sleep(.02)
            video = await received["video"].recv()
            self.assertEqual((video.width, video.height), (640, 480))
            for _ in range(20):
                audio = await received["audio"].recv()
                if abs(audio.to_ndarray().astype(float)).max() > 20:
                    break
            else:
                self.fail("only silent audio")
            while not self.session.send_audio.await_count:
                await asyncio.sleep(.02)
            self.assertEqual(len(self.session.send_audio.await_args.args[0]), 640)
        await peer.close()
        self.assertFalse(self.session.audio_listeners)
        self.assertFalse(self.session.is_talking)
