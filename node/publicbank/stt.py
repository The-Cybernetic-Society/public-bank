"""
Voice notes → text. A business owner answers the Commons by talking; what is kept is the transcript.

The audio is held in memory for the length of one request, sent to the transcription service, and dropped. It
is never written to the database or to disk. With no service configured, `transcribe` answers None and the chat
asks for a typed reply instead.

The service is any endpoint that speaks the OpenAI transcription shape (multipart `file` + `model`, JSON `text`
back): PB_STT_URL is the full URL of that endpoint, PB_STT_KEY the bearer key, PB_STT_MODEL the model name,
PB_STT_LANGUAGE an optional ISO code to pin the language (unset: the service detects it, which is what a group
that mixes English, Hindi, Konkani and Marathi needs). Tests replace `transcriber`.
"""
from __future__ import annotations

import logging
import os

import httpx

log = logging.getLogger("publicbank.stt")
URL = os.environ.get("PB_STT_URL", "")
KEY = os.environ.get("PB_STT_KEY", "")
MODEL = os.environ.get("PB_STT_MODEL", "")
LANGUAGE = os.environ.get("PB_STT_LANGUAGE", "")
MAX_BYTES = 16 * 1024 * 1024    # WhatsApp's own ceiling for an audio message
EXT = {"audio/ogg": "ogg", "audio/opus": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/wav": "wav",
       "audio/x-wav": "wav", "audio/webm": "webm"}


def configured() -> bool:
    return bool(URL and MODEL)


def _http(audio: bytes, mime: str) -> str | None:
    base = mime.split(";")[0].strip().lower()
    data = {"model": MODEL}
    if LANGUAGE:
        data["language"] = LANGUAGE
    r = httpx.post(URL, headers={"Authorization": f"Bearer {KEY}"} if KEY else {}, data=data,
                   files={"file": (f"voice.{EXT.get(base, 'ogg')}", audio, base or "audio/ogg")}, timeout=60)
    r.raise_for_status()
    return (r.json().get("text") or "").strip() or None


transcriber = _http


def transcribe(audio: bytes, mime: str = "audio/ogg") -> str | None:
    """The words of one voice note, or None when there is no service, the note is empty or too large, or the
    service failed. Nothing about the speaker goes with it: only the audio and the model's name."""
    if not audio or len(audio) > MAX_BYTES:
        return None
    if transcriber is _http and not configured():
        return None
    try:
        text = transcriber(audio, mime)
    except Exception as e:
        log.info("transcription failed: %s", type(e).__name__)
        return None
    return " ".join((text or "").split()) or None
