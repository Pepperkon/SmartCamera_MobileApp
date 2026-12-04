import io
import math
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx
from database import Alert, FaceTemplate, User
from fakeredis import FakeAsyncRedis
from PIL import Image
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from worker import MAX_STRANGER_TEMPLATES, process_image_worker

MODEL_IDENTIFY_URL = "http://test-model:8001/identify"
MODEL_SYNC_URL = "http://test-model:8001/sync"


def _save_captured_jpeg(width: int = 300, height: int = 300) -> str:
    """Write a synthetic JPEG into data/images/captured and return its filename."""
    filename = f"{uuid.uuid4()}.jpg"
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(90, 130, 170)).save(buf, format="JPEG")
    Path(f"data/images/captured/{filename}").write_bytes(buf.getvalue())
    return filename


def _unit_vector_with_cosine(similarity: float) -> list[float]:
    """Create a 128D unit vector with an exact cosine similarity to [1, 0, ...]."""
    return [similarity, math.sqrt(max(0.0, 1.0 - similarity**2))] + [0.0] * 126


@pytest_asyncio.fixture
async def worker_ctx(isolate_state: FakeAsyncRedis) -> AsyncGenerator[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=10.0) as http_client:
        yield {
            "client": http_client,
            "model_url": "http://test-model:8001",
            "server_url": "http://test-server:8000",
            "redis": isolate_state,
        }


@pytest.mark.asyncio
@respx.mock
async def test_cooldown_deduplicates_repeated_detections(
    worker_ctx: dict[str, Any],
    db_session: AsyncSession,
    isolate_state: FakeAsyncRedis,
) -> None:
    user = User(name="Alice", is_temporary=False)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    assert user.id is not None

    broadcast_route = respx.post(path="/internal/broadcast").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx.post(MODEL_IDENTIFY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "user_id": user.id,
                        "is_high_quality": True,
                        "location": [40, 200, 200, 40],
                        "encoding": _unit_vector_with_cosine(1.0),
                        "confidence": 0.91,
                        "det_confidence": 0.95,
                    }
                ]
            },
        )
    )

    # Send 4 frames of the same person back-to-back
    for _ in range(4):
        fname = _save_captured_jpeg()
        await process_image_worker(worker_ctx, fname)

    alerts = (await db_session.exec(select(Alert))).all()
    assert len(alerts) == 1
    assert alerts[0].title == "Recognized: Alice"
    assert broadcast_route.call_count == 1

    ttl = await isolate_state.ttl(f"cooldown:user:{user.id}")
    assert 0 < ttl <= 300


@pytest.mark.asyncio
@respx.mock
async def test_low_confidence_unknown_does_not_create_stranger(
    worker_ctx: dict[str, Any],
    db_session: AsyncSession,
) -> None:
    # Model filters out faces below NEW_STRANGER_MIN_DET_CONF (0.78) -> empty results
    respx.post(MODEL_IDENTIFY_URL).mock(return_value=httpx.Response(200, json={"results": []}))

    fname = _save_captured_jpeg()
    captured_path = Path(f"data/images/captured/{fname}")
    assert captured_path.exists()

    await process_image_worker(worker_ctx, fname)

    assert not captured_path.exists()
    assert len((await db_session.exec(select(User))).all()) == 0
    assert len((await db_session.exec(select(Alert))).all()) == 0


@pytest.mark.asyncio
@respx.mock
async def test_temporary_stranger_creation_and_max_templates_limit(
    worker_ctx: dict[str, Any],
    db_session: AsyncSession,
    isolate_state: FakeAsyncRedis,
) -> None:
    respx.post(path="/internal/broadcast").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    sync_route = respx.post(MODEL_SYNC_URL).mock(
        return_value=httpx.Response(200, json={"status": "synced"})
    )

    # 1. First appearance -> unknown face creates Stranger_<id> and 1st template
    respx.post(MODEL_IDENTIFY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "user_id": None,
                        "is_high_quality": True,
                        "location": [30, 180, 180, 30],
                        "encoding": _unit_vector_with_cosine(1.0),
                        "confidence": 0.0,
                        "det_confidence": 0.88,
                    }
                ]
            },
        )
    )
    await process_image_worker(worker_ctx, _save_captured_jpeg())

    users = (await db_session.exec(select(User))).all()
    assert len(users) == 1
    stranger = users[0]
    assert stranger.id is not None
    assert stranger.is_temporary is True
    assert stranger.name == f"Stranger_{stranger.id}"

    # 2. Subsequent appearances after cooldown expires -> capped at MAX_STRANGER_TEMPLATES (2)
    respx.post(MODEL_IDENTIFY_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    {
                        "user_id": stranger.id,
                        "is_high_quality": True,
                        "location": [30, 180, 180, 30],
                        "encoding": _unit_vector_with_cosine(0.98),
                        "confidence": 0.85,
                        "det_confidence": 0.90,
                    }
                ]
            },
        )
    )

    for _ in range(3):
        await isolate_state.delete(f"cooldown:user:{stranger.id}")
        await process_image_worker(worker_ctx, _save_captured_jpeg())

    templates = (
        await db_session.exec(select(FaceTemplate).where(FaceTemplate.user_id == stranger.id))
    ).all()
    assert len(templates) == MAX_STRANGER_TEMPLATES
    assert sync_route.call_count == MAX_STRANGER_TEMPLATES

    alerts = (await db_session.exec(select(Alert).order_by(Alert.id))).all()
    assert len(alerts) == 4
    assert alerts[0].confidence == -1.0  # First appearance marker


@pytest.mark.asyncio
@respx.mock
async def test_trust_upgrade_updates_alerts_and_triggers_model_sync(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    sync_route = respx.post(MODEL_SYNC_URL).mock(
        return_value=httpx.Response(200, json={"status": "synced"})
    )

    stranger = User(name="Stranger_1", is_temporary=True, is_trusted=False)
    db_session.add(stranger)
    await db_session.commit()
    await db_session.refresh(stranger)
    assert stranger.id is not None

    alert = Alert(
        title="Unknown: Stranger_1",
        image="frame.jpg",
        time="12:00:00",
        date="01.12.2026",
        recognised_user_id=stranger.id,
        embedding=_unit_vector_with_cosine(1.0),
    )
    db_session.add(alert)
    await db_session.commit()

    response = await client.patch(f"/users/{stranger.id}/trust", params={"is_trusted": True})
    assert response.status_code == 200
    assert response.json()["is_trusted"] is True
    assert response.json()["is_temporary"] is False
    assert sync_route.call_count == 1

    await db_session.refresh(alert)
    assert alert.title == "Recognized: Stranger_1"


@pytest.mark.asyncio
@respx.mock
async def test_suggested_matches_and_user_merge_flow(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    isolate_state: FakeAsyncRedis,
) -> None:
    sync_route = respx.post(MODEL_SYNC_URL).mock(
        return_value=httpx.Response(200, json={"status": "synced"})
    )

    # Permanent user with reference vector [1.0, 0.0, ...]
    perm_user = User(name="Jan", is_temporary=False, is_trusted=True)
    db_session.add(perm_user)
    await db_session.commit()
    await db_session.refresh(perm_user)
    assert perm_user.id is not None

    perm_tpl = FaceTemplate(
        user_id=perm_user.id,
        filepath="jan_ref.jpg",
        embedding=_unit_vector_with_cosine(1.0),
    )
    db_session.add(perm_tpl)

    # Temporary user with template file on disk and active cooldown
    temp_user = User(name="Stranger_99", is_temporary=True, is_trusted=False)
    db_session.add(temp_user)
    await db_session.commit()
    await db_session.refresh(temp_user)
    assert temp_user.id is not None

    src_dir = Path(f"data/images/users/{temp_user.id}")
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "temp_crop.jpg").write_bytes(b"fake-crop")

    temp_tpl = FaceTemplate(
        user_id=temp_user.id,
        filepath="temp_crop.jpg",
        embedding=_unit_vector_with_cosine(0.27),
    )
    db_session.add(temp_tpl)

    # Alert with similarity 0.27 in [0.22, 0.33) and det_confidence >= 0.78 -> suggested_match
    alert_match = Alert(
        title="Unknown: Stranger_99",
        image="a1.jpg",
        time="12:01:00",
        date="01.12.2026",
        recognised_user_id=temp_user.id,
        embedding=_unit_vector_with_cosine(0.27),
        confidence=-1.0,
        detection_confidence=0.85,
    )
    # Alert with similarity 0.15 (< 0.22) -> no suggested_match
    alert_no_match = Alert(
        title="Unknown: Stranger_99",
        image="a2.jpg",
        time="12:02:00",
        date="01.12.2026",
        recognised_user_id=temp_user.id,
        embedding=_unit_vector_with_cosine(0.15),
        confidence=60.0,
        detection_confidence=0.85,
    )
    db_session.add_all([alert_match, alert_no_match])
    await db_session.commit()
    await db_session.refresh(alert_match)
    await db_session.refresh(alert_no_match)

    temp_user_id = temp_user.id
    perm_user_id = perm_user.id
    alert_match_id = alert_match.id
    alert_no_match_id = alert_no_match.id

    await isolate_state.set(f"cooldown:user:{temp_user_id}", "active", ex=300)

    # Verify suggested_match in GET /alerts
    alerts_res = await client.get("/alerts")
    assert alerts_res.status_code == 200
    by_id = {item["id"]: item for item in alerts_res.json()}

    assert by_id[alert_match_id]["confidence"] is None  # Normalized from -1.0
    suggestion = by_id[alert_match_id]["suggested_match"]
    assert suggestion is not None
    assert suggestion["user_id"] == perm_user_id
    assert suggestion["name"] == "Jan"
    assert suggestion["similarity"] == 0.27
    assert by_id[alert_no_match_id]["suggested_match"] is None

    # Merge temporary user into permanent user
    merge_res = await client.post(
        "/users/merge",
        json={
            "source_user_id": temp_user_id,
            "target_user_id": perm_user_id,
            "include_templates": True,
        },
    )
    assert merge_res.status_code == 200
    merge_data = merge_res.json()
    assert merge_data["moved_alerts"] == 2
    assert merge_data["added_templates"] == 1
    assert merge_data["warnings"] == []

    # Expire cached objects in test session so DB deletions are fetched fresh
    db_session.expire_all()

    # Verify DB, filesystem, Redis cooldown, and model sync cleanup
    assert await db_session.get(User, temp_user_id) is None
    assert await isolate_state.exists(f"cooldown:user:{temp_user_id}") == 0
    assert not src_dir.exists()
    assert Path(f"data/images/users/{perm_user_id}/temp_crop.jpg").exists()
    assert sync_route.call_count == 1

    await db_session.refresh(alert_match)
    assert alert_match.recognised_user_id == perm_user_id
    assert alert_match.title == "Recognized: Jan"
