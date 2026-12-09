import httpx
from app.config import GROQ_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_KEY

HEADERS = {
    "apikey": SUPABASE_SERVICE_KEY,
    "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
    "Content-Type": "application/json",
    "Prefer": "return=representation",
    "Accept-Profile": "app_nomad",
    "Content-Profile": "app_nomad",
}
BASE_URL = f"{SUPABASE_URL}/rest/v1"


GROQ_SIZE_LIMIT = 25 * 1024 * 1024  # 25 MB


class GroqFileTooLargeError(Exception):
    """Raised when audio file exceeds Groq's 25 MB limit."""
    def __init__(self, size: int):
        self.size = size
        super().__init__(f"Audio file {size / 1024 / 1024:.1f} MB exceeds Groq 25 MB limit")


class GroqService:

    def __init__(self):
        self.api_key = GROQ_API_KEY
        self.api_url = "https://api.groq.com/openai/v1/audio/transcriptions"

    # Map extensions to MIME types for Groq API
    MIME_MAP = {
        ".mp3": ("audio.mp3", "audio/mpeg"),
        ".wav": ("audio.wav", "audio/wav"),
        ".m4a": ("audio.m4a", "audio/mp4"),
        ".ogg": ("audio.ogg", "audio/ogg"),
        ".webm": ("audio.webm", "audio/webm"),
        ".flac": ("audio.flac", "audio/flac"),
    }

    async def transcribe_chunk(self, audio_data: bytes, engine: str = "groq-turbo", api_key: str | None = None) -> dict:
        """Transcribe raw audio bytes without storing to DB. For chunk-by-chunk LIVE mode."""
        key = api_key or self.api_key
        if not key:
            raise ValueError("GROQ_API_KEY is not configured")
        # Validate WebM header (EBML magic bytes 1A 45 DF A3)
        if len(audio_data) < 4 or audio_data[:4] != b'\x1a\x45\xdf\xa3':
            print(f"[GROQ] Chunk rejected: invalid WebM header ({len(audio_data)}B)")
            return {"text": "", "duration": 0, "segments": []}
        # Skip chunks too small to contain real audio (< 2KB typically silence)
        if len(audio_data) < 2048:
            print(f"[GROQ] Chunk skipped: too small ({len(audio_data)}B)")
            return {"text": "", "duration": 0, "segments": []}
        return await self._call_groq_api(audio_data, engine, "audio.webm", key)

    async def transcribe_bytes(self, audio_data: bytes, mime_type: str = "audio/webm", api_key: str | None = None) -> dict:
        """Transcribe pre-normalized audio bytes with an explicit MIME type.

        Used by the LIVE path after `live_service` has prepared the audio
        (WebM for APK chunks, WAV for extracted PWA slices). No WebM header
        validation here — the caller already decided the shape."""
        key = api_key or self.api_key
        if not key:
            raise ValueError("GROQ_API_KEY is not configured")
        if len(audio_data) < 44:
            print(f"[GROQ] Chunk skipped: too small ({len(audio_data)}B)")
            return {"text": "", "duration": 0, "segments": []}
        fname = "audio.wav" if "wav" in mime_type else "audio.webm"
        return await self._call_groq_api(audio_data, "groq-turbo", fname, key)

    async def transcribe(self, session_id: str, audio_url: str, engine: str = "groq-turbo", api_key: str | None = None) -> dict:
        key = api_key or self.api_key
        if not key:
            raise ValueError("GROQ_API_KEY is not configured")

        audio_data = await self._download_audio(audio_url)
        if len(audio_data) > GROQ_SIZE_LIMIT:
            raise GroqFileTooLargeError(len(audio_data))
        result = await self._call_groq_api(audio_data, engine, audio_url, key)
        await self._store_transcript(session_id, result, engine)
        return result

    async def _download_audio(self, audio_url: str) -> bytes:
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.get(audio_url)
            response.raise_for_status()
            return response.content

    def _detect_mime(self, audio_url: str) -> tuple[str, str]:
        """Detect filename and MIME type from URL."""
        url_path = audio_url.split("?")[0].lower()
        for ext, (fname, mime) in self.MIME_MAP.items():
            if url_path.endswith(ext):
                return fname, mime
        return "audio.mp3", "audio/mpeg"  # default fallback

    async def _call_groq_api(self, audio_data: bytes, engine: str, audio_url: str = "", api_key: str | None = None) -> dict:
        model = "whisper-large-v3-turbo" if engine == "groq-turbo" else "whisper-large-v3"

        fname, mime = self._detect_mime(audio_url)
        headers = {"Authorization": f"Bearer {api_key or self.api_key}"}
        files = {"file": (fname, audio_data, mime)}
        data = {
            "model": model,
            "response_format": "verbose_json",
            "temperature": 0.0,
            "language": "fr",
        }

        async with httpx.AsyncClient(timeout=600.0) as client:
            response = await client.post(
                self.api_url, headers=headers, files=files, data=data
            )
            response.raise_for_status()
            return response.json()

    async def _store_transcript(self, session_id: str, result: dict, engine: str = "groq-turbo") -> None:
        transcript_text = result.get("text", "")
        segments = result.get("segments", [])
        word_count = len(transcript_text.split()) if transcript_text else 0

        update_data = {
            "transcript": transcript_text,
            "transcript_segments": segments,
            "transcript_words": word_count,
            "engine_used": engine,
            "status": "transcribed",
            "error_message": None,
        }

        # Groq verbose_json includes duration
        duration = result.get("duration")
        if duration:
            update_data["duration_seconds"] = int(duration)

        async with httpx.AsyncClient() as client:
            resp = await client.patch(
                f"{BASE_URL}/sessions?id=eq.{session_id}",
                headers=HEADERS,
                json=update_data,
            )
            if resp.status_code not in (200, 204):
                raise Exception(f"Failed to update session {session_id}: {resp.text}")
