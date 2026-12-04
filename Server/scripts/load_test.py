import argparse
import asyncio
import io
import os
import shutil
import statistics
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from PIL import Image

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass(frozen=True)
class FramePayload:
    filename: str
    data: bytes
    mime_type: str


def load_api_key() -> str:
    if key := os.getenv("INTERNAL_API_KEY"):
        return key.strip()
    for candidate in (Path("../.env"), Path(".env")):
        if candidate.is_file():
            for raw_line in candidate.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line.startswith("export "):
                    line = line[7:].strip()
                if line.startswith("INTERNAL_API_KEY="):
                    val = line.split("=", 1)[1]
                    if " #" in val:
                        val = val.split(" #", 1)[0]
                    return val.strip().strip("\"'")
    return ""


def make_synthetic_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (640, 480), color=(90, 130, 170)).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def mime_for_path(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".png":
        return "image/png"
    if suffix == ".webp":
        return "image/webp"
    return "image/jpeg"


def build_workload(
    frames: int | None,
    face_image: Path | None,
    image_dir: Path | None,
) -> tuple[list[FramePayload], str]:
    if face_image is not None and image_dir is not None:
        raise SystemExit("Use either --face-image or --image-dir, not both.")

    if image_dir is not None:
        if not image_dir.is_dir():
            raise SystemExit(f"Image directory not found: {image_dir}")
        files = sorted(
            p
            for p in image_dir.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
        )
        if not files:
            raise SystemExit(f"No supported images found in: {image_dir}")

        base_items = [
            FramePayload(filename=p.name, data=p.read_bytes(), mime_type=mime_for_path(p))
            for p in files
        ]
        target_count = frames if frames is not None else len(base_items)
        workload = [
            FramePayload(
                filename=f"{i}_{base_items[i % len(base_items)].filename}",
                data=base_items[i % len(base_items)].data,
                mime_type=base_items[i % len(base_items)].mime_type,
            )
            for i in range(target_count)
        ]
        avg_kb = statistics.mean(len(item.data) for item in base_items) / 1024
        label = (
            f"Directory batch ({len(files)} unique files -> {target_count} frames, "
            f"avg {avg_kb:.1f} KB)"
        )
        return workload, label

    target_count = frames if frames is not None else 60
    if face_image is not None:
        if not face_image.is_file():
            raise SystemExit(f"Face image file not found: {face_image}")
        raw = face_image.read_bytes()
        if not raw:
            raise SystemExit(f"Face image file is empty: {face_image}")
        mime = mime_for_path(face_image)
        workload = [
            FramePayload(filename=f"{i}_{face_image.name}", data=raw, mime_type=mime)
            for i in range(target_count)
        ]
        label = f"Single face image ({face_image.name}, {len(raw) / 1024:.1f} KB)"
        return workload, label

    raw_syn = make_synthetic_jpeg()
    workload = [
        FramePayload(filename=f"{i}_synthetic.jpg", data=raw_syn, mime_type="image/jpeg")
        for i in range(target_count)
    ]
    label = f"Synthetic frame ({len(raw_syn) / 1024:.1f} KB, detection-only)"
    return workload, label


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(int(len(ordered) * pct), len(ordered) - 1)
    return ordered[idx]


def extract_ids(payload: object) -> set[int | str]:
    if not isinstance(payload, list):
        return set()
    return {
        item["id"]
        for item in payload
        if isinstance(item, dict) and isinstance(item.get("id"), int | str)
    }


def extract_alerts_by_id(payload: object) -> dict[int | str, dict[str, object]]:
    if not isinstance(payload, list):
        return {}
    alerts: dict[int | str, dict[str, object]] = {}
    for item in payload:
        if isinstance(item, dict) and isinstance((alert_id := item.get("id")), int | str):
            alerts[alert_id] = item
    return alerts


def extract_alert_profiles(
    alerts: list[dict[str, object]],
) -> tuple[set[int | str], set[str]]:
    unique_user_ids: set[int | str] = set()
    stranger_names: set[str] = set()

    for alert in alerts:
        for id_key in ("user_id", "person_id", "subject_id"):
            if isinstance((uid := alert.get(id_key)), int | str):
                unique_user_ids.add(uid)

        for val in alert.values():
            if isinstance(val, dict):
                if isinstance((nested_uid := val.get("id")), int | str):
                    unique_user_ids.add(nested_uid)
                for nested_val in val.values():
                    if isinstance(nested_val, str) and nested_val.startswith("Stranger_"):
                        stranger_names.add(nested_val)
            elif isinstance(val, str) and val.startswith("Stranger_"):
                stranger_names.add(val)

    return unique_user_ids, stranger_names


async def fetch_alerts_map(
    client: httpx.AsyncClient,
    max_alerts: int,
) -> dict[int | str, dict[str, object]]:
    alerts: dict[int | str, dict[str, object]] = {}
    chosen_limit: int | None = None

    for candidate in (max_alerts, 200, 100, 50):
        if candidate > max_alerts:
            continue
        res = await client.get("/alerts", params={"limit": candidate})
        if res.status_code == 200:
            chosen_limit = candidate
            alerts.update(extract_alerts_by_id(res.json()))
            break
        if res.status_code != 422:
            res.raise_for_status()

    if chosen_limit is None:
        res = await client.get("/alerts")
        res.raise_for_status()
        alerts.update(extract_alerts_by_id(res.json()))
        return alerts

    skip = len(alerts)
    while len(alerts) < max_alerts and skip > 0 and (skip % chosen_limit == 0):
        res = await client.get("/alerts", params={"limit": chosen_limit, "skip": skip})
        if res.status_code != 200:
            break
        page = extract_alerts_by_id(res.json())
        before = len(alerts)
        alerts.update(page)
        added = len(alerts) - before
        if added == 0 or len(page) < chosen_limit:
            break
        skip += chosen_limit

    return alerts


def find_redis_container() -> tuple[str, str] | None:
    for runtime in ("podman", "docker"):
        if not shutil.which(runtime):
            continue
        info = subprocess.run([runtime, "info"], capture_output=True, text=True, check=False)
        if info.returncode != 0:
            continue
        ps = subprocess.run(
            [runtime, "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if ps.returncode != 0:
            continue
        for name in ps.stdout.splitlines():
            if "redis" in name.lower():
                return runtime, name.strip()
    return None


def query_arq_backlog_sync(redis_target: tuple[str, str]) -> tuple[int, int] | None:
    runtime, container = redis_target
    queued_res = subprocess.run(
        [runtime, "exec", container, "redis-cli", "--raw", "ZCARD", "arq:queue"],
        capture_output=True,
        text=True,
        check=False,
    )
    active_res = subprocess.run(
        [runtime, "exec", container, "redis-cli", "--raw", "KEYS", "arq:in-progress:*"],
        capture_output=True,
        text=True,
        check=False,
    )
    if queued_res.returncode != 0 or active_res.returncode != 0:
        return None
    try:
        queued = int(queued_res.stdout.strip() or "0")
    except ValueError:
        return None
    in_progress = sum(1 for line in active_res.stdout.splitlines() if line.strip())
    return queued, in_progress


async def run_load_test(
    base_url: str,
    token: str,
    workload: list[FramePayload],
    mode_label: str,
    concurrency: int,
    read_concurrency: int,
    drain_timeout: float,
    full_pipeline: bool,
    alert_limit: int,
) -> None:
    headers = {"X-Internal-Token": token}
    ingest_latencies_ms: list[float] = []
    read_latencies_ms: dict[str, list[float]] = {"/alerts": [], "/users": []}
    read_errors: dict[str, int] = {"/alerts": 0, "/users": 0}
    ingest_errors = 0
    stop_readers = asyncio.Event()
    redis_target = find_redis_container() if full_pipeline else None

    async with httpx.AsyncClient(base_url=base_url, timeout=20.0) as client:
        baseline_alerts_map = await fetch_alerts_map(client, alert_limit)

        baseline_users_res = await client.get("/users")
        baseline_users_res.raise_for_status()
        baseline_user_ids = extract_ids(baseline_users_res.json())

        async def ingest_worker(queue: asyncio.Queue[FramePayload]) -> None:
            nonlocal ingest_errors
            while True:
                try:
                    item = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                t0 = time.perf_counter()
                try:
                    res = await client.post(
                        "/recognize",
                        headers=headers,
                        files={"file": (item.filename, item.data, item.mime_type)},
                    )
                    elapsed_ms = (time.perf_counter() - t0) * 1000
                    if res.status_code == 200:
                        ingest_latencies_ms.append(elapsed_ms)
                    else:
                        ingest_errors += 1
                except httpx.HTTPError:
                    ingest_errors += 1
                finally:
                    queue.task_done()

        async def background_reader(reader_idx: int) -> None:
            endpoints = ("/alerts", "/users")
            step = reader_idx
            while not stop_readers.is_set():
                endpoint = endpoints[step % len(endpoints)]
                step += 1
                t0 = time.perf_counter()
                try:
                    res = await client.get(endpoint)
                    elapsed_ms = (time.perf_counter() - t0) * 1000
                    if res.status_code == 200:
                        read_latencies_ms[endpoint].append(elapsed_ms)
                    else:
                        read_errors[endpoint] += 1
                except httpx.HTTPError:
                    read_errors[endpoint] += 1
                await asyncio.sleep(0.03)

        queue: asyncio.Queue[FramePayload] = asyncio.Queue()
        for frame in workload:
            queue.put_nowait(frame)

        readers = [asyncio.create_task(background_reader(i)) for i in range(read_concurrency)]
        burst_start = time.perf_counter()
        workers = [asyncio.create_task(ingest_worker(queue)) for _ in range(concurrency)]
        await asyncio.gather(*workers)
        ingest_duration_s = time.perf_counter() - burst_start

        drain_duration_s: float | None = None
        drain_method = "n/a"
        timed_out = False

        if full_pipeline:
            deadline = burst_start + drain_timeout
            if redis_target is not None:
                drain_method = f"arq Redis queue ({redis_target[1]})"
                while time.perf_counter() < deadline:
                    backlog = await asyncio.to_thread(query_arq_backlog_sync, redis_target)
                    if backlog is not None and backlog == (0, 0):
                        drain_duration_s = time.perf_counter() - burst_start
                        break
                    await asyncio.sleep(0.05)
                else:
                    timed_out = True
            else:
                drain_method = "HTTP /alerts + /users stabilization"
                last_change_ts = time.perf_counter()
                prev_counts = (0, 0)
                while time.perf_counter() < deadline:
                    current_alerts, u_res = await asyncio.gather(
                        fetch_alerts_map(client, alert_limit),
                        client.get("/users"),
                    )
                    if u_res.status_code == 200:
                        counts = (
                            len(set(current_alerts) - set(baseline_alerts_map)),
                            len(extract_ids(u_res.json()) - baseline_user_ids),
                        )
                        if counts != prev_counts:
                            prev_counts = counts
                            last_change_ts = time.perf_counter()
                    if (time.perf_counter() - last_change_ts) >= 1.5:
                        drain_duration_s = last_change_ts - burst_start
                        break
                    await asyncio.sleep(0.05)
                else:
                    timed_out = True

        stop_readers.set()
        await asyncio.gather(*readers)

        final_alerts_map = await fetch_alerts_map(client, alert_limit)
        new_alerts = [
            alert for aid, alert in final_alerts_map.items() if aid not in baseline_alerts_map
        ]

        final_users_res = await client.get("/users")
        final_users_res.raise_for_status()
        new_permanent_users = len(extract_ids(final_users_res.json()) - baseline_user_ids)

    unique_user_ids, stranger_names = extract_alert_profiles(new_alerts)

    total_frames = len(workload)
    ingest_throughput = (
        len(ingest_latencies_ms) / ingest_duration_s if ingest_duration_s > 0 else 0.0
    )

    print("\n=== LOAD & MIXED-TRAFFIC BENCHMARK ===")
    print(f"Workload mode:          {mode_label}")
    print(f"Concurrency:            write_workers={concurrency}, bg_readers={read_concurrency}")
    print(
        f"Successful ingests:     {len(ingest_latencies_ms)}/{total_frames} (errors={ingest_errors})"
    )
    print(f"Ingestion duration:     {ingest_duration_s:.2f}s")
    print(f"Ingestion throughput:   {ingest_throughput:.2f} frames/s")

    if ingest_latencies_ms:
        print("\nPOST /recognize latency (ms):")
        print(
            f"  min={min(ingest_latencies_ms):.1f}  "
            f"p50={percentile(ingest_latencies_ms, 0.50):.1f}  "
            f"avg={statistics.mean(ingest_latencies_ms):.1f}  "
            f"p95={percentile(ingest_latencies_ms, 0.95):.1f}  "
            f"p99={percentile(ingest_latencies_ms, 0.99):.1f}  "
            f"max={max(ingest_latencies_ms):.1f}"
        )

    print("\nBackground GET latency during full load (ms):")
    total_read_errors = 0
    for ep in ("/alerts", "/users"):
        lats = read_latencies_ms[ep]
        errs = read_errors[ep]
        total_read_errors += errs
        if lats:
            print(
                f"  GET {ep:<8} ({len(lats):>4} reads, errors={errs}): "
                f"p50={percentile(lats, 0.50):.1f}  "
                f"p95={percentile(lats, 0.95):.1f}  "
                f"p99={percentile(lats, 0.99):.1f}  "
                f"max={max(lats):.1f}"
            )

    if full_pipeline:
        parts: list[str] = []
        if unique_user_ids:
            parts.append(f"{len(unique_user_ids)} unique user_id(s)")
        if stranger_names:
            parts.append(f"{len(stranger_names)} unique Stranger_*")
        if new_permanent_users:
            parts.append(f"+{new_permanent_users} permanent")
        profile_summary = ", ".join(parts) if parts else "profile IDs not exposed in /alerts DTO"

        print("\n=== END-TO-END ARQ & ML PIPELINE ===")
        print(f"Completion probe:       {drain_method}")
        print(f"DB changes persisted:   +{len(new_alerts)} alerts ({profile_summary})")
        if drain_duration_s is not None and not timed_out:
            e2e_throughput = len(ingest_latencies_ms) / drain_duration_s
            print(f"Total queue drain time: {drain_duration_s:.2f}s")
            print(f"Effective E2E rate:     {e2e_throughput:.2f} frames/s")
        else:
            print(f"Total queue drain time: TIMED OUT after {drain_timeout:.1f}s")

    if ingest_errors > 0 or total_read_errors > 0 or timed_out:
        raise SystemExit("\nBenchmark detected errors or queue drain timeout.")


def main() -> None:
    parser = argparse.ArgumentParser(description="SmartCam Mixed-Traffic & Pipeline Load Benchmark")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default=load_api_key())
    parser.add_argument("--frames", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--read-concurrency", type=int, default=3)
    parser.add_argument("--face-image", type=Path, default=None)
    parser.add_argument("--image-dir", type=Path, default=None)
    parser.add_argument("--drain-timeout", type=float, default=60.0)
    parser.add_argument("--alert-limit", type=int, default=500)
    args = parser.parse_args()

    if not args.token:
        raise SystemExit("Missing INTERNAL_API_KEY (pass --token or set in .env)")

    workload, mode_label = build_workload(args.frames, args.face_image, args.image_dir)
    full_pipeline = args.face_image is not None or args.image_dir is not None

    asyncio.run(
        run_load_test(
            base_url=args.base_url,
            token=args.token,
            workload=workload,
            mode_label=mode_label,
            concurrency=args.concurrency,
            read_concurrency=args.read_concurrency,
            drain_timeout=args.drain_timeout,
            full_pipeline=full_pipeline,
            alert_limit=args.alert_limit,
        )
    )


if __name__ == "__main__":
    main()
