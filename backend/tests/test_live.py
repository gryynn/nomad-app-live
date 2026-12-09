"""LIVE server tests: storage-backed chunk transcription, PWA slice extraction,
hallucination filtering, ownership, and the /api/live read endpoints."""
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid

import pytest

TEST_DIR = tempfile.mkdtemp(prefix="nomad_live_")
os.environ["STORAGE_DRIVER"] = "local"
os.environ["STORAGE_LOCAL_PATH"] = TEST_DIR
os.environ["LIVE_SERVER_TRANSCRIBE"] = "on"

from fastapi.testclient import TestClient
from app.main import app
from app.auth import get_current_user
from app.services.storage.factory import reset_storage_backend_for_tests, get_storage_backend
from app.services import live_service

USER_ID = "00000000-0000-0000-0000-00000000beef"
OTHER_USER = "00000000-0000-0000-0000-00000000cafe"

WEBM_MAGIC = b"\x1a\x45\xdf\xa3"


def _fake_webm_chunk(nbytes: int = 4096) -> bytes:
    """A minimal standalone WebM-looking chunk (header + padding)."""
    return WEBM_MAGIC + b"\x00" * nbytes


def _make_webm(seconds: float = 6.0) -> bytes:
    """Generate a real WebM/Opus tone and return its bytes."""
    d = tempfile.mkdtemp(prefix="nomad_webm_")
    out = os.path.join(d, "tone.webm")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}",
         "-c:a", "libopus", "-b:a", "32k", out],
        check=True, capture_output=True,
    )
    with open(out, "rb") as f:
        return f.read()


@pytest.fixture
def backend(monkeypatch):
    monkeypatch.setenv("STORAGE_DRIVER", "local")
    monkeypatch.setenv("STORAGE_LOCAL_PATH", TEST_DIR)
    reset_storage_backend_for_tests()
    yield get_storage_backend()
    reset_storage_backend_for_tests()


async def _upload_chunk(backend, sid, idx, data):
    await backend.upload(live_service.chunk_key(sid, idx), data, "audio/webm")


async def _write_live_state(backend, sid, owner, text="", idx=0, now=None):
    now = now or time.time()
    await backend.upload(live_service.owner_key(sid), owner.encode("utf-8"), "text/plain")
    await backend.upload(
        live_service.state_key(sid),
        json.dumps({"started_at": now, "last_chunk_at": now}).encode("utf-8"),
        "application/json",
    )
    if text:
        seg = {"idx": idx, "text": text, "started_at_s": float(idx * 30), "created_at": now}
        await backend.upload(
            live_service.seg_key(sid, idx),
            json.dumps(seg, ensure_ascii=False).encode("utf-8"),
            "application/json",
        )


# ─── pipeline (no HTTP) ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_apk_chunk_stores_segment(backend, monkeypatch):
    sid = str(uuid.uuid4())
    await _upload_chunk(backend, sid, 0, _fake_webm_chunk())

    async def fake_groq(audio, mime, key):
        assert mime == "audio/webm"
        return {"text": "Bonjour le monde", "duration": 3.0, "segments": []}

    monkeypatch.setattr(live_service, "_groq_transcribe", fake_groq)

    ok = await live_service.transcribe_and_store(sid, USER_ID, 0, "KEY")
    assert ok is True

    segs = await live_service.list_segments(backend, sid)
    assert len(segs) == 1
    assert segs[0]["idx"] == 0
    assert segs[0]["text"] == "Bonjour le monde"
    assert await live_service.build_live_transcript(backend, sid) == "Bonjour le monde"


@pytest.mark.asyncio
async def test_pwa_slice_extracts_wav(backend):
    sid = str(uuid.uuid4())
    full = _make_webm(6.0)
    off = 2000  # far past the EBML header → chunk 1 has no container header
    assert full[:4] == WEBM_MAGIC
    assert full[off:off + 4] != WEBM_MAGIC
    await _upload_chunk(backend, sid, 0, full[:off])
    await _upload_chunk(backend, sid, 1, full[off:])

    audio, mime, started_at = await live_service.prepare_chunk_audio(backend, sid, 1)
    assert mime == "audio/wav"
    assert audio[:4] == b"RIFF"
    assert len(audio) > 44


@pytest.mark.asyncio
async def test_hallucination_filtered(backend, monkeypatch):
    sid = str(uuid.uuid4())
    await _upload_chunk(backend, sid, 0, _fake_webm_chunk())

    async def fake_groq(audio, mime, key):
        return {"text": "Merci d'avoir regardé", "duration": 0, "segments": []}

    monkeypatch.setattr(live_service, "_groq_transcribe", fake_groq)
    ok = await live_service.transcribe_and_store(sid, USER_ID, 0, "KEY")
    assert ok is False
    assert await live_service.list_segments(backend, sid) == []


@pytest.mark.asyncio
async def test_groq_failure_never_raises(backend, monkeypatch):
    sid = str(uuid.uuid4())
    await _upload_chunk(backend, sid, 0, _fake_webm_chunk())

    async def boom(audio, mime, key):
        raise RuntimeError("groq down")

    monkeypatch.setattr(live_service, "_groq_transcribe", boom)
    ok = await live_service.transcribe_and_store(sid, USER_ID, 0, "KEY")
    assert ok is False
    assert await live_service.list_segments(backend, sid) == []


@pytest.mark.asyncio
async def test_hallucination_normalization(backend):
    assert live_service.is_hallucination("Sous-titrage Societe Radio-Canada") is True
    assert live_service.is_hallucination("SOUS-TITRAGE societe radio-canada") is True
    assert live_service.is_hallucination("Sous-titrage Soci\u00e9t\u00e9 Radio-Canada") is True
    assert live_service.is_hallucination("Un vrai contenu utile") is False


# ─── HTTP endpoints ────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch, backend):
    monkeypatch.setenv("STORAGE_DRIVER", "local")
    monkeypatch.setenv("STORAGE_LOCAL_PATH", TEST_DIR)
    reset_storage_backend_for_tests()

    async def _no_quota(user_id, additional_bytes=0):
        return None

    from app.routers import upload as upload_router
    monkeypatch.setattr(upload_router, "_enforce_quota", _no_quota)
    app.dependency_overrides[get_current_user] = lambda: {"id": USER_ID, "email": "x@y.z"}
    c = TestClient(app)
    yield c
    app.dependency_overrides.pop(get_current_user, None)
    reset_storage_backend_for_tests()


def _patch_live_background(monkeypatch, auto=True, groq_key="TEST_GROQ_KEY"):
    from app.routers import preferences as prefs_mod

    async def _prefs(user_id):
        return prefs_mod.Preferences(auto_transcribe=auto, api_keys={"groq": groq_key})

    async def _resolve(user_id, vendor):
        return groq_key

    monkeypatch.setattr(prefs_mod, "get_user_preferences", _prefs)
    monkeypatch.setattr(prefs_mod, "resolve_api_key", _resolve)


def test_upload_chunk_200_even_when_groq_fails(client, monkeypatch):
    _patch_live_background(monkeypatch)

    async def boom(audio, mime, key):
        raise RuntimeError("groq down")

    monkeypatch.setattr(live_service, "_groq_transcribe", boom)

    sid = str(uuid.uuid4())
    resp = client.post(
        f"/api/upload/chunk/{sid}/0",
        files={"file": ("chunk", _fake_webm_chunk(), "audio/webm")},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_live_current_and_session(client, monkeypatch, backend):
    sid = str(uuid.uuid4())
    # write live state directly via storage
    import asyncio

    async def _setup():
        await _write_live_state(backend, sid, USER_ID, text="Bonjour à tous", idx=0)

    asyncio.get_event_loop().run_until_complete(_setup())

    resp = client.get("/api/live/current")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session_id"] == sid
    assert body["segments_count"] == 1
    assert "Bonjour" in body["transcript"]

    resp2 = client.get(f"/api/live/{sid}")
    assert resp2.status_code == 200, resp2.text
    body2 = resp2.json()
    assert body2["recording"] is True
    assert body2["segments"][0]["text"] == "Bonjour à tous"
    assert "Bonjour" in body2["transcript"]


def test_live_other_user_404(client, monkeypatch, backend):
    sid = str(uuid.uuid4())
    import asyncio

    async def _setup():
        await _write_live_state(backend, sid, OTHER_USER, text="secret")

    asyncio.get_event_loop().run_until_complete(_setup())

    resp = client.get(f"/api/live/{sid}")
    assert resp.status_code == 404


def test_live_unknown_session_returns_empty(client):
    resp = client.get(f"/api/live/{uuid.uuid4()}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recording"] is False
    assert body["transcript"] == ""


def test_transcribe_chunk_reads_storage_backend(client, monkeypatch, backend):
    sid = str(uuid.uuid4())
    import asyncio

    async def _setup():
        await _upload_chunk(backend, sid, 0, _fake_webm_chunk())

    asyncio.get_event_loop().run_until_complete(_setup())

    async def fake_groq(audio, mime, key):
        return {"text": "Lue depuis le storage", "duration": 3.0, "segments": []}

    async def _resolve(user_id, vendor):
        return "TEST_GROQ_KEY"

    from app.routers import transcribe as tr_mod
    monkeypatch.setattr(tr_mod, "resolve_api_key", _resolve)
    monkeypatch.setattr(live_service, "_groq_transcribe", fake_groq)

    resp = client.post(f"/api/transcribe/chunk/{sid}/0")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text"] == "Lue depuis le storage"
    assert body["seq"] == 0


def teardown_module():
    shutil.rmtree(TEST_DIR, ignore_errors=True)
