"""SIMKL pull integration with an isolated database and no tracker writes."""
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")

from routers import simkl as router
from models.playback_progress import PlaybackProgress
from models.playback_session import PlaybackSession
from models.events import WatchEvent

MOVIE = dict(type="movie", movie={"ids": {"tmdb": "42"}},
             progress=36, paused_at="2025-03-01T13:00:00+01:00")


@pytest.mark.asyncio
async def test_playback_api():
    def handle(request):
        assert request.method == "GET"
        assert request.url.path == "/sync/playback"
        assert request.url.params["hide_watched"] == "true"
        assert request.headers["Authorization"] == "Bearer token"
        return httpx.Response(200, json=[MOVIE])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    with patch.object(httpx, "AsyncClient", return_value=client):
        assert await router.simkl_client.get_playbacks("key", "token") == [MOVIE]


@pytest.mark.asyncio
async def test_playback_merge():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        for table in (PlaybackProgress, PlaybackSession, WatchEvent):
            await conn.run_sync(table.__table__.create)
    movie = SimpleNamespace(id=12, runtime=100)
    episode = SimpleNamespace(id=13, runtime=None)
    async with async_sessionmaker(engine)() as db:
        with patch.object(router, "_get_or_create_movie_media", AsyncMock(return_value=movie)), \
             patch.object(router, "_get_or_create_show", AsyncMock(return_value=SimpleNamespace(id=7))), \
             patch.object(router, "_get_or_create_episode_media", AsyncMock(return_value=episode)) as resolve:
            async def merge(**kwargs):
                return await router._import_playback(db, 1, {**MOVIE, **kwargs}, None)

            assert await merge()
            assert not await merge()
            assert not await merge(paused_at="2025-02-20T00:00:00Z", progress=88)
            row = await db.scalar(select(PlaybackProgress))
            assert (row.progress_percent, row.progress_seconds) == (0.36, 2160)
            assert row.updated_at == datetime(2025, 3, 1, 12)
            for value in (0, 100, -1, None, "3", True, float("nan")):
                assert not await merge(progress=value)
            assert not await merge(paused_at="invalid")
            assert not await merge(movie={})
            assert not await db.scalar(select(WatchEvent.id))
            await db.execute(text("INSERT INTO watch_events (user_id, media_id, completed, watched_at, play_count, provisional) VALUES (1,12,1,'2025-03-02',1,0)"))
            assert not await merge(paused_at="2025-03-01T20:00:00Z")
            assert await merge(paused_at="2025-03-03T00:00:00Z", progress=15)
            await db.refresh(row)
            assert row.progress_seconds == 900
            db.add(PlaybackSession(user_id=1, media_id=12, session_key="test", source="plex",
                                   updated_at=datetime(2025, 3, 6)))
            await db.flush()
            assert not await merge(paused_at="2025-03-04T00:00:00Z")
            assert await merge(type="episode", show=MOVIE["movie"], episode={"season": 2, "number": 3})
            resolve.assert_awaited_once_with(db, 7, 42, 2, 3, None)
            ep = await db.scalar(select(PlaybackProgress).where(PlaybackProgress.media_id == 13))
            assert (ep.progress_percent, ep.progress_seconds) == (0.36, 0)
    await engine.dispose()
