"""60db Speech-to-Text plugin for the LiveKit Agents framework (0.12.x).

60db STT is a batch (HTTP multipart) API, so this implements the non-streaming
``livekit.agents.stt.STT`` interface (``_recognize_impl``). In a real-time
``VoicePipelineAgent`` it is wrapped by ``StreamAdapter`` (VAD-driven chunking)
so each detected utterance is POSTed to ``/stt``.

Docs: https://docs.60db.ai/api-reference/stt/speech-to-text
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import aiohttp

from livekit import rtc
from livekit.agents import (
    DEFAULT_API_CONNECT_OPTIONS,
    APIConnectOptions,
    APIStatusError,
    stt,
    utils,
)
from livekit.agents.utils import AudioBuffer

DEFAULT_BASE_URL = "https://api.60db.ai"


@dataclass
class _STTOptions:
    api_key: str
    language: str
    diarize: bool
    base_url: str


class STT(stt.STT):
    def __init__(
        self,
        *,
        language: str = "auto",
        diarize: bool = False,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        http_session: aiohttp.ClientSession | None = None,
    ) -> None:
        super().__init__(
            capabilities=stt.STTCapabilities(streaming=False, interim_results=False),
        )

        api_key = api_key or os.environ.get("SIXTYDB_API_KEY")
        if not api_key:
            raise ValueError(
                "60db API key is required: pass api_key= or set SIXTYDB_API_KEY"
            )

        self._opts = _STTOptions(
            api_key=api_key,
            language=language,
            diarize=diarize,
            base_url=base_url.rstrip("/"),
        )
        self._session = http_session

    def _ensure_session(self) -> aiohttp.ClientSession:
        if not self._session:
            self._session = utils.http_context.http_session()
        return self._session

    async def _recognize_impl(
        self,
        buffer: AudioBuffer,
        *,
        language: str | None,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> stt.SpeechEvent:
        lang = language or self._opts.language
        wav_bytes = rtc.combine_audio_frames(buffer).to_wav_bytes()

        form = aiohttp.FormData()
        form.add_field(
            "file", wav_bytes, filename="audio.wav", content_type="audio/wav"
        )
        if lang and lang != "auto":
            form.add_field("language", lang)
        if self._opts.diarize:
            form.add_field("diarize", "true")

        session = self._ensure_session()
        try:
            async with session.post(
                f"{self._opts.base_url}/stt",
                data=form,
                headers={"Authorization": f"Bearer {self._opts.api_key}"},
                timeout=aiohttp.ClientTimeout(total=30, connect=conn_options.timeout),
            ) as resp:
                if resp.status != 200:
                    raise APIStatusError(
                        message=await resp.text(),
                        status_code=resp.status,
                        request_id=None,
                        body=None,
                    )
                data = await resp.json()
        except aiohttp.ClientError as e:
            raise APIStatusError(
                message=str(e), status_code=-1, request_id=None, body=None
            ) from e

        return stt.SpeechEvent(
            type=stt.SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[
                stt.SpeechData(
                    text=data.get("text", "") or "",
                    language=data.get("language") or lang or "",
                )
            ],
        )
