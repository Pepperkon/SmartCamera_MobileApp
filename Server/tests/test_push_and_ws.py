import httpx
import main
import pytest
import respx
from database import Alert, PushToken, User
from fastapi.testclient import TestClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"


def _get_ws_path() -> str:
    for route in main.app.routes:
        if getattr(route, "endpoint", None) is main.websocket_alerts_endpoint:
            return str(route.path)
    raise AssertionError("WebSocket alerts endpoint not registered")


def test_websocket_receives_internal_broadcast(
    client: httpx.AsyncClient,
    auth_headers: dict[str, str],
) -> None:
    tc = TestClient(main.app)
    ws_path = _get_ws_path()

    with tc.websocket_connect(ws_path) as ws:
        payload = {"type": "ping", "message": "hello"}
        response = tc.post("/internal/broadcast", headers=auth_headers, json=payload)
        assert response.status_code == 200
        assert ws.receive_json() == payload


@pytest.mark.asyncio
@respx.mock
async def test_push_notifications_muted_for_trusted_user(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    auth_headers: dict[str, str],
) -> None:
    trusted_user = User(name="Domownik", is_temporary=False, is_trusted=True)
    token = PushToken(token="ExponentPushToken[trusted-device-001]", platform="android")
    db_session.add_all([trusted_user, token])
    await db_session.commit()
    await db_session.refresh(trusted_user)
    assert trusted_user.id is not None

    alert = Alert(
        title="Recognized: Domownik",
        image="frame.jpg",
        time="12:00:00",
        date="01.12.2026",
        recognised_user_id=trusted_user.id,
        confidence=92.0,
    )
    db_session.add(alert)
    await db_session.commit()
    await db_session.refresh(alert)

    expo_route = respx.post(EXPO_PUSH_URL).mock(
        return_value=httpx.Response(200, json={"data": [{"status": "ok"}]})
    )

    response = await client.post(
        "/internal/broadcast",
        headers=auth_headers,
        json={
            "type": "new_alert",
            "alert": {
                "id": alert.id,
                "title": alert.title,
                "image": alert.image,
                "time": alert.time,
                "date": alert.date,
                "recognised_user_id": trusted_user.id,
                "recognised_user_is_trusted": True,
            },
        },
    )
    assert response.status_code == 200
    assert expo_route.call_count == 0


@pytest.mark.asyncio
@respx.mock
async def test_push_sent_for_untrusted_and_removes_unregistered_device(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    auth_headers: dict[str, str],
) -> None:
    stranger = User(name="Stranger_5", is_temporary=True, is_trusted=False)
    valid_token = PushToken(token="ExponentPushToken[active-device-001]", platform="android")
    dead_token = PushToken(token="ExponentPushToken[expired-device-002]", platform="ios")
    db_session.add_all([stranger, valid_token, dead_token])
    await db_session.commit()
    await db_session.refresh(stranger)
    assert stranger.id is not None

    alert = Alert(
        title="Unknown: Stranger_5",
        image="stranger.jpg",
        time="12:05:00",
        date="01.12.2026",
        recognised_user_id=stranger.id,
        confidence=-1.0,
    )
    db_session.add(alert)
    await db_session.commit()
    await db_session.refresh(alert)

    expo_route = respx.post(EXPO_PUSH_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"status": "ok", "id": "receipt-1"},
                    {
                        "status": "error",
                        "message": "Device not registered",
                        "details": {"error": "DeviceNotRegistered"},
                    },
                ]
            },
        )
    )

    response = await client.post(
        "/internal/broadcast",
        headers=auth_headers,
        json={
            "type": "new_alert",
            "alert": {
                "id": alert.id,
                "title": alert.title,
                "image": alert.image,
                "time": alert.time,
                "date": alert.date,
                "recognised_user_id": stranger.id,
                "recognised_user_is_trusted": False,
            },
        },
    )
    assert response.status_code == 200
    assert expo_route.call_count == 1

    db_session.expire_all()
    remaining_tokens = (await db_session.exec(select(PushToken))).all()
    assert len(remaining_tokens) == 1
    assert remaining_tokens[0].token == "ExponentPushToken[active-device-001]"
