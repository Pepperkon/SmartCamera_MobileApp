import io

import httpx
import pytest
import respx
from database import PushToken, User
from PIL import Image
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession
from tests.conftest import FakeArqPool

MODEL_ENCODE_URL = "http://test-model:8001/encode"


def _make_jpeg_bytes(width: int = 200, height: int = 200) -> bytes:
    """Generate a valid in-memory JPEG image."""
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(120, 150, 180)).save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("POST", "/recognize"),
        ("GET", "/faces/templates"),
        ("POST", "/internal/broadcast"),
    ],
)
@pytest.mark.parametrize("bad_headers", [{}, {"X-Internal-Token": "wrong-token"}])
async def test_internal_endpoints_reject_unauthorized(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    bad_headers: dict[str, str],
) -> None:
    kwargs: dict = {"headers": bad_headers}
    if url == "/recognize":
        kwargs["files"] = {"file": ("test.jpg", _make_jpeg_bytes(), "image/jpeg")}
    elif url == "/internal/broadcast":
        kwargs["json"] = {"type": "ping"}

    response = await client.request(method, url, **kwargs)
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_recognize_accepts_valid_token_and_enqueues_job(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
    fake_arq: FakeArqPool,
) -> None:
    response = await client.post(
        "/recognize",
        headers=auth_headers,
        files={"file": ("frame.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "success"}
    assert len(fake_arq.jobs) == 1
    assert fake_arq.jobs[0][0] == "process_image_worker"


@pytest.mark.asyncio
async def test_oversized_file_returns_413(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
) -> None:
    oversized_payload = b"x" * (10 * 1024 * 1024 + 1)

    res_recognize = await client.post(
        "/recognize",
        headers=auth_headers,
        files={"file": ("big.jpg", oversized_payload, "image/jpeg")},
    )
    assert res_recognize.status_code == 413

    res_user = await client.post(
        "/users",
        data={"name": "Alice"},
        files={"file": ("big.jpg", oversized_payload, "image/jpeg")},
    )
    assert res_user.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("mime_type", ["text/plain", "image/gif", "application/octet-stream"])
async def test_invalid_mime_type_returns_415(
    client: httpx.AsyncClient,
    mime_type: str,
) -> None:
    response = await client.post(
        "/users",
        data={"name": "Alice"},
        files={"file": ("avatar.bin", _make_jpeg_bytes(), mime_type)},
    )
    assert response.status_code == 415


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_bytes",
    [
        b"corrupted-not-an-image",
        _make_jpeg_bytes(width=100, height=100),  # Below MIN_IMAGE_DIMENSION (160px)
        _make_jpeg_bytes(width=4200, height=200),  # Above MAX_IMAGE_DIMENSION (4096px)
    ],
)
async def test_invalid_image_content_or_dimensions_returns_422(
    client: httpx.AsyncClient,
    bad_bytes: bytes,
) -> None:
    response = await client.post(
        "/users",
        data={"name": "Alice"},
        files={"file": ("invalid.jpg", bad_bytes, "image/jpeg")},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@respx.mock
async def test_create_user_face_count_validation_returns_422(
    client: httpx.AsyncClient,
) -> None:
    # 0 faces detected -> 422 NO_FACE
    respx.post(MODEL_ENCODE_URL).mock(return_value=httpx.Response(200, json={"encodings": []}))
    res_no_face = await client.post(
        "/users",
        data={"name": "Empty"},
        files={"file": ("face.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_no_face.status_code == 422
    assert res_no_face.json()["detail"] == "NO_FACE"

    # >1 faces detected -> 422 MULTIPLE_FACES
    respx.post(MODEL_ENCODE_URL).mock(
        return_value=httpx.Response(200, json={"encodings": [[0.1] * 128, [0.2] * 128]})
    )
    res_multi = await client.post(
        "/users",
        data={"name": "Crowd"},
        files={"file": ("crowd.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_multi.status_code == 422
    assert res_multi.json()["detail"] == "MULTIPLE_FACES"


@pytest.mark.asyncio
@respx.mock
async def test_add_user_image_validation_and_missing_user(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    user = User(name="Bob", is_temporary=False)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    respx.post(MODEL_ENCODE_URL).mock(return_value=httpx.Response(200, json={"encodings": []}))
    res_no_face = await client.post(
        f"/users/{user.id}/images",
        files={"file": ("face.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_no_face.status_code == 422
    assert res_no_face.json()["detail"] == "NO_FACE"

    # Valid single face encoding, but nonexistent user ID -> 404
    respx.post(MODEL_ENCODE_URL).mock(
        return_value=httpx.Response(200, json={"encodings": [[0.1] * 128]})
    )
    res_not_found = await client.post(
        "/users/999999/images",
        files={"file": ("face.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_not_found.status_code == 404


@pytest.mark.asyncio
@respx.mock
async def test_model_unavailable_returns_503(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    user = User(name="Charlie", is_temporary=False)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    respx.post(MODEL_ENCODE_URL).mock(side_effect=httpx.ConnectError("Model unreachable"))

    res_create = await client.post(
        "/users",
        data={"name": "Charlie"},
        files={"file": ("face.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_create.status_code == 503

    res_add_img = await client.post(
        f"/users/{user.id}/images",
        files={"file": ("face.jpg", _make_jpeg_bytes(), "image/jpeg")},
    )
    assert res_add_img.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_token",
    [
        "",
        "not-an-expo-token",
        "ExponentPushToken[]",
        "ExponentPushToken[token with spaces]",
        "FCMToken[abc123]",
    ],
)
async def test_push_token_rejects_invalid_format(
    client: httpx.AsyncClient,
    invalid_token: str,
) -> None:
    response = await client.post(
        "/push-tokens",
        json={"token": invalid_token, "platform": "android"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_push_token_registers_and_updates_without_duplicates(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    token = "ExponentPushToken[test-device-123]"

    res1 = await client.post("/push-tokens", json={"token": token, "platform": "android"})
    assert res1.status_code == 200
    assert res1.json() == {"status": "registered"}

    # Re-registering the same token updates platform in place
    res2 = await client.post("/push-tokens", json={"token": token, "platform": "ios"})
    assert res2.status_code == 200

    rows = (await db_session.exec(select(PushToken))).all()
    assert len(rows) == 1
    assert rows[0].token == token
    assert rows[0].platform == "ios"
