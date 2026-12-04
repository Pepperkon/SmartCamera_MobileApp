import asyncio
import os
from datetime import datetime
from pathlib import Path

import httpx
from arq import Worker
from arq.connections import RedisSettings
from auth import INTERNAL_API_KEY
from database import (
    Alert,
    AlertRead,
    FaceTemplate,
    User,
    async_session_maker,
)
from dotenv import load_dotenv
from redis.asyncio import Redis
from services import (
    _process_file_writing,
    add_user_image_logic,
    notify_model_sync,
)
from sqlmodel import select

load_dotenv()

REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
MAX_STRANGER_TEMPLATES = 2


async def startup(ctx: dict) -> None:
    ctx["client"] = httpx.AsyncClient(timeout=30.0)
    ctx["model_url"] = os.environ.get("MODEL_URL")
    ctx["server_url"] = os.environ.get("SERVER_URL", "http://server-api:8000")
    ctx["redis"] = Redis(host=REDIS_HOST, port=6379)


async def shutdown(ctx: dict) -> None:
    client = ctx.get("client")
    if client:
        await client.aclose()
    redis = ctx.get("redis")
    if redis:
        await redis.aclose()


async def _broadcast_alert(
    client: httpx.AsyncClient,
    server_url: str,
    headers: dict[str, str],
    alert_dict: dict,
) -> None:
    try:
        await client.post(
            f"{server_url}/internal/broadcast",
            json={"type": "new_alert", "alert": alert_dict},
            headers=headers,
            timeout=5.0,
        )
    except httpx.HTTPError as e:
        print(f"[WORKER] Broadcast error to {server_url}: {e}")


async def process_image_worker(ctx: dict, filename: str) -> None:
    client: httpx.AsyncClient = ctx["client"]
    model_url: str = ctx["model_url"]
    server_url: str = ctx.get("server_url") or os.environ.get(
        "SERVER_URL", "http://server-api:8000"
    )
    redis: Redis = ctx["redis"]

    path = Path(f"data/images/captured/{filename}")
    contents = await asyncio.to_thread(path.read_bytes)
    headers = {"X-Internal-Token": INTERNAL_API_KEY}

    response = await client.post(f"{model_url}/identify", content=contents, headers=headers)
    response.raise_for_status()

    results = response.json().get("results", [])
    print(f"[RECOGNIZE] Model returned {len(results)} faces.")

    if not results:
        print("[RECOGNIZE] Decision: No qualified faces detected.")
        await asyncio.to_thread(path.unlink, missing_ok=True)
        return

    now = datetime.now()
    time_str = now.strftime("%H:%M:%S")
    date_str = now.strftime("%d.%m.%Y")

    new_template_added = False
    pending_alerts: list[tuple[Alert, bool, bool]] = []

    async with async_session_maker() as session:
        for i, res in enumerate(results):
            user_id = res["user_id"]
            top, right, bottom, left = res["location"]
            is_first_appearance = False

            if user_id is None:
                user = User(name="Stranger")
                session.add(user)
                await (
                    session.flush()
                )  # Nadaje user.id bez przedwczesnego zapisu transakcji na kartę SD
                assert user.id is not None, "Fresh user_id cannot be None"
                user.name = f"Stranger_{user.id}"
                user_id = user.id
                is_first_appearance = True
                print(f"[RECOGNIZE] Face {i + 1}/{len(results)}: created temporary {user.name}")
            else:
                user = await session.get(User, user_id)
                if not user:
                    print(f"[RECOGNIZE] Error: User {user_id} not found in DB. Skipping.")
                    continue

            cooldown_key = f"cooldown:user:{user_id}"
            cooldown_created = await redis.set(cooldown_key, "active", nx=True, ex=300)

            if not cooldown_created:
                if is_first_appearance:
                    await session.delete(user)
                print(f"[RECOGNIZE] Rejected: Active cooldown (5 min) for user {user_id}.")
                continue

            if not user.is_temporary:
                title = f"Recognized: {user.name}"
            else:
                title = f"Unknown: {user.name}"
                # Dla nowej osoby (is_first_appearance) liczba szablonów wynosi 0 — pomijamy zbędne SELECT
                existing_templates_count = (
                    0
                    if is_first_appearance
                    else len(
                        (
                            await session.exec(
                                select(FaceTemplate.id).where(FaceTemplate.user_id == user_id)
                            )
                        ).all()
                    )
                )
                if existing_templates_count < MAX_STRANGER_TEMPLATES and res.get(
                    "is_high_quality", True
                ):
                    img_bytes = await asyncio.to_thread(
                        _process_file_writing, contents, (left, top, right, bottom)
                    )
                    await add_user_image_logic(user_id, img_bytes, res["encoding"], session)
                    new_template_added = True

            confidence = -1.0 if is_first_appearance else round(res.get("confidence", 0.0) * 100, 2)

            new_alert = Alert(
                title=title,
                time=time_str,
                date=date_str,
                image=filename,
                isNew=True,
                recognised_user_id=user_id,
                embedding=res["encoding"],
                confidence=confidence,
                detection_confidence=res.get("det_confidence"),
                location=[top, right, bottom, left],
            )
            session.add(new_alert)
            pending_alerts.append((new_alert, user.is_trusted, user.is_temporary))

        if not pending_alerts:
            await session.commit()
            return

        # Pojedynczy commit dla całej klatki ogranicza liczbę operacji fsync na karcie microSD
        await session.commit()

        network_tasks = []
        for alert_obj, is_trusted, is_temporary in pending_alerts:
            await session.refresh(alert_obj)
            alert_dict = AlertRead.model_validate(alert_obj.model_dump()).model_dump(mode="json")
            alert_dict["recognised_user_is_trusted"] = is_trusted
            alert_dict["recognised_user_is_temporary"] = is_temporary
            alert_dict["user"] = {"is_temporary": is_temporary}

            network_tasks.append(_broadcast_alert(client, server_url, headers, alert_dict))

        if new_template_added:
            network_tasks.append(notify_model_sync(model_url, client))

        if network_tasks:
            await asyncio.gather(*network_tasks, return_exceptions=True)


async def start_worker() -> None:
    worker = Worker(
        functions=[process_image_worker],
        redis_settings=RedisSettings(host=REDIS_HOST, port=6379),
        on_startup=startup,
        on_shutdown=shutdown,
        max_jobs=1,
    )
    print("[WORKER] Worker ready and waits for tasks", flush=True)
    await worker.main()


if __name__ == "__main__":
    try:
        asyncio.run(start_worker())
    except KeyboardInterrupt:
        print("\n[WORKER] Turning off the worker", flush=True)
