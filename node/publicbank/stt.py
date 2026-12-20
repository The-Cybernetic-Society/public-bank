"""
Voice notes → text. A business owner answers the Commons by talking; what is kept is the transcript.

The audio is held in memory for the length of one request, sent to the transcription service, and dropped. It
is never written to the database or to disk. With no service configured, `transcribe` answers None and the chat
asks for a typed reply instead.

The service is any endpoint that speaks the OpenAI transcription shape (multipart `file` + `model`, JSON `text`
back): PB_STT_URL is the full URL of that endpoint, PB_STT_KEY the bearer key, PB_STT_MODEL the model name,
PB_STT_LANGUAGE an optional ISO code to pin the language (unset: the service detects it, which is what a group
that mixes English, Hindi, Konkani and Marathi needs). Tests replace `transcriber`.

Sarvam (PB_STT_URL=https://api.sarvam.ai/speech-to-text) is spoken to in its own shape: the key goes in an
`api-subscription-key` header, the answer is `transcript`, the model defaults to saaras:v4, the language to `unknown`
(detect), and PB_STT_MODE picks what comes back: `transcribe` (default: the words in the language and script they were
said in, so the owner can check the "I heard: …" echo), `codemix` (English words in English, the rest in native
script) or `translate` (English). Its REST endpoint is for notes of about thirty seconds; a longer one fails and the
chat asks for a shorter note or a typed answer.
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
MODE = os.environ.get("PB_STT_MODE", "")
SARVAM = "sarvam.ai" in URL
MAX_BYTES = 16 * 1024 * 1024    # WhatsApp's own ceiling for an audio message
EXT = {"audio/ogg": "ogg", "audio/opus": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr", "audio/wav": "wav",
       "audio/x-wav": "wav", "audio/webm": "webm"}


def configured() -> bool:
    return bool(URL and (MODEL or SARVAM))


def _sarvam(audio: bytes, base: str) -> str | None:
    data = {"model": MODEL or "saaras:v4", "language_code": LANGUAGE or "unknown"}
    if MODE:
        data["mode"] = MODE
    r = httpx.post(URL, headers={"api-subscription-key": KEY}, data=data,
                   files={"file": (f"voice.{EXT.get(base, 'ogg')}", audio, base or "audio/ogg")}, timeout=60)
    r.raise_for_status()
    return (r.json().get("transcript") or "").strip() or None


def _http(audio: bytes, mime: str) -> str | None:
    base = mime.split(";")[0].strip().lower()
    if SARVAM:
        return _sarvam(audio, base)
    data = {"model": MODEL}
    if LANGUAGE:
        data["language"] = LANGUAGE
    r = httpx.post(URL, headers={"Authorization": f"Bearer {KEY}"} if KEY else {}, data=data,
                   files={"file": (f"voice.{EXT.get(base, 'ogg')}", audio, base or "audio/ogg")}, timeout=60)
    r.raise_for_status()
    return (r.json().get("text") or "").strip() or None


transcriber = _http
last_error = ""     # why the last transcribe() answered None, in a few plain words (the treasurer's TRY shows it)


def transcribe(audio: bytes, mime: str = "audio/ogg") -> str | None:
    """The words of one voice note, or None when there is no service, the note is empty or too large, or the
    service failed. Nothing about the speaker goes with it: only the audio and the model's name."""
    global last_error
    last_error = ""
    if not audio or len(audio) > MAX_BYTES:
        last_error = "the recording was empty or over 16 MB"
        return None
    if transcriber is _http and not configured():
        last_error = "no transcription service is configured (PB_STT_URL)"
        return None
    try:
        text = transcriber(audio, mime)
    except httpx.HTTPStatusError as e:
        last_error = f"the transcription service answered {e.response.status_code}: {e.response.text[:200]}"
        log.info("transcription failed: %s", e.response.status_code)
        return None
    except Exception as e:
        last_error = f"the transcription service could not be reached ({type(e).__name__})"
        log.info("transcription failed: %s", type(e).__name__)
        return None
    out = " ".join((text or "").split()) or None
    if not out:
        last_error = "the transcription service heard no words"
    return out
