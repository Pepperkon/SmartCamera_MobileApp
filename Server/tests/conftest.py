import os
import shutil
import sys
import tempfile
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

# Add Server/ to sys.path before switching working directory
SERVER_DIR = Path(__file__).resolve().parent.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

# Isolate working directory and env vars before importing app modules
_TEST_TMP_DIR = Path(tempfile.mkdtemp(prefix="smartcam_pytest_"))
os.chdir(_TEST_TMP_DIR)
os.environ["MODEL_URL"] = "http://test-model:8001"
os.environ["SERVER_URL"] = "http://test-server:8000"
os.environ["INTERNAL_API_KEY"] = "test-secret-key"

import httpx  # noqa: E402
import main  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from database import async_session_maker, engine  # noqa: E402
from fakeredis import FakeAsyncRedis  # noqa: E402
from sqlmodel import SQLModel  # noqa: E402
from sqlmodel.ext.asyncio.session import AsyncSession  # noqa: E402


class FakeArqPool:
    """In-memory stub for arq Redis pool."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((function, args, kwargs))

    async def close(self) -> None:
        pass


def pytest_unconfigure(config: pytest.Config) -> None:
    shutil.rmtree(_TEST_TMP_DIR, ignore_errors=True)


@pytest_asyncio.fixture(autouse=True)
async def isolate_state(monkeypatch: pytest.MonkeyPatch) -> AsyncGenerator[FakeAsyncRedis]:
    # Reset SQLite schema
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.drop_all)
        await conn.run_sync(SQLModel.metadata.create_all)

    # Reset image directories
    for sub in ("captured", "users"):
        target = Path("data/images") / sub
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)

    # Reset in-memory Redis
    fake_redis = FakeAsyncRedis()
    monkeypatch.setattr(main, "redis", fake_redis)

    yield fake_redis

    await fake_redis.aclose()


@pytest_asyncio.fixture
async def db_session() -> AsyncGenerator[AsyncSession]:
    async with async_session_maker() as session:
        yield session


@pytest.fixture
def fake_arq() -> FakeArqPool:
    return FakeArqPool()


@pytest_asyncio.fixture
async def client(fake_arq: FakeArqPool) -> AsyncGenerator[httpx.AsyncClient]:
    main.app.state.redis_pool = fake_arq
    http_client = httpx.AsyncClient(timeout=10.0)
    main.app.state.client = http_client

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

    await http_client.aclose()


@pytest.fixture
def auth_headers() -> dict[str, str]:
    return {"X-Internal-Token": "test-secret-key"}
