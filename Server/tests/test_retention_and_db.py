import asyncio
import contextlib
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import main
import pytest
import respx
from database import Alert, FaceTemplate, User, async_session_maker, engine
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

MODEL_SYNC_URL = "http://test-model:8001/sync"


@pytest.mark.asyncio
@respx.mock
async def test_cleanup_alerts_removes_expired_records_and_files(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sync_route = respx.post(MODEL_SYNC_URL).mock(
        return_value=httpx.Response(200, json={"status": "synced"})
    )

    old_dt = datetime.now() - timedelta(days=45)
    recent_dt = datetime.now() - timedelta(days=1)

    old_file = Path("data/images/captured/old_frame.jpg")
    recent_file = Path("data/images/captured/recent_frame.jpg")
    old_file.write_bytes(b"old-image")
    recent_file.write_bytes(b"recent-image")

    orphan_stranger = User(name="Stranger_1", is_temporary=True, is_trusted=False)
    db_session.add(orphan_stranger)
    await db_session.commit()
    await db_session.refresh(orphan_stranger)
    assert orphan_stranger.id is not None
    stranger_id = orphan_stranger.id

    old_alert = Alert(
        title="Unknown: Stranger_1",
        image="old_frame.jpg",
        time="10:00:00",
        date=old_dt.strftime("%d.%m.%Y"),
        created_at=old_dt,
        recognised_user_id=stranger_id,
    )
    recent_alert = Alert(
        title="Recognized: Jan",
        image="recent_frame.jpg",
        time="11:00:00",
        date=recent_dt.strftime("%d.%m.%Y"),
        created_at=recent_dt,
    )
    db_session.add_all([old_alert, recent_alert])
    await db_session.commit()
    await db_session.refresh(old_alert)
    await db_session.refresh(recent_alert)

    old_id = old_alert.id
    recent_id = recent_alert.id

    # Allow one full cleanup iteration regardless of whether sleep is at loop start or end
    sleep_calls = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)

    with contextlib.suppress(asyncio.CancelledError):
        await main.cleanup_alerts(interval_seconds=3600, max_age_hours=24 * 30)

    db_session.expire_all()

    assert await db_session.get(Alert, old_id) is None
    assert not old_file.exists()
    assert await db_session.get(User, stranger_id) is None
    assert sync_route.call_count == 1
    assert await db_session.get(Alert, recent_id) is not None
    assert recent_file.exists()


@pytest.mark.asyncio
async def test_sqlite_foreign_keys_and_pragmas_enforced(
    db_session: AsyncSession,
) -> None:
    async with engine.connect() as conn:
        fk_enabled = (await conn.execute(text("PRAGMA foreign_keys;"))).scalar_one()
        busy_timeout = (await conn.execute(text("PRAGMA busy_timeout;"))).scalar_one()
        assert fk_enabled == 1
        assert busy_timeout == 5000

    orphan_template = FaceTemplate(
        user_id=999999,
        filepath="nonexistent.jpg",
        embedding=[0.1] * 128,
    )
    db_session.add(orphan_template)

    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


@pytest.mark.asyncio
@respx.mock
async def test_delete_user_cascades_templates_files_and_syncs_model(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    sync_route = respx.post(MODEL_SYNC_URL).mock(
        return_value=httpx.Response(200, json={"status": "synced"})
    )

    user = User(name="Marek", is_temporary=False, is_trusted=True)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    assert user.id is not None
    user_id = user.id

    user_dir = Path(f"data/images/users/{user_id}")
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "avatar.jpg").write_bytes(b"fake-avatar")

    template = FaceTemplate(
        user_id=user_id,
        filepath="avatar.jpg",
        embedding=[0.2] * 128,
    )
    db_session.add(template)
    await db_session.commit()

    response = await client.delete(f"/users/{user_id}")
    assert response.status_code == 200
    assert sync_route.call_count == 1

    db_session.expire_all()
    assert await db_session.get(User, user_id) is None
    remaining_templates = (
        await db_session.exec(select(FaceTemplate).where(FaceTemplate.user_id == user_id))
    ).all()
    assert len(remaining_templates) == 0
    assert not user_dir.exists()


@pytest.mark.asyncio
async def test_concurrent_sqlite_reads_and_writes_under_wal(
    client: httpx.AsyncClient,
) -> None:
    async def write_alert(idx: int) -> None:
        async with async_session_maker() as session:
            session.add(
                Alert(
                    title=f"Unknown: Stranger_{idx}",
                    image=f"frame_{idx}.jpg",
                    time="12:00:00",
                    date="01.12.2026",
                )
            )
            await session.commit()

    async def read_alerts() -> int:
        res = await client.get("/alerts")
        return res.status_code

    tasks = [write_alert(i) for i in range(10)] + [read_alerts() for _ in range(10)]
    results = await asyncio.gather(*tasks)

    read_statuses = [r for r in results if isinstance(r, int)]
    assert all(code == 200 for code in read_statuses)
