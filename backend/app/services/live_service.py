"""LIVE transcription support — server-side, chunk-by-chunk, while a recording
is still in progress.

The Android APK sends one complete WebM file per ~30 s chunk; the PWA sends a
single MediaRecorder stream cut into ~10 s slices where only slice 0 carries a
container header. This module normalises both into audio Groq can transcribe,
filters Whisper's known silence hallucinations, and persists the resulting
segments in the storage backend (no DB tables):

    live/<sid>/owner         user_id, plain text
    live/<sid>/state.json    {"started_at", "last_chunk_at", "last_duration"}
    live/<sid>/seg_NNNN.json {"idx", "text", "started_at_s", "created_at"}

`last_duration` is the cumulative decoded duration of the PWA stream *before*
the current slice, so each slice is extracted exactly once with no overlap.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
import time
import unicodedata

from app.services.storage import get_storage_backend

STORAGE_KEY_PREFIX = (os.environ.get("STORAGE_KEY_PREFIX") or "").strip("/")

WEBM_MAGIC = b"\x1a\x45\xdf\xa3"

# Whisper's known hallucinations on silence, compared without accents/case.
HALLUCINATIONS = [
    "Sous-titrage Societe Radio-Canada",
    "Sous-titrage ST' 501",
    "Merci d'avoir regarde",
    "Sous-titres realises par la communaute d'Amara.org",
]

# A recording counts as "live" while its last chunk arrived within this window.
LIVE_WINDOW_S = 180.0

# PWA fallback: when a slice's exact duration can't be measured, transcribe at
# most this many trailing seconds.
PWA_TAIL_FALLBACK_S = 30.0

# Transcription is serialized per session so the PWA `last_duration` cursor
# advances strictly in chunk order even under concurrent uploads.
_per_session_locks: dict[str, asyncio.Lock] = {}


def _session_lock(session_id: str) -> asyncio.Lock:
    return _per_session_locks.setdefault(session_id, asyncio.Lock())


def _key(*parts: str) -> str:
    body = "/".join(p.strip("/") for p in parts if p)
    return f"{STORAGE_KEY_PREFIX}/{body}" if STORAGE_KEY_PREFIX else body


def chunk_key(session_id: str, idx: int) -> str:
    return _key("chunks", session_id, f"chunk_{idx:04d}.webm")


def owner_key(session_id: str) -> str:
    return _key("live", session_id, "owner")


def state_key(session_id: str) -> str:
    return _key("live", session_id, "state.json")


def seg_key(session_id: str, idx: int) -> str:
    return _key("live", session_id, f"seg_{idx:04d}.json")


# ─── text / hallucination helpers ──────────────────────────────────────


def _normalize(text: str) -> str:
    """Lowercase, strip accents/diacritics — for hallucination matching."""
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower().strip()


def is_hallucination(text: str) -> bool:
    n = _normalize(text)
    if not n:
        return True
    return any(_normalize(h) == n for h in HALLUCINATIONS)


def _has_container_header(data: bytes) -> bool:
    head = data[:12]
    return head[:4] == WEBM_MAGIC or head[:4] == b"OggS" or head[4:8] == b"ftyp"


def _probe_duration(path: str) -> float:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=60,
    )
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


# ─── storage state ────────────────────────────────────────────────────


async def _read_state(backend, session_id: str) -> dict:
    try:
        raw = await backend.download(state_key(session_id))
        return json.loads(raw.decode("utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


async def _write_state(backend, session_id: str, **fields) -> dict:
    state = await _read_state(backend, session_id)
    state.update(fields)
    await backend.upload(
        state_key(session_id), json.dumps(state).encode("utf-8"), "application/json"
    )
    return state


async def get_state(backend, session_id: str) -> dict:
    """Public accessor for the live session state dict ({} when absent)."""
    return await _read_state(backend, session_id)


async def get_owner(backend, session_id: str) -> str | None:
    try:
        return (await backend.download(owner_key(session_id))).decode("utf-8").strip()
    except FileNotFoundError:
        return None


async def note_chunk_received(backend, session_id: str, user_id: str) -> dict:
    """Record a chunk arrival: write the owner on the first chunk and bump
    last_chunk_at. Raises PermissionError if the session belongs to another
    user. Returns the updated state dict."""
    try:
        existing = (await backend.download(owner_key(session_id))).decode("utf-8").strip()
        if existing and existing != user_id:
            raise PermissionError(f"live session {session_id} owned by another user")
    except FileNotFoundError:
        await backend.upload(owner_key(session_id), user_id.encode("utf-8"), "text/plain")

    now = time.time()
    state = await _read_state(backend, session_id)
    if "started_at" not in state:
        state["started_at"] = now
    state["last_chunk_at"] = now
    await backend.upload(
        state_key(session_id), json.dumps(state).encode("utf-8"), "application/json"
    )
    return state


async def list_segments(backend, session_id: str) -> list[dict]:
    try:
        # list_prefix on the local driver wants a directory, not a filename prefix.
        keys = [k for k in await backend.list_prefix(_key("live", session_id))
                if k.rsplit("/", 1)[-1].startswith("seg_")]
    except Exception:
        return []
    segs: list[dict] = []
    for k in keys:
        try:
            raw = await backend.download(k)
            segs.append(json.loads(raw.decode("utf-8")))
        except Exception:
            continue
    segs.sort(key=lambda s: s.get("idx", 0))
    return segs


async def build_live_transcript(backend, session_id: str) -> str:
    segs = await list_segments(backend, session_id)
    parts = [s.get("text", "") for s in segs if s.get("text")]
    return " ".join(p for p in parts if p)


async def list_live_session_ids(backend) -> list[str]:
    """Enumerate every `live/<sid>/...` session currently in storage."""
    try:
        keys = await backend.list_prefix(_key("live"))
    except Exception:
        return []
    prefix = _key("live")
    sids: set[str] = set()
    for k in keys:
        rel = k
        if prefix and rel.startswith(prefix + "/"):
            rel = rel[len(prefix) + 1:]
        elif rel.startswith("live/"):
            rel = rel[len("live/"):]
        first = rel.split("/", 1)[0] if rel else ""
        if first:
            sids.add(first)
    return sorted(sids)


def _pcm_to_wav(pcm: bytes, rate: int = 16000) -> bytes:
    import io, wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# ─── audio preparation ────────────────────────────────────────────────


async def _read_chunk(backend, session_id: str, idx: int) -> bytes:
    return await backend.download(chunk_key(session_id, idx))


async def prepare_chunk_audio(backend, session_id: str, idx: int):
    """Return (audio_bytes, mime, started_at_s) to transcribe chunk `idx`.

    - APK standalone chunk (container header present) → WebM bytes as-is.
    - PWA stream slice (no header) → rebuild the full stream and extract the
      tail slice into 16 kHz mono WAV.

    Caller must hold the per-session lock (the PWA path advances the shared
    `last_duration` cursor).
    """
    data = await _read_chunk(backend, session_id, idx)

    if _has_container_header(data):
        # APK standalone chunk (or PWA slice 0). Normalise to WAV so Groq never
        # trips on the container/extension (APK codec may be AAC, not Opus).
        with tempfile.TemporaryDirectory(prefix="nomad_live_apk_") as tmp:
            src = os.path.join(tmp, "in.bin")
            wav = os.path.join(tmp, "out.wav")
            with open(src, "wb") as f:
                f.write(data)
            r = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", src,
                 "-ar", "16000", "-ac", "1", "-f", "wav", wav],
                capture_output=True, text=True, timeout=120,
            )
            if r.returncode == 0 and os.path.exists(wav) and os.path.getsize(wav) > 44:
                with open(wav, "rb") as f:
                    return f.read(), "audio/wav", float(idx * 30)
        return data, "audio/webm", float(idx * 30)

    # PWA stream slice: MediaRecorder WebM carries no duration, so decode the
    # whole stream so far to 16 kHz mono PCM and measure it in samples.
    async def _decode_upto(last: int) -> bytes:
        with tempfile.TemporaryDirectory(prefix="nomad_live_") as tmp:
            raw = os.path.join(tmp, "stream.webm")
            with open(raw, "wb") as out:
                for i in range(last + 1):
                    out.write(await _read_chunk(backend, session_id, i))
            r = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", raw,
                 "-ar", "16000", "-ac", "1", "-f", "s16le", "pipe:1"],
                capture_output=True, timeout=300,
            )
            return r.stdout or b""

    BYTES_PER_S = 16000 * 2
    pcm = await _decode_upto(idx)
    total = len(pcm) / BYTES_PER_S
    state = await _read_state(backend, session_id)
    prev = state.get("last_duration")
    if prev is None:
        prev = len(await _decode_upto(idx - 1)) / BYTES_PER_S if idx > 0 else 0.0
    prev = float(prev)
    if total <= prev:
        # Nothing new decoded (or cursor ahead): fall back to the trailing tail.
        prev = max(0.0, total - PWA_TAIL_FALLBACK_S)
    await _write_state(backend, session_id, last_duration=total)

    start = prev
    tail = pcm[int(start * BYTES_PER_S) // 2 * 2:]
    if len(tail) < BYTES_PER_S // 2:
        raise ValueError(f"PWA slice {idx} has under 0.5 s of new audio")
    wav_bytes = _pcm_to_wav(tail)
    return wav_bytes, "audio/wav", start


async def _groq_transcribe(audio: bytes, mime: str, groq_key: str) -> dict:
    from app.services.groq_service import GroqService

    svc = GroqService()
    if mime == "audio/wav":
        return await svc.transcribe_bytes(audio, "audio/wav", api_key=groq_key)
    return await svc.transcribe_chunk(audio, api_key=groq_key)


async def transcribe_chunk_now(session_id: str, idx: int, groq_key: str) -> dict:
    """Transcribe one chunk and return Groq's raw result dict. Does NOT store a
    segment — used by the /transcribe/chunk endpoint."""
    backend = get_storage_backend()
    async with _session_lock(session_id):
        audio, mime, _ = await prepare_chunk_audio(backend, session_id, idx)
        return await _groq_transcribe(audio, mime, groq_key)


# ─── background pipeline ──────────────────────────────────────────────


async def transcribe_and_store(session_id: str, user_id: str, idx: int, groq_key: str) -> bool:
    """Transcribe one chunk and persist its segment. Returns True if a segment
    was stored. Never raises — transcription failures are logged and swallowed
    so an upload is never blocked."""
    backend = get_storage_backend()
    try:
        async with _session_lock(session_id):
            audio, mime, started_at = await prepare_chunk_audio(backend, session_id, idx)
            result = await _groq_transcribe(audio, mime, groq_key)
    except Exception as e:
        print(f"[LIVE] transcribe failed {session_id}/{idx}: {e}")
        return False

    text = (result.get("text") or "").strip()
    if not text or is_hallucination(text):
        print(f"[LIVE] skip segment {session_id}/{idx} (empty or hallucination)")
        return False

    seg = {
        "idx": idx,
        "text": text,
        "started_at_s": started_at,
        "created_at": time.time(),
    }
    try:
        await backend.upload(
            seg_key(session_id, idx),
            json.dumps(seg, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )
    except Exception as e:
        print(f"[LIVE] segment store failed {session_id}/{idx}: {e}")
        return False
    return True


def live_transcription_enabled() -> bool:
    return (os.environ.get("LIVE_SERVER_TRANSCRIBE") or "on").strip().lower() != "off"


async def live_transcribe_chunk(session_id: str, user_id: str, idx: int) -> None:
    """Background entry point called after each chunk upload.

    Respects the user's auto_transcribe pref, the LIVE_SERVER_TRANSCRIBE env
    switch and the `transcribe_chunk` rate limit. Never raises."""
    try:
        if not live_transcription_enabled():
            return

        from app.routers.preferences import get_user_preferences, resolve_api_key

        prefs = await get_user_preferences(user_id)
        if not prefs.auto_transcribe:
            return

        from app.services import rate_limit

        allowed, _ = rate_limit.check(user_id, "transcribe_chunk")
        if not allowed:
            print(f"[LIVE] rate-limited, skipping {session_id}/{idx}")
            return

        groq_key = await resolve_api_key(user_id, "groq")
        if not groq_key:
            print(f"[LIVE] no groq key for {user_id}, skipping {session_id}/{idx}")
            return

        await transcribe_and_store(session_id, user_id, idx, groq_key)
    except Exception as e:
        print(f"[LIVE] background transcribe failed {session_id}/{idx}: {e}")
