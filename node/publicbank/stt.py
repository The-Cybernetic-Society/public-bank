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
script) or `translate` (English). Its REST endpoint takes thirty seconds of audio at most. A WhatsApp voice note is Ogg
Opus, which can be cut between its pages without decoding it, so a longer note is cut here into pieces of about 25
seconds (`split_ogg_opus`), each piece is transcribed, and the words are joined in order: up to PB_STT_MAX_SECONDS
(default 300). The pieces exist only in memory for the length of the request, like the note itself. Its batch service
for long recordings is not used: it is a job with an upload to the provider's storage, which the rule above forbids.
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


# --- long notes: Ogg Opus cut between pages ---------------------------------------------------------------------------
MAX_SECONDS = int(os.environ.get("PB_STT_MAX_SECONDS", "600") or 600)      # ten minutes: about 24 pieces, a few megabytes, well under WhatsApp's 16 MB
SIDE_BY_SIDE = 6        # pieces sent to the service at once
PIECE_SECONDS = 25      # under the service's thirty, with room for a page that runs long
too_long = False        # the last transcribe() answered None because the note was longer than MAX_SECONDS


def _crc(data: bytes) -> int:
    """The checksum Ogg puts on every page (CRC-32, polynomial 0x04c11db7, no reflection, start 0)."""
    if not _CRC:
        for i in range(256):
            r = i << 24
            for _ in range(8):
                r = ((r << 1) ^ 0x04C11DB7) if r & 0x80000000 else (r << 1)
            _CRC.append(r & 0xFFFFFFFF)
    c = 0
    for b in data:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) & 0xFF) ^ b]
    return c


_CRC: list[int] = []


def _pages(audio: bytes) -> list[dict] | None:
    """The pages of an Ogg stream: header type, granule position, and the bytes after the 27-byte header. None if it is not Ogg."""
    out, i = [], 0
    while i + 27 <= len(audio):
        if audio[i:i + 4] != b"OggS":
            return None
        n = audio[i + 26]
        if i + 27 + n > len(audio):
            return None
        body = sum(audio[i + 27:i + 27 + n])
        end = i + 27 + n + body
        if end > len(audio):
            return None
        out.append({"type": audio[i + 5], "granule": int.from_bytes(audio[i + 6:i + 14], "little"), "serial": audio[i + 14:i + 18],
                    "table": audio[i + 26:i + 27 + n], "body": audio[i + 27 + n:end]})
        i = end
    return out or None


def _page(pg: dict, seq: int, granule: int, last: bool) -> bytes:
    head = (b"OggS\x00" + bytes([(pg["type"] & 0x03) | (0x04 if last else 0)]) + granule.to_bytes(8, "little") + pg["serial"]
            + seq.to_bytes(4, "little") + b"\x00\x00\x00\x00" + pg["table"])
    crc = _crc(head + pg["body"])
    return head[:22] + crc.to_bytes(4, "little") + head[26:] + pg["body"]


def ogg_opus_seconds(audio: bytes) -> float | None:
    """How long an Ogg Opus note is, from its last page (Opus counts at 48,000 a second whatever it was recorded at)."""
    pages = _pages(audio)
    if not pages or not pages[0]["body"].startswith(b"OpusHead"):
        return None
    return max(p["granule"] for p in pages) / 48000.0


def split_ogg_opus(audio: bytes, seconds: int = PIECE_SECONDS) -> list[bytes] | None:
    """An Ogg Opus note as pieces of at most about `seconds`, each a whole Ogg Opus file of its own: the note's two
    header packets, then a run of its audio pages with their positions counted from the start of the piece. It is cut
    only where a new packet begins, so nothing is decoded or re-encoded and no sound is lost. None if it is not Ogg Opus."""
    pages = _pages(audio)
    if not pages or not pages[0]["body"].startswith(b"OpusHead"):
        return None
    k = 1
    while k < len(pages) and pages[k]["granule"] == 0:       # the comment packet may run over several pages; audio pages count up from there
        k += 1
    head, body = pages[:k], pages[k:]
    if not body:
        return None
    pieces, run, start = [], [], 0
    for pg in body:
        fresh = not (pg["type"] & 0x01)                      # this page does not continue a packet from the one before
        if run and fresh and (pg["granule"] - start) / 48000.0 > seconds:
            pieces.append((start, run))
            start, run = run[-1]["granule"], []
        run.append(pg)
    pieces.append((start, run))
    out = []
    for start, run in pieces:
        b = b"".join(_page(h, n, 0, False) for n, h in enumerate(head))
        b += b"".join(_page(pg, len(head) + n, max(0, pg["granule"] - start), n == len(run) - 1) for n, pg in enumerate(run))
        out.append(b)
    return out


def _long(audio: bytes, mime: str) -> str | None:
    """A note longer than one request allows: its pieces transcribed side by side and joined in order. None if any piece
    gave no words is not assumed: silence in one piece is fine, a failure in one raises and fails the whole note."""
    from concurrent.futures import ThreadPoolExecutor
    pieces = split_ogg_opus(audio)
    if not pieces:
        return transcriber(audio, mime)
    def one(b: bytes) -> str | None:
        try:
            return transcriber(b, "audio/ogg")
        except Exception:               # one piece of many failing would lose a long note: try that piece once more, then let it fail
            return transcriber(b, "audio/ogg")
    with ThreadPoolExecutor(max_workers=SIDE_BY_SIDE) as pool:
        texts = list(pool.map(one, pieces))
    return " ".join(t for t in texts if t) or None


transcriber = _http
last_error = ""     # why the last transcribe() answered None, in a few plain words (the treasurer's TRY shows it)


def transcribe(audio: bytes, mime: str = "audio/ogg") -> str | None:
    """The words of one voice note, or None when there is no service, the note is empty or too large, or the
    service failed. Nothing about the speaker goes with it: only the audio and the model's name."""
    global last_error, too_long
    last_error, too_long = "", False
    secs = ogg_opus_seconds(audio) if audio else None
    if secs and secs > MAX_SECONDS:
        last_error, too_long = f"the recording is {int(secs)} seconds, over the {MAX_SECONDS} that can be taken at once", True
        return None
    if not audio or len(audio) > MAX_BYTES:
        last_error = "the recording was empty or over 16 MB"
        return None
    if transcriber is _http and not configured():
        last_error = "no transcription service is configured (PB_STT_URL)"
        return None
    import time
    t0 = time.time()
    try:
        text = _long(audio, mime) if secs and secs > PIECE_SECONDS + 3 else transcriber(audio, mime)
    except httpx.HTTPStatusError as e:
        last_error = f"the transcription service answered {e.response.status_code}: {e.response.text[:200]}"
        _note(secs, t0, f"failed {e.response.status_code}")
        return None
    except Exception as e:
        last_error = f"the transcription service could not be reached ({type(e).__name__})"
        _note(secs, t0, f"failed {type(e).__name__}")
        return None
    out = " ".join((text or "").split()) or None
    if not out:
        last_error = "the transcription service heard no words"
    _note(secs, t0, f"{len(out or '')} characters")
    return out


def _note(secs, t0: float, result: str) -> None:
    """One line in the service log for each voice note: how long it was, how long it took to hear, and how much text came
    back. Never the words. It goes through the server's own logger, which is the one that prints at this level."""
    import time
    logging.getLogger("uvicorn.error").info("voice note: %s seconds of sound, heard in %.1f s, %s",
                                            int(secs) if secs else "unknown", time.time() - t0, result)
