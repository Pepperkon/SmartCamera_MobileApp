import asyncio
import os
from contextlib import asynccontextmanager

import httpx
import numpy as np
import uvicorn
from auth import INTERNAL_API_KEY, verify_api_key
from c_inference import CFaceEngine
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile

SFACE_COSINE_THRESHOLD = 0.33
MIN_FACE_BOX_PX = 60
NEW_STRANGER_MIN_DET_CONF = 0.78
EMBEDDING_DIM = 128

load_dotenv()
SERVER_URL = os.environ.get("SERVER_URL")
MODEL_NUM_THREADS = int(os.environ.get("MODEL_NUM_THREADS", "0"))

FaceGallery = tuple[np.ndarray, list[int]]


def _build_gallery(entries: list[tuple[int, np.ndarray]]) -> FaceGallery:
    if not entries:
        return np.empty((0, EMBEDDING_DIM), dtype=np.float32), []
    user_ids = [uid for uid, _ in entries]
    matrix = np.ascontiguousarray(np.stack([vec for _, vec in entries]), dtype=np.float32)
    return matrix, user_ids


async def sync_known_faces(app: FastAPI) -> bool:
    client: httpx.AsyncClient = app.state.http_client
    try:
        headers = {"X-Internal-Token": INTERNAL_API_KEY}
        response = await client.get(f"{SERVER_URL}/faces/templates", headers=headers)
        response.raise_for_status()

        permanent_entries: list[tuple[int, np.ndarray]] = []
        temporary_entries: list[tuple[int, np.ndarray]] = []

        for item in response.json():
            vec = np.asarray(item["embedding"], dtype=np.float32)
            norm = float(np.linalg.norm(vec))
            if norm == 0.0:
                continue
            normalized_vec = vec / norm
            user_id = int(item["user_id"])
            if item.get("is_temporary", False):
                temporary_entries.append((user_id, normalized_vec))
            else:
                permanent_entries.append((user_id, normalized_vec))

        app.state.perm_faces = _build_gallery(permanent_entries)
        app.state.temp_faces = _build_gallery(temporary_entries)
        app.state.is_synced = True
        print(
            f"[MODEL] Synced {len(permanent_entries)} permanent and "
            f"{len(temporary_entries)} temporary face templates",
            flush=True,
        )
    except httpx.HTTPError as e:
        print(f"Error while connecting to the server: {e}", flush=True)
        app.state.is_synced = False

    return app.state.is_synced


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = CFaceEngine()
    engine.initialize(num_threads=MODEL_NUM_THREADS)
    app.state.engine = engine
    app.state.http_client = httpx.AsyncClient(timeout=10.0)

    empty_gallery = _build_gallery([])
    app.state.perm_faces = empty_gallery
    app.state.temp_faces = empty_gallery
    app.state.is_synced = False
    await sync_known_faces(app)

    yield

    await app.state.http_client.aclose()
    app.state.engine.shutdown()


app = FastAPI(lifespan=lifespan)


def _process_identification(
    engine: CFaceEngine,
    contents: bytes,
    perm_faces: FaceGallery,
    temp_faces: FaceGallery,
) -> list[dict]:
    detections = engine.detect_and_encode(contents)

    if not detections:
        print("[MODEL] det_count=0 (no face above score_thresh)", flush=True)
        return []

    perm_matrix, perm_user_ids = perm_faces
    temp_matrix, temp_user_ids = temp_faces

    results = []
    for i, det in enumerate(detections):
        top, right, bottom, left = det["location"]
        box_w = right - left
        box_h = bottom - top
        det_conf = float(det["det_confidence"])

        if box_w < MIN_FACE_BOX_PX or box_h < MIN_FACE_BOX_PX:
            print(
                f"[MODEL] Skipping tiny box={box_w}x{box_h} det_conf={det_conf:.3f}",
                flush=True,
            )
            continue

        unknown_encoding = det["encoding"]
        norm = float(np.linalg.norm(unknown_encoding))
        if norm > 0.0:
            unknown_encoding = unknown_encoding / norm

        user_id = None
        is_temporary_match = False
        perm_sim_str = "n/a"
        calibrated_conf = 0.0

        # 1. Comparing to permanent users
        if perm_matrix.shape[0] > 0:
            perm_sims = perm_matrix @ unknown_encoding
            best_perm_index = int(np.argmax(perm_sims))
            best_perm_sim = float(perm_sims[best_perm_index])
            perm_sim_str = f"{best_perm_sim:.3f}"

            if best_perm_sim >= SFACE_COSINE_THRESHOLD:
                user_id = perm_user_ids[best_perm_index]
                calibrated_conf = 0.5 + 0.5 * (
                    (best_perm_sim - SFACE_COSINE_THRESHOLD) / (1.0 - SFACE_COSINE_THRESHOLD)
                )

        # 2. Comparing to temporary users
        temp_sim_str = "n/a"
        if user_id is None and temp_matrix.shape[0] > 0:
            temp_sims = temp_matrix @ unknown_encoding
            best_temp_index = int(np.argmax(temp_sims))
            best_temp_sim = float(temp_sims[best_temp_index])
            temp_sim_str = f"{best_temp_sim:.3f}"

            if best_temp_sim >= SFACE_COSINE_THRESHOLD:
                user_id = temp_user_ids[best_temp_index]
                is_temporary_match = True
                calibrated_conf = 0.5 + 0.5 * (
                    (best_temp_sim - SFACE_COSINE_THRESHOLD) / (1.0 - SFACE_COSINE_THRESHOLD)
                )

        # 3. Additional threshold for unrecognized face
        if user_id is None and det_conf < NEW_STRANGER_MIN_DET_CONF:
            print(
                f"[MODEL] Ignoring low-quality unknown face: det_conf={det_conf:.3f} < {NEW_STRANGER_MIN_DET_CONF}",
                flush=True,
            )
            continue

        print(
            f"[MODEL] face={i + 1}/{len(detections)} "
            f"det_conf={det_conf:.3f} "
            f"box={box_w}x{box_h} "
            f"perm_sim={perm_sim_str} "
            f"temp_sim={temp_sim_str} "
            f"match_id={user_id} "
            f"is_temp={is_temporary_match}",
            flush=True,
        )

        results.append(
            {
                "user_id": user_id,
                "is_high_quality": det_conf >= NEW_STRANGER_MIN_DET_CONF,
                "location": det["location"],
                "encoding": unknown_encoding.tolist(),
                "confidence": round(calibrated_conf, 4),
                "det_confidence": round(det_conf, 4),
            }
        )

    return results


@app.post("/identify", dependencies=[Depends(verify_api_key)])
async def identify(request: Request):
    contents = await request.body()
    if not contents:
        raise HTTPException(status_code=400, detail="Empty image file received")

    if not request.app.state.is_synced:
        success = await sync_known_faces(request.app)
        if not success:
            raise HTTPException(status_code=503, detail="Synchronization failed")

    try:
        results = await asyncio.to_thread(
            _process_identification,
            request.app.state.engine,
            contents,
            request.app.state.perm_faces,
            request.app.state.temp_faces,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    return {"results": results}


@app.post("/encode", dependencies=[Depends(verify_api_key)])
async def encode_image(request: Request, file: UploadFile):
    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Empty image file received")

    try:
        detections = await asyncio.to_thread(request.app.state.engine.detect_and_encode, contents)
    except RuntimeError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    return {"encodings": [d["encoding"].tolist() for d in detections]}


@app.post("/sync", dependencies=[Depends(verify_api_key)])
async def sync(request: Request):
    success = await sync_known_faces(request.app)
    if not success:
        raise HTTPException(status_code=503, detail="Synchronization failed")
    return {
        "status": "synced",
        "permanent_count": len(request.app.state.perm_faces[1]),
        "temporary_count": len(request.app.state.temp_faces[1]),
    }


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001)
