"""LIVE read endpoints — what NOMAD hears right now, served from storage.

No DB tables: ownership and recency live under `live/<sid>/...` (see
`app.services.live_service`). These routes are read-only projections of that
state for the PWA and the MCP `live_transcript` tool.
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException, Query

from app.auth import get_current_user
from app.services.storage import get_storage_backend
from app.services import live_service

router = APIRouter(prefix="/live", tags=["live"])


@router.get("/current")
async def live_current(
    last_minutes: int | None = Query(None, ge=1),
    user=Depends(get_current_user),
):
    """The user's most recent in-progress recording (last chunk < 3 min)."""
    backend = get_storage_backend()
    sids = await live_service.list_live_session_ids(backend)

    now = time.time()
    best_sid: str | None = None
    best_last = 0.0

    for sid in sids:
        owner = await live_service.get_owner(backend, sid)
        if owner != user["id"]:
            continue
        state = await live_service.get_state(backend, sid)
        last = float(state.get("last_chunk_at") or 0.0)
        if now - last >= live_service.LIVE_WINDOW_S:
            continue
        if last > best_last:
            best_last = last
            best_sid = sid

    if best_sid is None:
        raise HTTPException(status_code=404, detail="No active live session")

    state = await live_service.get_state(backend, best_sid)
    segments = await live_service.list_segments(backend, best_sid)
    if last_minutes:
        cutoff = now - last_minutes * 60
        segments = [s for s in segments if float(s.get("created_at") or 0) >= cutoff]
    transcript = " ".join(s.get("text", "") for s in segments if s.get("text"))

    return {
        "session_id": best_sid,
        "started_at": state.get("started_at"),
        "last_chunk_at": state.get("last_chunk_at"),
        "segments_count": len(segments),
        "transcript": transcript,
    }


@router.get("/{sid}")
async def live_session(
    sid: str,
    since_idx: int = Query(0, ge=0),
    last_minutes: int | None = Query(None, ge=1),
    user=Depends(get_current_user),
):
    """Read the live state of one session. `recording` is true while chunks are
    still arriving. 404 if the session belongs to another user."""
    backend = get_storage_backend()

    owner = await live_service.get_owner(backend, sid)
    if owner is not None and owner != user["id"]:
        raise HTTPException(status_code=404, detail="Session not found")

    state = await live_service.get_state(backend, sid)
    segments = await live_service.list_segments(backend, sid)

    now = time.time()
    last = float(state.get("last_chunk_at") or 0.0)
    recording = last > 0 and (now - last) < live_service.LIVE_WINDOW_S

    # Already assembled and no live segments → not recording, empty transcript.
    if owner is None or not state:
        recording = False
        segments = []

    if since_idx:
        segments = [s for s in segments if s.get("idx", 0) >= since_idx]
    if last_minutes:
        cutoff = now - last_minutes * 60
        segments = [s for s in segments if float(s.get("created_at") or 0) >= cutoff]

    transcript = " ".join(s.get("text", "") for s in segments if s.get("text"))

    return {
        "session_id": sid,
        "recording": recording,
        "segments": segments,
        "transcript": transcript,
    }
