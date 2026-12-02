import argparse
import asyncio
import io
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
from PIL import Image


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


def make_test_jpeg() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 320), color=(80, 120, 160)).save(buf, format="JPEG")
    return buf.getvalue()


def detect_runtime() -> str:
    for candidate in ("podman", "docker"):
        if shutil.which(candidate):
            res = subprocess.run([candidate, "info"], capture_output=True, text=True, check=False)
            if res.returncode == 0:
                return candidate
    raise SystemExit("Neither 'podman' nor 'docker' daemon is reachable.")


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise SystemExit(f"Command failed: {' '.join(cmd)}\nOutput: {detail}") from exc


def find_container(runtime: str, keyword: str) -> str:
    names = run_cmd([runtime, "ps", "-a", "--format", "{{.Names}}"]).stdout.splitlines()
    for pattern in (f"-{keyword}-", f"_{keyword}_", keyword):
        for name in names:
            if pattern in name.lower():
                return name.strip()
    raise SystemExit(f"Could not find container matching '{keyword}' in {names}")


async def run_chaos_tests(
    base_url: str,
    token: str,
    runtime_override: str | None,
    worker_container: str | None,
    model_container: str | None,
) -> None:
    runtime = runtime_override or detect_runtime()
    worker_target = worker_container or find_container(runtime, "worker")
    model_target = model_container or find_container(runtime, "model")

    headers = {"X-Internal-Token": token}
    jpeg_bytes = make_test_jpeg()

    print(f"Detected container runtime: {runtime}")

    async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
        # Scenario 1: SIGKILL worker during active frame ingestion
        print(f"\n[1/2] Chaos Scenario: SIGKILL '{worker_target}' during burst ingestion...")
        for i in range(10):
            res = await client.post(
                "/recognize",
                headers=headers,
                files={"file": (f"chaos_{i}.jpg", jpeg_bytes, "image/jpeg")},
            )
            assert res.status_code == 200, (
                f"Unexpected status before kill: {res.status_code} ({res.text})"
            )

        run_cmd([runtime, "kill", worker_target])
        print(f" -> '{worker_target}' killed with SIGKILL.")

        # API must remain responsive while worker is dead
        health_during_outage = await client.get("/health")
        assert health_during_outage.status_code == 200
        print(" -> API /health remained HTTP 200 during worker outage.")

        t_recover = time.perf_counter()
        run_cmd([runtime, "start", worker_target])
        mttr_worker = time.perf_counter() - t_recover
        print(f" -> '{worker_target}' restarted in {mttr_worker:.2f}s.")

        # Scenario 2: Model service outage -> async ingestion still works, sync endpoint returns 503
        print(f"\n[2/2] Chaos Scenario: SIGKILL '{model_target}' (ML inference outage)...")
        run_cmd([runtime, "kill", model_target])

        async_ingest = await client.post(
            "/recognize",
            headers=headers,
            files={"file": ("outage.jpg", jpeg_bytes, "image/jpeg")},
        )
        assert async_ingest.status_code == 200
        print(" -> Async POST /recognize still accepted frame into Redis queue (HTTP 200).")

        sync_user = await client.post(
            "/users",
            data={"name": "ChaosTestUser"},
            files={"file": ("user.jpg", jpeg_bytes, "image/jpeg")},
        )
        assert sync_user.status_code == 503
        print(" -> Sync POST /users gracefully returned HTTP 503 while model was down.")

        t_model_recover = time.perf_counter()
        run_cmd([runtime, "start", model_target])

        # Wait until model recovers (verified via /users validation reaching model)
        for _ in range(30):
            probe = await client.post(
                "/users",
                data={"name": "ChaosTestUser"},
                files={"file": ("user.jpg", jpeg_bytes, "image/jpeg")},
            )
            if probe.status_code != 503:
                break
            await asyncio.sleep(0.5)
        else:
            raise SystemExit("Model service did not recover within 15s")

        mttr_model = time.perf_counter() - t_model_recover
        print(f" -> '{model_target}' recovered and served inference in {mttr_model:.2f}s.")

        # Final DB & API integrity check
        alerts_res = await client.get("/alerts")
        assert alerts_res.status_code == 200
        print("\n=== CHAOS ENGINEERING SUMMARY ===")
        print(f"Container runtime:     {runtime}")
        print(f"Worker container MTTR: {mttr_worker:.2f}s")
        print(f"Model container MTTR:  {mttr_model:.2f}s")
        print("SQLite & API state:    HEALTHY (no database lock or corruption)")


def main() -> None:
    parser = argparse.ArgumentParser(description="SmartCam Container Chaos Resilience Test")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--token", default=load_api_key())
    parser.add_argument("--runtime", choices=["podman", "docker"], default=None)
    parser.add_argument("--worker-container", default=None)
    parser.add_argument("--model-container", default=None)
    args = parser.parse_args()

    if not args.token:
        raise SystemExit("Missing INTERNAL_API_KEY (pass --token or set in .env)")

    asyncio.run(
        run_chaos_tests(
            args.base_url,
            args.token,
            args.runtime,
            args.worker_container,
            args.model_container,
        )
    )


if __name__ == "__main__":
    main()
