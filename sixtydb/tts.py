"""60db Text-to-Speech plugin for the LiveKit Agents framework (0.12.x).

Implements the same ``livekit.agents.tts.TTS`` interface used by the built-in
``elevenlabs`` / ``openai`` plugins so it is a drop-in, swappable provider in a
``VoicePipelineAgent``.

Streaming uses the 60db WebSocket TTS API (``wss://api.60db.ai/ws/tts``) with
``LINEAR16`` (raw PCM16, mono, little-endian) so the audio can be fed straight
into the pipeline. The one-shot ``synthesize()`` path reuses the same WebSocket
so the audio characteristics are identical regardless of entry point.

Docs: https://docs.60db.ai/websocket-api/tts
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from dataclasses import dataclass

import aiohttp

from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectionError,
    APIConnectOptions,
    APIStatusError,
    tts,
    utils,
)

# Documented 60db default voice (see docs.60db.ai/websocket-api/tts)
DEFAULT_VOICE_ID = "fbb75ed2-975a-40c7-9e06-38e30524a9a1"
DEFAULT_BASE_URL = "https://api.60db.ai"
# LINEAR16 supports 8000 / 16000 / 24000 / 48000 Hz
DEFAULT_SAMPLE_RATE = 24000
NUM_CHANNELS = 1


@dataclass
class _TTSOptions:
    api_key: str
    voice_id: str
    sample_rate: int
    speed: float
    stability: float
    similarity: float
    ws_url: str


def _to_ws_url(base_url: str) -> str:
    # https://api.60db.ai -> wss://api.60db.ai/ws/tts
    ws = base_url.replace("https://", "wss://").replace("http://", "ws://")
    return ws.rstrip("/") + "/ws/tts"


class TTS(tts.TTS):
    def __init__(
        self,
        *,
        voice_id: str = DEFAULT_VOICE_ID,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        speed: float = 1.0,
        stability: float = 50.0,
        similarity: float = 75.0,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        http_session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=True),
            sample_rate=sample_rate,
            num_channels=NUM_CHANNELS,
        )

        api_key = api_key or os.environ.get("SIXTYDB_API_KEY")
        if not api_key:
            raise ValueError(
                "60db API key is required: pass api_key= or set SIXTYDB_API_KEY"
            )

        self._opts = _TTSOptions(
            api_key=api_key,
            voice_id=voice_id,
            sample_rate=sample_rate,
            speed=speed,
            stability=stability,
            similarity=similarity,
            ws_url=_to_ws_url(base_url),
        )
        self._session = http_session

    def _ensure_session(self) -> aiohttp.ClientSession:
        if not self._session:
            self._session = utils.http_context.http_session()
        return self._session

    async def _connect_ws(self) -> aiohttp.ClientWebSocketResponse:
        session = self._ensure_session()
        url = f"{self._opts.ws_url}?apiKey={self._opts.api_key}"
        return await session.ws_connect(url)

    def synthesize(
        self,
        text: str,
        *,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> "ChunkedStream":
        return ChunkedStream(tts=self, input_text=text, conn_options=conn_options)

    def stream(
        self, *, conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS
    ) -> "SynthesizeStream":
        return SynthesizeStream(tts=self, conn_options=conn_options)


def _create_context_msg(opts: _TTSOptions, context_id: str) -> str:
    return json.dumps(
        {
            "create_context": {
                "context_id": context_id,
                "voice_id": opts.voice_id,
                "audio_config": {
                    "audio_encoding": "LINEAR16",
                    "sample_rate_hertz": opts.sample_rate,
                },
                "speed": opts.speed,
                "stability": opts.stability,
                "similarity": opts.similarity,
            }
        }
    )


class ChunkedStream(tts.ChunkedStream):
    """One-shot synthesis (used by non-streaming callers). Drives the same
    WebSocket: create_context -> send_text -> close_context."""

    def __init__(
        self, *, tts: TTS, input_text: str, conn_options: APIConnectOptions
    ) -> None:
        super().__init__(tts=tts, input_text=input_text, conn_options=conn_options)
        self._tts: TTS = tts
        self._opts = tts._opts

    async def _run(self) -> None:
        request_id = utils.shortuuid()
        context_id = utils.shortuuid()
        ws = await self._tts._connect_ws()

        try:
            await ws.send_str(_create_context_msg(self._opts, context_id))
            await ws.send_str(
                json.dumps(
                    {"send_text": {"context_id": context_id, "text": self._input_text}}
                )
            )
            # close_context flushes remaining text, emits final audio, then closes
            await ws.send_str(json.dumps({"close_context": {"context_id": context_id}}))

            bstream = utils.audio.AudioByteStream(
                sample_rate=self._opts.sample_rate, num_channels=NUM_CHANNELS
            )

            while True:
                msg = await ws.receive()
                if msg.type in (
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    break
                if msg.type != aiohttp.WSMsgType.TEXT:
                    continue

                data = json.loads(msg.data)
                if "audio_chunk" in data:
                    pcm = base64.b64decode(data["audio_chunk"]["audioContent"])
                    for frame in bstream.write(pcm):
                        self._event_ch.send_nowait(
                            tts.SynthesizedAudio(request_id=request_id, frame=frame)
                        )
                elif "context_closed" in data:
                    for frame in bstream.flush():
                        self._event_ch.send_nowait(
                            tts.SynthesizedAudio(request_id=request_id, frame=frame)
                        )
                    break
                elif "error" in data:
                    raise APIStatusError(
                        message=data["error"].get("message", "60db TTS error"),
                        status_code=-1,
                        request_id=request_id,
                        body=None,
                    )
        finally:
            if not ws.closed:
                await ws.close()


class SynthesizeStream(tts.SynthesizeStream):
    """Streaming synthesis. Tokens are appended via send_text; each pipeline
    flush() maps to a 60db flush_context, which yields a final audio segment."""

    def __init__(self, *, tts: TTS, conn_options: APIConnectOptions) -> None:
        super().__init__(tts=tts, conn_options=conn_options)
        self._tts: TTS = tts
        self._opts = tts._opts

    async def _run(self) -> None:
        request_id = utils.shortuuid()
        context_id = utils.shortuuid()
        ws = await self._tts._connect_ws()

        try:
            await ws.send_str(_create_context_msg(self._opts, context_id))

            async def send_task() -> None:
                async for data in self._input_ch:
                    if isinstance(data, self._FlushSentinel):
                        await ws.send_str(
                            json.dumps({"flush_context": {"context_id": context_id}})
                        )
                        continue
                    await ws.send_str(
                        json.dumps(
                            {"send_text": {"context_id": context_id, "text": data}}
                        )
                    )
                # input exhausted: flush remaining text and close the context
                await ws.send_str(
                    json.dumps({"close_context": {"context_id": context_id}})
                )

            async def recv_task() -> None:
                bstream = utils.audio.AudioByteStream(
                    sample_rate=self._opts.sample_rate, num_channels=NUM_CHANNELS
                )
                segment_id = utils.shortuuid()
                last_frame: rtc.AudioFrame | None = None

                def _emit(is_final: bool) -> None:
                    nonlocal last_frame
                    if last_frame is not None:
                        self._event_ch.send_nowait(
                            tts.SynthesizedAudio(
                                request_id=request_id,
                                segment_id=segment_id,
                                frame=last_frame,
                                is_final=is_final,
                            )
                        )
                        last_frame = None

                while True:
                    msg = await ws.receive()
                    if msg.type in (
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                    ):
                        raise APIConnectionError(
                            "60db TTS websocket closed unexpectedly"
                        )
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue

                    data = json.loads(msg.data)
                    if "audio_chunk" in data:
                        pcm = base64.b64decode(data["audio_chunk"]["audioContent"])
                        for frame in bstream.write(pcm):
                            _emit(is_final=False)
                            last_frame = frame
                    elif "flush_completed" in data:
                        # end of a synthesis segment -> drain + mark final
                        for frame in bstream.flush():
                            _emit(is_final=False)
                            last_frame = frame
                        _emit(is_final=True)
                        # reset for the next segment
                        bstream = utils.audio.AudioByteStream(
                            sample_rate=self._opts.sample_rate,
                            num_channels=NUM_CHANNELS,
                        )
                        segment_id = utils.shortuuid()
                    elif "context_closed" in data:
                        for frame in bstream.flush():
                            _emit(is_final=False)
                            last_frame = frame
                        _emit(is_final=True)
                        break
                    elif "error" in data:
                        raise APIStatusError(
                            message=data["error"].get("message", "60db TTS error"),
                            status_code=-1,
                            request_id=request_id,
                            body=None,
                        )
                    # ignore: connecting / connection_established / context_created

            tasks = [
                asyncio.create_task(send_task()),
                asyncio.create_task(recv_task()),
            ]
            try:
                await asyncio.gather(*tasks)
            finally:
                await utils.aio.gracefully_cancel(*tasks)
        finally:
            if not ws.closed:
                await ws.close()
