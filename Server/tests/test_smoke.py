import httpx
import pytest
from database import engine
from sqlalchemy import text


@pytest.mark.asyncio
async def test_health_and_sqlite_wal(client: httpx.AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert len(body["server_id"]) == 36

    async with engine.connect() as conn:
        mode = (await conn.execute(text("PRAGMA journal_mode;"))).scalar_one()
        assert mode.lower() == "wal"
