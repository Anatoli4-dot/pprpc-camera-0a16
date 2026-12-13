"""Share 8 kHz mono PCM between viewers. Only one source may use the speaker."""

import asyncio
from contextlib import asynccontextmanager, suppress

from ._aiopprpc import PPRPCError
from ._aiopprpc.const import MEDIA_FORMAT_ALAW, MEDIA_FORMAT_PCM


class SpeakerBusy(PPRPCError):
    """A talk session is already using the camera speaker."""


class CameraAudio:
    def __init__(self, owner):
        self.owner = owner
        self._lock = asyncio.Lock()
        self._speaker = asyncio.Lock()

    @asynccontextmanager
    async def listen(self):
        """The caller holds a connection. Each reader has a private bounded queue."""
        queue = asyncio.Queue(maxsize=4)
        async with self._lock:
            session = self.owner.device.session
            if not session.is_audio_requested:
                await session.start_audio()
            params = session.audio_params
            if (
                params["format"] not in (MEDIA_FORMAT_ALAW, MEDIA_FORMAT_PCM)
                or (params["sample_rate"], params["bits"], params["channels"]) != (8000, 16, 1)
            ):
                if not session.audio_listeners:
                    await session.stop_audio()
                raise PPRPCError("Unsupported camera audio format")
            session.audio_listeners.add(queue)
        try:
            yield queue
        finally:
            async with self._lock:
                session.audio_listeners.discard(queue)
                if not session.audio_listeners:
                    with suppress(PPRPCError, OSError):
                        await session.stop_audio()

    @asynccontextmanager
    async def talk(self):
        """Keep the audio engine running until SpeakStop, including during TTS."""
        if self._speaker.locked():
            raise SpeakerBusy("Camera speaker already in use")
        async with self._speaker, self.listen():
            session = self.owner.device.session
            await session.start_talk()
            try:
                yield session
            finally:
                with suppress(PPRPCError, OSError):
                    await session.stop_talk()
