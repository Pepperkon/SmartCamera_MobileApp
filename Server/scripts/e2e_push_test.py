import argparse
import asyncio
import os
import statistics
import time
from datetime import datetime
from pathlib import Path

import httpx

SUPPORTED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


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


def collect_images(
    face_image: Path | None, image_dir: Path | None, iterations: int | None
) -> list[Path]:
    if face_image is not None and image_dir is not None:
        raise SystemExit("Use either --face-image or --image-dir, not both.")
    if face_image is None and image_dir is None:
        raise SystemExit("Provide --image-dir (recommended) or --face-image.")

    if face_image is not None:
        if not face_image.is_file():
            raise SystemExit(f"Image not found: {face_image}")
        count = iterations if iterations is not None else 5
        return [face_image] * count

    assert image_dir is not None
    if not image_dir.is_dir():
        raise SystemExit(f"Directory not found: {image_dir}")
    files = sorted(
        p for p in image_dir.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS
    )
    if not files:
        raise SystemExit(f"No images found in {image_dir}")
    count = iterations if iterations is not None else len(files)
    return [files[i % len(files)] for i in range(count)]


def extract_alert_ids(payload: object) -> set[int | str]:
    if not isinstance(payload, list):
        return set()
    return {
        item["id"]
        for item in payload
        if isinstance(item, dict) and isinstance(item.get("id"), int | str)
    }


async def run_push_e2e_test(
    base_url: str,
    token: str,
    images: list[Path],
    interval_s: float,
    timeout_s: float,
) -> None:
    headers = {"X-Internal-Token": token}
    ingest_times_ms: list[float] = []
    backend_ready_times_ms: list[float] = []
    skipped = 0

    print("Ensure your mobile app has been opened at least once so its Expo Push Token is saved.")
    print("Lock your phone screen now to measure real background push delivery.\n")

    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        for idx, img_path in enumerate(images, start=1):
            before_res = await client.get("/alerts")
            before_res.raise_for_status()
            known_ids = extract_alert_ids(before_res.json())

            raw = img_path.read_bytes()
            mime = "image/png" if img_path.suffix.lower() == ".png" else "image/jpeg"

            sent_wall = datetime.now().astimezone().strftime("%H:%M:%S.%f")[:-3]
            t0 = time.perf_counter()

            res = await client.post(
                "/recognize",
                headers=headers,
                files={"file": (f"push_e2e_{idx}_{img_path.name}", raw, mime)},
            )
            t_ingested = time.perf_counter()
            res.raise_for_status()

            deadline = t0 + timeout_s
            while time.perf_counter() < deadline:
                poll_res = await client.get("/alerts")
                if poll_res.status_code == 200:
                    new_ids = extract_alert_ids(poll_res.json()) - known_ids
                    if new_ids:
                        break
                await asyncio.sleep(0.03)
            else:
                skipped += 1
                print(
                    f"[{idx}/{len(images)}] Sent at {sent_wall} | "
                    f"File: {img_path.name:<20} | "
                    f"SKIPPED (cooldown / filtered after {timeout_s:.0f}s)"
                )
                if idx < len(images):
                    await asyncio.sleep(interval_s)
                continue

            t_persisted = time.perf_counter()
            ingest_ms = (t_ingested - t0) * 1000
            backend_ms = (t_persisted - t0) * 1000
            ingest_times_ms.append(ingest_ms)
            backend_ready_times_ms.append(backend_ms)

            print(
                f"[{idx}/{len(images)}] Sent at {sent_wall} | "
                f"File: {img_path.name:<20} | "
                f"Ingest: {ingest_ms:5.1f} ms | "
                f"ML+DB+Push dispatch: {backend_ms:6.1f} ms"
            )

            if idx < len(images):
                await asyncio.sleep(interval_s)

    print("\n=== SINGLE-FRAME PUSH DISPATCH SUMMARY ===")
    print(
        f"Trials completed:       {len(backend_ready_times_ms)}/{len(images)} (skipped={skipped})"
    )
    if backend_ready_times_ms:
        print(f"Avg HTTP ingest time:   {statistics.mean(ingest_times_ms):.1f} ms")
        print(
            f"Backend + ML dispatch:  min={min(backend_ready_times_ms):.1f} ms  "
            f"avg={statistics.mean(backend_ready_times_ms):.1f} ms  "
            f"max={max(backend_ready_times_ms):.1f} ms"
        )
    print("Note: Add Expo/FCM/APNs delivery delta observed on phone screen for full E2E latency.")


def main() -> None:
    parser = argparse.ArgumentParser(description="SmartCam Single-Frame Push Notification E2E Test")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default=load_api_key())
    parser.add_argument("--face-image", type=Path, default=None)
    parser.add_argument("--image-dir", type=Path, default=None)
    parser.add_argument("--iterations", type=int, default=None)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args()

    if not args.token:
        raise SystemExit("Missing INTERNAL_API_KEY (pass --token or set in .env)")

    images = collect_images(args.face_image, args.image_dir, args.iterations)
    asyncio.run(run_push_e2e_test(args.base_url, args.token, images, args.interval, args.timeout))


if __name__ == "__main__":
    main()
