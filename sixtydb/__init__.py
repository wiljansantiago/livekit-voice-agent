"""60db plugin for LiveKit Agents — Speech-to-Text and Text-to-Speech.

A lightweight, self-contained plugin (no PyPI package required) that mirrors the
built-in ``deepgram`` / ``elevenlabs`` plugin interfaces so 60db can be used as a
drop-in STT and/or TTS provider in a ``VoicePipelineAgent``.

    from sixtydb import STT, TTS

Requires the ``SIXTYDB_API_KEY`` environment variable.
"""

from .stt import STT
from .tts import TTS

__all__ = ["STT", "TTS"]
