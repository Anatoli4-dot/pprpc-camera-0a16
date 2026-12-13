"""Native Home Assistant WebRTC sessions sharing the local PPRPC stream."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
from fractions import Fraction
from time import monotonic

from aiortc import MediaStreamTrack, RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import candidate_from_sdp
import av
from homeassistant.components.camera import WebRTCAnswer
from homeassistant.exceptions import HomeAssistantError

from ._aiopprpc import PPRPCError
from .audio import SpeakerBusy
from .const import LOGGER


class PictureTrack(MediaStreamTrack):
    kind = "video"

    def __init__(self, device, stop):
        super().__init__()
        self.device = device
        self.stop_peer = stop
        self.start = monotonic()
        self.decoder = av.CodecContext.create("mjpeg", "r")

    async def recv(self):
        try:
            jpeg = await self.device.video.next_jpeg()
            frames = await self.device.hass.async_add_executor_job(
                self.decoder.decode, av.Packet(jpeg)
            )
            frame = frames[0]
            frame.pts = round((monotonic() - self.start) * 90000)
            frame.time_base = Fraction(1, 90000)
            return frame
        except (PPRPCError, OSError, av.FFmpegError, IndexError) as err:
            self.stop_peer()
            raise MediaStreamError from err


class SoundTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, queue):
        super().__init__()
        self.queue = queue
        self.pending = bytearray()
        self.pts = 0
        self.due = 0

    async def recv(self):
        # Split the camera's 100 ms packets into paced 20 ms audio frames.
        while len(self.pending) < 320:
            try:
                self.pending.extend(await asyncio.wait_for(self.queue.get(), 0.15))
            except TimeoutError:
                self.pending.extend(bytes(320))
        await asyncio.sleep(max(0, self.due - monotonic()))
        self.due = max(self.due, monotonic()) + 0.02
        frame = av.AudioFrame(format="s16", layout="mono", samples=160)
        frame.planes[0].update(bytes(self.pending[:320]))
        del self.pending[:320]
        frame.pts = self.pts
        frame.sample_rate = 8000
        frame.time_base = Fraction(1, 8000)
        self.pts += 160
        return frame


async def relay_microphone(device, track):
    """Open SpeakStart on actual microphone input, release it on mute or silence."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=8000, frame_size=320)
    try:
        async with AsyncExitStack() as stack:
            speaker = None
            last_voice = float("-inf")
            while True:
                try:
                    frame = await asyncio.wait_for(track.recv(), 1)
                except TimeoutError:
                    await stack.aclose()
                    speaker = None
                    continue
                for block in resampler.resample(frame):
                    pcm = bytes(block.planes[0])[:block.samples * 2]
                    if max(map(abs, memoryview(pcm).cast("h"))) > 64:
                        last_voice = monotonic()
                    if monotonic() - last_voice > 1:
                        if speaker:
                            await stack.aclose()
                            speaker = None
                        continue
                    if not speaker:
                        try:
                            speaker = await stack.enter_async_context(device.audio.talk())
                        except SpeakerBusy:
                            # TTS or another viewer may be using the speaker.
                            last_voice = float("-inf")
                            continue
                    await speaker.send_audio(pcm)
    except MediaStreamError:
        pass
    except (PPRPCError, OSError, av.FFmpegError) as err:
        LOGGER.warning("Camera talk-back stopped: %s", err)


class Peer:
    """One negotiated viewer. Stop both media directions when HA unsubscribes."""

    def __init__(self, device, on_close):
        self.device = device
        self.on_close = on_close
        self.pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        self.pc.on("connectionstatechange", self._changed)
        self.stack = AsyncExitStack()
        self.pending = []
        self.lock = asyncio.Lock()
        self.closed = False
        self.mic_task = None
        self.timer = asyncio.get_running_loop().call_later(30, self.request_close)

    def _changed(self):
        if self.pc.connectionState == "connected":
            self.timer.cancel()
        if self.pc.connectionState in ("closed", "failed"):
            self.request_close()

    def request_close(self):
        if not self.closed:
            self.device.hass.async_create_task(self.close())

    async def close(self):
        async with self.lock:
            if self.closed:
                return
            self.closed = True
            self.timer.cancel()
            self.on_close()
            if self.mic_task:
                self.mic_task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.mic_task
            try:
                await self.pc.close()
            finally:
                await self.stack.aclose()

    async def candidate(self, init):
        if self.closed or not init.candidate:
            return
        candidate = candidate_from_sdp(init.candidate.removeprefix("candidate:"))
        candidate.sdpMid = init.sdp_mid
        candidate.sdpMLineIndex = init.sdp_m_line_index
        if self.pc.remoteDescription is None:
            self.pending.append(candidate)
        else:
            await self.pc.addIceCandidate(candidate)

    async def answer(self, sdp, send):
        try:
            async with self.lock:
                if self.closed:
                    return
                pc = self.pc
                await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
                for item in self.pending:
                    await pc.addIceCandidate(item)
                self.pending.clear()
                await self.stack.enter_async_context(self.device.video.view())
                pc.addTrack(PictureTrack(self.device, self.request_close))
                audio = next((t for t in pc.getTransceivers() if t.kind == "audio"), None)
                if audio is not None:
                    queue = await self.stack.enter_async_context(self.device.audio.listen())
                    pc.addTrack(SoundTrack(queue))
                await pc.setLocalDescription(await pc.createAnswer())
                if audio and audio.currentDirection in ("sendrecv", "recvonly"):
                    self.mic_task = self.device.hass.async_create_background_task(
                        relay_microphone(self.device, audio.receiver.track), "PPRPC microphone"
                    )
                send(WebRTCAnswer(pc.localDescription.sdp))
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as err:
            await self.close()
            raise HomeAssistantError(f"Cannot open PPRPC WebRTC stream: {err}") from err
