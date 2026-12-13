"""Continuously publish the shared JPEG feed to an RTSP receiver."""

from __future__ import annotations

import asyncio
import contextlib
import socket
from urllib.parse import urlsplit

import voluptuous as vol

from ._aiopprpc import PPRPCError
from .audio import CameraAudio
from .const import LOGGER
from .video import VideoSource


def validate_rtsp_url(value: str) -> str:
    """An empty destination disables publishing."""
    value = value.strip()
    if not value:
        return ""
    try:
        url = urlsplit(value)
        if (
            url.scheme == "rtsp" and url.hostname and url.port != 0
            and url.path.strip("/") and not url.fragment
            and not any(c.isspace() or ord(c) < 32 for c in value)
        ):
            return value
    except ValueError:
        pass
    raise vol.Invalid("Expected rtsp://host:8554/stream")


async def _send_pcm(writer, queue):
    loop = asyncio.get_running_loop()
    while True:
        try:
            pcm = await asyncio.wait_for(queue.get(), 0.3)
        except TimeoutError:
            # Keep FFmpeg reading both inputs if the microphone temporarily stalls.
            pcm = bytes(4800)
        await loop.sock_sendall(writer, pcm)


@contextlib.asynccontextmanager
async def _audio_pipe(audio):
    if audio is None:
        yield (), (), ("-an",)
        return
    async with audio.listen() as queue:
        reader, writer = socket.socketpair()
        with reader, writer:
            writer.setblocking(False)
            task = asyncio.create_task(_send_pcm(writer, queue))
            try:
                fd = reader.fileno()
                yield (fd,), (
                    "-f", "s16le", "-ar", "8000",
                    "-ac", "1", "-probesize", "32", "-i", f"pipe:{fd}",
                ), ("-c:a", "aac", "-ar", "16000", "-b:a", "32k")
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, ConnectionError):
                    await task


async def publish(video: VideoSource, binary: str, url: str, audio: CameraAudio | None = None) -> None:
    """One publisher, one camera reference. Bound both backpressure and shutdown."""
    async with video.view(), _audio_pipe(audio) as (fds, inputs, codec):
        jpeg = await video.next_jpeg()
        process = await asyncio.create_subprocess_exec(
            binary, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-use_wallclock_as_timestamps", "1", "-f", "mjpeg",
            "-probesize", "32", "-analyzeduration", "0", "-i", "pipe:0",
            *inputs, *codec, "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-tune", "zerolatency",
            "-pix_fmt", "yuv420p", "-fps_mode", "vfr", "-g", "20",
            "-f", "rtsp", "-rtsp_transport", "tcp", url,
            pass_fds=fds, stdin=asyncio.subprocess.PIPE,
            # FFmpeg errors can include the destination with its password.
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            while True:
                process.stdin.write(jpeg)
                async with asyncio.timeout(5):
                    await process.stdin.drain()
                jpeg = await video.next_jpeg()
        finally:
            process.stdin.close()
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()


async def publish_forever(video: VideoSource, binary: str, url: str, audio: CameraAudio | None = None) -> None:
    """Restart on camera or RTSP failure, backing off during prolonged outages."""
    delay = 2
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        try:
            await publish(video, binary, url, audio)
        except (PPRPCError, OSError) as err:
            if loop.time() - started > 60:
                delay = 2
            LOGGER.warning(
                "RTSP interrupted (%s). Check camera, FFmpeg and receiver. Retrying in %ds",
                type(err).__name__, delay,
            )
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)
