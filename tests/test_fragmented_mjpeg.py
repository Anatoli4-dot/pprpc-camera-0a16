import unittest

from custom_components.pprpc_camera_0a16._aiopprpc.const import Encryption, Flag, MEDIA_FORMAT_MJPEG, MessageType
from custom_components.pprpc_camera_0a16._aiopprpc.crypto import encrypt_av
from custom_components.pprpc_camera_0a16._aiopprpc.protocol import AVPacket, FixedHeader
from custom_components.pprpc_camera_0a16._aiopprpc.session import Session
from custom_components.pprpc_camera_0a16._aiopprpc.types import DeviceDescriptor


SESSION_KEY = "synthetic-session-key"
JPEG = bytes.fromhex("ffd8") + b"synthetic video frame" * 4 + bytes.fromhex("ffd9")
TRAILER = b"tail"


class FragmentedMJPEGTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = Session(DeviceDescriptor("test-camera", "127.0.0.1"))
        self.session.session_key = SESSION_KEY

    async def push(self, payload, *, sequence=1, timestamp=100, encrypted_length=0,
                   flag=Flag.EXT):
        header = FixedHeader(MessageType.AV, flag, len(payload), False, 0)
        packet = AVPacket(header, True, MEDIA_FORMAT_MJPEG, Encryption.AES256,
                          0, sequence, timestamp, encrypted_length, payload)
        await self.session.handle_incoming_media_packet(packet)

    async def test_whole_frame_is_preserved(self):
        await self.push(b"\x01\x00" + JPEG + TRAILER, flag=Flag.ALT)
        self.assertEqual(self.session.frame_buffer.latest_frame.data, JPEG)
        self.assertEqual(self.session.video_frames, 1)

    async def test_reassembles_before_decrypting_using_first_packet_metadata(self):
        wire, encrypted_length = encrypt_av(SESSION_KEY, 1, 100, 0, JPEG + TRAILER, 32)

        await self.push(b"\x01\x01\x00" + wire[:9], encrypted_length=encrypted_length)
        await self.push(b"\x01\x02\x00" + wire[9:41], timestamp=0)
        self.assertEqual(self.session.video_frames, 0)
        self.assertEqual(self.session.av_undecodable, 0)

        await self.push(b"\x01\xff\x00" + wire[41:], timestamp=0)
        frame = self.session.frame_buffer.latest_frame
        self.assertEqual((frame.idx, frame.data), (1, JPEG))
        self.assertEqual(self.session.video_frames, 1)

    async def test_missing_fragment_is_discarded_and_next_frame_recovers(self):
        await self.push(b"\x01\x01\x00" + JPEG[:15])
        await self.push(b"\x01\x03\x00" + JPEG[25:45])
        await self.push(b"\x01\xff\x00" + JPEG[45:])
        self.assertEqual(self.session.video_frames, 0)

        await self.push(b"\x01\x01\x00" + JPEG[:15], sequence=2)
        await self.push(b"\x01\xff\x00" + JPEG[15:], sequence=2)
        self.assertEqual(self.session.frame_buffer.latest_frame.data, JPEG)

    async def test_fragment_from_another_sequence_does_not_complete_frame(self):
        await self.push(b"\x01\x01\x00" + JPEG[:15], sequence=1)
        await self.push(b"\x01\xff\x00" + JPEG[15:], sequence=2)
        self.assertEqual(self.session.video_frames, 0)

    async def test_last_fragment_can_contain_a_whole_frame(self):
        await self.push(b"\x01\xff\x00" + JPEG + TRAILER)
        self.assertEqual(self.session.frame_buffer.latest_frame.data, JPEG)
