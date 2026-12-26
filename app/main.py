"""FastAPI backend for Stereoscapes stereo photo management & viewing gallery."""

from __future__ import annotations

import os
import shutil
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import config, db, stereo_engine
from app.logger import log_step


@asynccontextmanager
async def lifespan(_: FastAPI):
    config.ensure_directories()
    db.init_db()
    log_step("STARTUP", "Stereoscapes server initialized", details={"db_path": str(config.DB_PATH)})
    yield


_current_root_path: ContextVar[str] = ContextVar("stereoscapes_root_path", default="")


def _normalize_prefix(value: str) -> str:
    cleaned = (value or "").strip().strip("/")
    return f"/{cleaned}" if cleaned else ""


class ReverseProxyPrefixMiddleware:
    """Auto-detect reverse-proxy subpath (X-Forwarded-Prefix / X-Script-Name / root_path)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        header_prefix = ""
        for raw_k, raw_v in scope.get("headers") or ():
            k = raw_k.decode("latin-1").lower()
            if k in ("x-forwarded-prefix", "x-script-name"):
                val = raw_v.decode("latin-1").split(",")[0].strip()
                if val:
                    header_prefix = val
                    break

        prefix = _normalize_prefix(
            header_prefix or str(scope.get("root_path") or "") or os.environ.get("ROOT_PATH", "")
        )
        if prefix or scope.get("root_path"):
            scope = dict(scope)
            # Keep Starlette routing/Mount("/static") consistent on stripped paths by clearing
            # downstream root_path while preserving detected prefix in _current_root_path.
            scope["root_path"] = ""
            if prefix:
                path = str(scope.get("path") or "")
                if path == prefix:
                    scope["path"] = "/"
                    scope["raw_path"] = b"/"
                elif path.startswith(f"{prefix}/"):
                    stripped = path[len(prefix) :] or "/"
                    scope["path"] = stripped
                    raw_path = scope.get("raw_path")
                    if isinstance(raw_path, (bytes, bytearray)):
                        prefix_bytes = prefix.encode("latin-1")
                        if bytes(raw_path).startswith(prefix_bytes):
                            rem = bytes(raw_path)[len(prefix_bytes) :]
                            scope["raw_path"] = rem if rem.startswith(b"/") else b"/" + rem
                        else:
                            scope["raw_path"] = stripped.encode("utf-8", "ignore")

        token = _current_root_path.set(prefix)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_root_path.reset(token)


app = FastAPI(
    title="Stereoscapes",
    version="0.1.0",
    lifespan=lifespan,
    root_path=_normalize_prefix(os.environ.get("ROOT_PATH", "")),
)

config.ensure_directories()
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    route_path = str(request.scope.get("path") or request.url.path)
    if route_path == "/" or route_path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


app.add_middleware(ReverseProxyPrefixMiddleware)


class SceneUpdatePayload(BaseModel):
    label: str | None = None
    caption: str | None = None
    offset_x: int | None = Field(default=None, ge=-300, le=300)
    offset_y: int | None = Field(default=None, ge=-300, le=300)
    rotation_deg: float | None = Field(default=None, ge=-10.0, le=10.0)


class SettingsUpdatePayload(BaseModel):
    viewing_mode: str | None = None
    max_time_window_sec: float | None = Field(default=None, ge=5.0, le=86400.0)
    pair_search_window_sec: float | None = Field(default=None, ge=10.0, le=604800.0)
    time_priority_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    min_visual_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    reference_width_px: int | None = Field(default=None, ge=200, le=4000)
    animations_enabled: bool | None = None
    auto_rotate_sky_up: bool | None = None


class RotateScenePayload(BaseModel):
    degrees: int = 90


class ReorderPayload(BaseModel):
    scene_ids: list[int]


class SortExifPayload(BaseModel):
    direction: str = "asc"


class UnpairedPairPayload(BaseModel):
    left_id: int
    right_id: int
    label: str = ""
    caption: str = ""


def _is_allowed_image(filename: str) -> bool:
    return Path(filename).suffix.lower() in config.ALLOWED_IMAGE_EXTENSIONS


def _serialize_scene(scene: dict[str, Any]) -> dict[str, Any]:
    prefix = _current_root_path.get()
    rev = int(scene.get("media_version") or 0)
    qs = f"?v={rev}" if rev > 0 else ""
    return {
        **scene,
        "left_url": f"{prefix}/media/{scene['left_filename']}{qs}",
        "right_url": f"{prefix}/media/{scene['right_filename']}{qs}",
    }


def _rotate_media_slot(filename: str, degrees_cw: int) -> tuple[str, int, int]:
    """Rotate a stored media file clockwise; copy to a new file if shared across scenes."""
    src_path = config.MEDIA_DIR / filename
    if db.count_media_references(filename) > 1:
        stem = Path(filename).stem
        ext = Path(filename).suffix
        new_name = f"{stem}_r{uuid.uuid4().hex[:6]}{ext}"
        dest_path = config.MEDIA_DIR / new_name
        w, h = stereo_engine.rotate_image_file_cw(src_path, degrees_cw, dest_path)
        return new_name, w, h
    w, h = stereo_engine.rotate_image_file_cw(src_path, degrees_cw)
    return filename, w, h


def _apply_scene_rotation(
    scene: dict[str, Any],
    degrees_cw: int,
    *,
    swap_lr_on_180: bool = False,
) -> dict[str, Any]:
    deg = int(degrees_cw) % 360
    if deg not in {90, 180, 270}:
        raise ValueError(f"Rotation must be 90, 180, or 270 degrees (got {degrees_cw}).")

    left_file = scene["left_filename"]
    right_file = scene["right_filename"]
    new_left, w_l, h_l = _rotate_media_slot(left_file, deg)
    new_right, _, _ = (
        (new_left, w_l, h_l)
        if right_file == left_file
        else _rotate_media_slot(right_file, deg)
    )
    next_version = int(scene.get("media_version") or 0) + 1
    updated = db.update_scene(
        scene["id"],
        left_filename=new_left,
        right_filename=new_right,
        width=w_l,
        height=h_l,
        media_version=next_version,
        offset_x=0,
        offset_y=0,
        rotation_deg=0.0,
    )
    if swap_lr_on_180 and deg == 180 and updated is not None:
        swapped = db.swap_scene_lr(scene["id"])
        if swapped is not None:
            updated = swapped
    return updated if updated is not None else scene


def _serialize_unpaired(item: dict[str, Any]) -> dict[str, Any]:
    prefix = _current_root_path.get()
    return {
        **item,
        "url": f"{prefix}/unpaired/{item['filename']}",
    }


def _move_to_media(src_path: Path, filename: str) -> str:
    config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    candidate = Path(filename).name
    dest = config.MEDIA_DIR / candidate
    if dest.exists():
        stem = Path(candidate).stem
        ext = Path(candidate).suffix
        candidate = f"{stem}_{uuid.uuid4().hex[:8]}{ext}"
        dest = config.MEDIA_DIR / candidate
    shutil.move(str(src_path), str(dest))
    return candidate


def _process_bulk_directory(
    file_entries: list[tuple[Path, str, str]],
    *,
    run_id: str,
    source_name: str,
    skipped_duplicates: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    run_logs: list[dict[str, Any]] = []
    settings = db.get_settings()

    run_logs.append(
        log_step(
            source_name,
            f"Starting bulk processing for {len(file_entries)} new image(s)",
            run_id=run_id,
            details={"files": [name for _, name, _ in file_entries]},
        )
    )

    infos: list[stereo_engine.ImageInfo] = []
    for path, orig_name, file_hash in file_entries:
        try:
            info = stereo_engine.load_image_info(
                path, orig_name, sha256=file_hash, run_id=run_id
            )
            infos.append(info)
        except Exception as exc:
            run_logs.append(
                log_step(
                    "IMAGE_LOAD",
                    f"Skipping unreadable image '{orig_name}': {exc}",
                    run_id=run_id,
                    level="ERROR",
                )
            )

    groups, unpaired = stereo_engine.group_scenes(infos, settings, run_id=run_id)

    created_scenes: list[dict[str, Any]] = []
    for group in groups:
        left_info: stereo_engine.ImageInfo = group["left"]
        right_info: stereo_engine.ImageInfo = group["right"]

        left_stored, w_l, h_l = stereo_engine.save_normalized_image(
            left_info.path, config.MEDIA_DIR, left_info.original_name
        )
        right_stored, _, _ = stereo_engine.save_normalized_image(
            right_info.path, config.MEDIA_DIR, right_info.original_name
        )
        left_orig_name = left_info.original_name
        right_orig_name = right_info.original_name
        left_ts = left_info.exif_timestamp.isoformat() if left_info.exif_timestamp else None
        right_ts = right_info.exif_timestamp.isoformat() if right_info.exif_timestamp else None
        left_sha = left_info.sha256
        right_sha = right_info.sha256
        media_version = 0

        if settings.get("auto_rotate_sky_up"):
            sky = stereo_engine.estimate_sky_up_rotation(
                config.MEDIA_DIR / left_stored,
                config.MEDIA_DIR / right_stored,
                run_id=run_id,
            )
            rot_cw = int(sky["rotate_cw"])
            if rot_cw in {90, 180, 270}:
                w_l, h_l = stereo_engine.rotate_image_file_cw(
                    config.MEDIA_DIR / left_stored, rot_cw
                )
                stereo_engine.rotate_image_file_cw(config.MEDIA_DIR / right_stored, rot_cw)
                media_version = 1
                if rot_cw == 180:
                    left_stored, right_stored = right_stored, left_stored
                    left_orig_name, right_orig_name = right_orig_name, left_orig_name
                    left_ts, right_ts = right_ts, left_ts
                    left_sha, right_sha = right_sha, left_sha

        scene = db.create_scene(
            label=group["label"],
            caption="",
            left_filename=left_stored,
            right_filename=right_stored,
            left_original_name=left_orig_name,
            right_original_name=right_orig_name,
            offset_x=0,
            offset_y=0,
            rotation_deg=0.0,
            width=w_l,
            height=h_l,
            similarity_score=group["similarity_score"],
            time_diff_seconds=group["time_diff_seconds"],
            lr_confidence=group["lr_confidence"],
            lr_method=group["lr_method"],
            left_taken_at=left_ts,
            right_taken_at=right_ts,
            left_sha256=left_sha,
            right_sha256=right_sha,
        )
        if media_version > 0:
            scene = db.update_scene(scene["id"], media_version=media_version) or scene
        created_scenes.append(_serialize_scene(scene))
        run_logs.append(
            log_step(
                "DB_SAVE",
                (
                    f"Saved scene #{scene['id']} '{scene['label']}' "
                    f"(L={left_stored}, R={right_stored})"
                ),
                run_id=run_id,
                details={
                    "scene_id": scene["id"],
                    "left_filename": left_stored,
                    "right_filename": right_stored,
                },
            )
        )

    unpaired_items: list[dict[str, Any]] = []
    for u_info in unpaired:
        u_stored, w_u, h_u = stereo_engine.save_normalized_image(
            u_info.path, config.UNPAIRED_DIR, u_info.original_name
        )
        u_ts = u_info.exif_timestamp or u_info.timestamp
        u_row = db.create_unpaired_image(
            filename=u_stored,
            original_name=u_info.original_name,
            sha256=u_info.sha256,
            width=w_u,
            height=h_u,
            taken_at=u_ts.isoformat() if u_ts else None,
        )
        unpaired_items.append(_serialize_unpaired(u_row))
        run_logs.append(
            log_step(
                "UNPAIRED_STAGE",
                f"Saved unpaired image '{u_info.original_name}' to staging queue (#{u_row['id']})",
                run_id=run_id,
                details={"unpaired_id": u_row["id"], "filename": u_stored},
            )
        )

    dups = skipped_duplicates or []
    run_logs.append(
        log_step(
            source_name,
            (
                f"Completed bulk run: {len(created_scenes)} scene(s) created, "
                f"{len(unpaired_items)} staged unpaired, {len(dups)} duplicate(s) skipped"
            ),
            run_id=run_id,
            details={
                "created_count": len(created_scenes),
                "unpaired": [u.original_name for u in unpaired],
                "skipped_duplicates": dups,
            },
        )
    )

    all_run_logs = list(reversed(db.list_logs(limit=300, run_id=run_id)))
    return {
        "run_id": run_id,
        "created_scenes": created_scenes,
        "unpaired": [u.original_name for u in unpaired],
        "unpaired_items": unpaired_items,
        "skipped_duplicates": dups,
        "logs": all_run_logs if all_run_logs else run_logs,
    }


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(config.STATIC_DIR / "index.html"))


@app.get("/favicon.ico")
async def favicon() -> FileResponse:
    return FileResponse(str(config.STATIC_DIR / "assets" / "favicon.png"), media_type="image/png")


@app.get("/media/{filename}")
async def serve_media(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    target = config.MEDIA_DIR / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Media file not found.")
    return FileResponse(
        str(target),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/unpaired/{filename}")
async def serve_unpaired(filename: str) -> FileResponse:
    safe_name = Path(filename).name
    target = config.UNPAIRED_DIR / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Unpaired media file not found.")
    return FileResponse(
        str(target),
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "db_path": str(config.DB_PATH)}


@app.post("/api/upload/bulk")
def upload_bulk(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    run_id = uuid.uuid4().hex[:10]
    temp_dir = config.TEMP_UPLOAD_DIR / run_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        staged: list[tuple[Path, str, str]] = []
        skipped_duplicates: list[dict[str, str]] = []
        supported_count = 0

        for idx, upload in enumerate(files):
            orig_name = Path(upload.filename or f"upload_{idx}.jpg").name
            if not _is_allowed_image(orig_name):
                log_step(
                    "UPLOAD_BULK",
                    f"Rejected unsupported file '{orig_name}'",
                    run_id=run_id,
                    level="WARNING",
                )
                continue
            supported_count += 1
            dest = temp_dir / f"{idx:03d}_{orig_name}"
            with dest.open("wb") as out:
                shutil.copyfileobj(upload.file, out)
            file_hash = stereo_engine.compute_file_sha256(dest)
            staged.append((dest, orig_name, file_hash))

        if supported_count == 0:
            raise HTTPException(
                status_code=400,
                detail="No supported image files found (.jpg, .jpeg, .png, .webp).",
            )

        existing_hashes = db.find_existing_checksums({h for _, _, h in staged})
        seen_in_batch: set[str] = set()
        entries: list[tuple[Path, str, str]] = []

        for dest, orig_name, file_hash in staged:
            if file_hash in existing_hashes:
                dest.unlink(missing_ok=True)
                skipped_duplicates.append(
                    {"filename": orig_name, "reason": "already_exists"}
                )
                log_step(
                    "DUPLICATE_SKIP",
                    f"Skipped '{orig_name}' (checksum already exists in library)",
                    run_id=run_id,
                    details={"filename": orig_name, "sha256": file_hash[:12]},
                )
                continue
            if file_hash in seen_in_batch:
                dest.unlink(missing_ok=True)
                skipped_duplicates.append(
                    {"filename": orig_name, "reason": "duplicate_in_batch"}
                )
                log_step(
                    "DUPLICATE_SKIP",
                    f"Skipped '{orig_name}' (duplicate within uploaded batch)",
                    run_id=run_id,
                    details={"filename": orig_name, "sha256": file_hash[:12]},
                )
                continue
            seen_in_batch.add(file_hash)
            entries.append((dest, orig_name, file_hash))
            log_step(
                "UPLOAD_BULK",
                f"Staged uploaded file '{orig_name}' in temp dir",
                run_id=run_id,
                details={"temp_path": str(dest), "sha256": file_hash[:12]},
            )

        if not entries:
            all_run_logs = list(reversed(db.list_logs(limit=200, run_id=run_id)))
            return {
                "run_id": run_id,
                "created_scenes": [],
                "unpaired": [],
                "unpaired_items": [],
                "skipped_duplicates": skipped_duplicates,
                "logs": all_run_logs,
            }

        return _process_bulk_directory(
            entries,
            run_id=run_id,
            source_name="UPLOAD_BULK",
            skipped_duplicates=skipped_duplicates,
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        log_step("CLEANUP", f"Removed temp upload directory for run {run_id}", run_id=run_id)


@app.post("/api/upload/sequential")
def upload_sequential(
    left_file: UploadFile = File(...),
    right_file: UploadFile = File(...),
    label: str = Form(""),
    caption: str = Form(""),
) -> dict[str, Any]:
    left_orig = Path(left_file.filename or "left.jpg").name
    right_orig = Path(right_file.filename or "right.jpg").name
    if not (_is_allowed_image(left_orig) and _is_allowed_image(right_orig)):
        raise HTTPException(
            status_code=400,
            detail="Both left and right files must be supported images (.jpg, .jpeg, .png, .webp).",
        )

    run_id = uuid.uuid4().hex[:10]
    temp_dir = config.TEMP_UPLOAD_DIR / run_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        left_temp = temp_dir / f"left_{left_orig}"
        right_temp = temp_dir / f"right_{right_orig}"
        with left_temp.open("wb") as out_l:
            shutil.copyfileobj(left_file.file, out_l)
        with right_temp.open("wb") as out_r:
            shutil.copyfileobj(right_file.file, out_r)

        left_hash = stereo_engine.compute_file_sha256(left_temp)
        right_hash = stereo_engine.compute_file_sha256(right_temp)
        if left_hash == right_hash:
            log_step(
                "DUPLICATE_SKIP",
                "Rejected sequential upload: Left and Right images are identical",
                run_id=run_id,
                level="WARNING",
            )
            raise HTTPException(
                status_code=400,
                detail="Left and Right images cannot be identical files.",
            )

        existing_hashes = db.find_existing_checksums({left_hash, right_hash})
        if existing_hashes:
            dups = [
                name
                for name, h in ((left_orig, left_hash), (right_orig, right_hash))
                if h in existing_hashes
            ]
            log_step(
                "DUPLICATE_SKIP",
                f"Rejected sequential upload: duplicate checksum for {', '.join(dups)}",
                run_id=run_id,
                level="WARNING",
                details={"duplicates": dups},
            )
            raise HTTPException(
                status_code=409,
                detail=f"Image already exists in library or unpaired queue: {', '.join(dups)}.",
            )

        log_step(
            "UPLOAD_SEQUENTIAL",
            f"Staged sequential pair L='{left_orig}', R='{right_orig}'",
            run_id=run_id,
            details={"left": left_orig, "right": right_orig},
        )

        settings = db.get_settings()
        info_l = stereo_engine.load_image_info(
            left_temp, left_orig, sha256=left_hash, run_id=run_id
        )
        info_r = stereo_engine.load_image_info(
            right_temp, right_orig, sha256=right_hash, run_id=run_id
        )
        sim = stereo_engine.compute_pair_similarity(
            info_l, info_r, settings, run_id=run_id, require_valid=False
        )

        left_stored, w_l, h_l = stereo_engine.save_normalized_image(
            left_temp, config.MEDIA_DIR, left_orig
        )
        right_stored, _, _ = stereo_engine.save_normalized_image(
            right_temp, config.MEDIA_DIR, right_orig
        )
        left_ts = info_l.exif_timestamp.isoformat() if info_l.exif_timestamp else None
        right_ts = info_r.exif_timestamp.isoformat() if info_r.exif_timestamp else None
        media_version = 0

        if settings.get("auto_rotate_sky_up"):
            sky = stereo_engine.estimate_sky_up_rotation(
                config.MEDIA_DIR / left_stored,
                config.MEDIA_DIR / right_stored,
                run_id=run_id,
            )
            rot_cw = int(sky["rotate_cw"])
            if rot_cw in {90, 180, 270}:
                w_l, h_l = stereo_engine.rotate_image_file_cw(
                    config.MEDIA_DIR / left_stored, rot_cw
                )
                stereo_engine.rotate_image_file_cw(config.MEDIA_DIR / right_stored, rot_cw)
                media_version = 1
                if rot_cw == 180:
                    left_stored, right_stored = right_stored, left_stored
                    left_orig, right_orig = right_orig, left_orig
                    left_ts, right_ts = right_ts, left_ts
                    left_hash, right_hash = right_hash, left_hash

        existing_count = len(db.list_scenes())
        final_label = label.strip() or f"Scene {existing_count + 1:03d}"

        scene = db.create_scene(
            label=final_label,
            caption=caption.strip(),
            left_filename=left_stored,
            right_filename=right_stored,
            left_original_name=left_orig,
            right_original_name=right_orig,
            offset_x=0,
            offset_y=0,
            rotation_deg=0.0,
            width=w_l,
            height=h_l,
            similarity_score=sim["combined_score"],
            time_diff_seconds=sim["dt_seconds"],
            lr_confidence=1.0,
            lr_method="manual_sequential",
            left_taken_at=left_ts,
            right_taken_at=right_ts,
            left_sha256=left_hash,
            right_sha256=right_hash,
        )
        if media_version > 0:
            scene = db.update_scene(scene["id"], media_version=media_version) or scene

        log_step(
            "DB_SAVE",
            f"Saved sequential scene #{scene['id']} '{scene['label']}'",
            run_id=run_id,
            details={
                "scene_id": scene["id"],
                "left_filename": left_stored,
                "right_filename": right_stored,
                "similarity_score": sim["combined_score"],
            },
        )

        all_run_logs = list(reversed(db.list_logs(limit=200, run_id=run_id)))
        return {
            "run_id": run_id,
            "scene": _serialize_scene(scene),
            "logs": all_run_logs,
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        log_step("CLEANUP", f"Removed temp upload directory for run {run_id}", run_id=run_id)


@app.get("/api/unpaired")
async def get_unpaired_items() -> dict[str, Any]:
    items = [_serialize_unpaired(item) for item in db.list_unpaired_images()]
    return {"items": items}


@app.post("/api/unpaired/pair")
def pair_unpaired_endpoint(payload: UnpairedPairPayload) -> dict[str, Any]:
    if payload.left_id == payload.right_id:
        raise HTTPException(status_code=400, detail="Left and Right images must be different.")

    left_item = db.get_unpaired_image(payload.left_id)
    right_item = db.get_unpaired_image(payload.right_id)
    if left_item is None or right_item is None:
        raise HTTPException(status_code=404, detail="Selected unpaired image not found.")

    left_src = config.UNPAIRED_DIR / left_item["filename"]
    right_src = config.UNPAIRED_DIR / right_item["filename"]
    if not (left_src.is_file() and right_src.is_file()):
        raise HTTPException(status_code=404, detail="Unpaired image file missing on disk.")

    run_id = uuid.uuid4().hex[:10]
    settings = db.get_settings()
    info_l = stereo_engine.load_image_info(
        left_src, left_item["original_name"], sha256=left_item["sha256"], run_id=run_id
    )
    info_r = stereo_engine.load_image_info(
        right_src, right_item["original_name"], sha256=right_item["sha256"], run_id=run_id
    )
    sim = stereo_engine.compute_pair_similarity(
        info_l, info_r, settings, run_id=run_id, require_valid=False
    )

    left_stored = _move_to_media(left_src, left_item["filename"])
    right_stored = _move_to_media(right_src, right_item["filename"])

    existing_count = len(db.list_scenes())
    final_label = payload.label.strip() or f"Scene {existing_count + 1:03d}"

    scene = db.create_scene(
        label=final_label,
        caption=payload.caption.strip(),
        left_filename=left_stored,
        right_filename=right_stored,
        left_original_name=left_item["original_name"],
        right_original_name=right_item["original_name"],
        offset_x=0,
        offset_y=0,
        rotation_deg=0.0,
        width=left_item["width"],
        height=left_item["height"],
        similarity_score=sim["combined_score"],
        time_diff_seconds=sim["dt_seconds"],
        lr_confidence=1.0,
        lr_method="manual_unpaired",
        left_taken_at=left_item["taken_at"],
        right_taken_at=right_item["taken_at"],
        left_sha256=left_item["sha256"],
        right_sha256=right_item["sha256"],
    )

    db.delete_unpaired_image(left_item["id"])
    db.delete_unpaired_image(right_item["id"])

    log_step(
        "UNPAIRED_PAIR",
        f"Paired unpaired #{left_item['id']} + #{right_item['id']} into scene #{scene['id']} '{scene['label']}'",
        run_id=run_id,
        details={"scene_id": scene["id"], "left_id": left_item["id"], "right_id": right_item["id"]},
    )
    return {"scene": _serialize_scene(scene), "run_id": run_id}


@app.post("/api/unpaired/reprocess")
def reprocess_unpaired_endpoint() -> dict[str, Any]:
    items = db.list_unpaired_images()
    if len(items) < 2:
        return {
            "run_id": uuid.uuid4().hex[:10],
            "created_scenes": [],
            "remaining_unpaired": [_serialize_unpaired(i) for i in items],
            "logs": [],
        }

    run_id = uuid.uuid4().hex[:10]
    settings = db.get_settings()
    infos: list[stereo_engine.ImageInfo] = []
    item_by_sha: dict[str, dict[str, Any]] = {}

    for item in items:
        src = config.UNPAIRED_DIR / item["filename"]
        if not src.is_file():
            continue
        info = stereo_engine.load_image_info(
            src, item["original_name"], sha256=item["sha256"], run_id=run_id
        )
        infos.append(info)
        item_by_sha[item["sha256"]] = item

    groups, _ = stereo_engine.group_scenes(infos, settings, run_id=run_id)
    created_scenes: list[dict[str, Any]] = []

    for group in groups:
        left_info: stereo_engine.ImageInfo = group["left"]
        right_info: stereo_engine.ImageInfo = group["right"]
        left_item = item_by_sha[left_info.sha256]
        right_item = item_by_sha[right_info.sha256]

        left_stored = _move_to_media(left_info.path, left_item["filename"])
        right_stored = _move_to_media(right_info.path, right_item["filename"])

        scene = db.create_scene(
            label=group["label"],
            caption="",
            left_filename=left_stored,
            right_filename=right_stored,
            left_original_name=left_item["original_name"],
            right_original_name=right_item["original_name"],
            offset_x=0,
            offset_y=0,
            rotation_deg=0.0,
            width=left_item["width"],
            height=left_item["height"],
            similarity_score=group["similarity_score"],
            time_diff_seconds=group["time_diff_seconds"],
            lr_confidence=group["lr_confidence"],
            lr_method=group["lr_method"],
            left_taken_at=left_item["taken_at"],
            right_taken_at=right_item["taken_at"],
            left_sha256=left_item["sha256"],
            right_sha256=right_item["sha256"],
        )
        db.delete_unpaired_image(left_item["id"])
        db.delete_unpaired_image(right_item["id"])
        created_scenes.append(_serialize_scene(scene))

    remaining = [_serialize_unpaired(i) for i in db.list_unpaired_images()]
    log_step(
        "UNPAIRED_PAIR",
        f"Reprocessed unpaired queue: {len(created_scenes)} scene(s) formed, {len(remaining)} remaining",
        run_id=run_id,
    )
    all_run_logs = list(reversed(db.list_logs(limit=200, run_id=run_id)))
    return {
        "run_id": run_id,
        "created_scenes": created_scenes,
        "remaining_unpaired": remaining,
        "logs": all_run_logs,
    }


@app.delete("/api/unpaired/{item_id}")
async def delete_unpaired_endpoint(item_id: int) -> dict[str, Any]:
    deleted = db.delete_unpaired_image(item_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Unpaired item not found.")
    target = config.UNPAIRED_DIR / deleted["filename"]
    if target.is_file():
        target.unlink()
    log_step(
        "UNPAIRED_DELETE",
        f"Removed unpaired image #{item_id} '{deleted['original_name']}'",
        details={"unpaired_id": item_id, "original_name": deleted["original_name"]},
    )
    return {"deleted_id": item_id}


@app.get("/api/scenes")
async def get_scenes() -> dict[str, Any]:
    settings = db.get_settings()
    scenes = [_serialize_scene(s) for s in db.list_scenes()]
    return {
        "viewing_mode": settings.get("viewing_mode", "parallel"),
        "reference_width_px": int(settings.get("reference_width_px", 1000)),
        "scenes": scenes,
    }


@app.post("/api/scenes/auto-align-all")
def auto_align_all_scenes() -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:10]
    settings = db.get_settings()
    ref_width = int(settings.get("reference_width_px", 1000))
    scenes = db.list_scenes()

    log_step(
        "AUTO_ALIGN_ALL",
        f"Starting batch auto-alignment for {len(scenes)} scene(s)",
        run_id=run_id,
        details={"scene_count": len(scenes)},
    )

    updated_count = 0
    for scene in scenes:
        left_path = config.MEDIA_DIR / scene["left_filename"]
        right_path = config.MEDIA_DIR / scene["right_filename"]
        if not (left_path.exists() and right_path.exists()):
            log_step(
                "AUTO_ALIGN_ALL",
                f"Skipped scene #{scene['id']} (media missing on disk)",
                run_id=run_id,
                level="WARNING",
            )
            continue
        offset_x, offset_y, rotation_deg = stereo_engine.estimate_alignment_offset(
            left_path, right_path, reference_width=ref_width, run_id=run_id
        )
        db.update_scene(
            scene["id"],
            offset_x=offset_x,
            offset_y=offset_y,
            rotation_deg=rotation_deg,
        )
        updated_count += 1

    log_step(
        "AUTO_ALIGN_ALL",
        f"Completed batch auto-alignment: {updated_count} scene(s) updated",
        run_id=run_id,
        details={"updated_count": updated_count},
    )
    return {
        "run_id": run_id,
        "updated_count": updated_count,
        "scenes": [_serialize_scene(s) for s in db.list_scenes()],
    }


@app.post("/api/scenes/auto-rotate-sky-all")
def auto_rotate_sky_all_scenes() -> dict[str, Any]:
    scenes = db.list_scenes()
    run_id = uuid.uuid4().hex[:10]
    rotated_count = 0

    for scene in scenes:
        left_path = config.MEDIA_DIR / scene["left_filename"]
        right_path = config.MEDIA_DIR / scene["right_filename"]
        if not (left_path.exists() and right_path.exists()):
            log_step(
                "AUTO_ROTATE_SKY_ALL",
                f"Skipped scene #{scene['id']} (media missing on disk)",
                run_id=run_id,
                level="WARNING",
            )
            continue
        sky = stereo_engine.estimate_sky_up_rotation(left_path, right_path, run_id=run_id)
        rot_cw = int(sky["rotate_cw"])
        if rot_cw in {90, 180, 270}:
            _apply_scene_rotation(scene, rot_cw, swap_lr_on_180=True)
            rotated_count += 1

    log_step(
        "AUTO_ROTATE_SKY_ALL",
        f"Completed batch sky-up auto-rotation: {rotated_count}/{len(scenes)} scene(s) rotated",
        run_id=run_id,
        details={"rotated_count": rotated_count, "scene_count": len(scenes)},
    )
    return {
        "run_id": run_id,
        "rotated_count": rotated_count,
        "scenes": [_serialize_scene(s) for s in db.list_scenes()],
    }


@app.post("/api/scenes/reset-all")
async def reset_all_scenes() -> dict[str, Any]:
    scenes = db.reset_all_offsets()
    log_step(
        "RESET_ALL",
        f"Reset alignment offsets to (0, 0) for {len(scenes)} scene(s)",
        details={"updated_count": len(scenes)},
    )
    return {
        "updated_count": len(scenes),
        "scenes": [_serialize_scene(s) for s in scenes],
    }


@app.post("/api/scenes/reorder")
async def reorder_scenes_endpoint(payload: ReorderPayload) -> dict[str, Any]:
    scenes = db.reorder_scenes(payload.scene_ids)
    log_step(
        "SCENE_REORDER",
        f"Updated manual display order for {len(scenes)} scene(s)",
        details={"scene_ids": payload.scene_ids},
    )
    return {"scenes": [_serialize_scene(s) for s in scenes]}


@app.post("/api/scenes/sort-by-exif")
async def sort_scenes_by_exif_endpoint(payload: SortExifPayload) -> dict[str, Any]:
    direction = payload.direction.lower().strip()
    if direction not in {"asc", "desc"}:
        raise HTTPException(status_code=400, detail="direction must be 'asc' or 'desc'.")
    scenes = db.sort_scenes_by_left_exif(direction)
    log_step(
        "SCENE_SORT_EXIF",
        f"Sorted {len(scenes)} scene(s) by Left image EXIF time ({direction})",
        details={"direction": direction, "scene_count": len(scenes)},
    )
    return {
        "direction": direction,
        "scenes": [_serialize_scene(s) for s in scenes],
    }


@app.patch("/api/scenes/{scene_id}")
async def patch_scene(scene_id: int, payload: SceneUpdatePayload) -> dict[str, Any]:
    existing = db.get_scene(scene_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    clean_label = payload.label.strip() if payload.label is not None else None
    if clean_label is not None and not clean_label:
        raise HTTPException(status_code=400, detail="Scene label cannot be empty.")

    updated = db.update_scene(
        scene_id,
        label=clean_label,
        caption=payload.caption,
        offset_x=payload.offset_x,
        offset_y=payload.offset_y,
        rotation_deg=payload.rotation_deg,
    )
    log_step(
        "SCENE_UPDATE",
        f"Updated scene #{scene_id} '{updated['label']}'",
        details={
            "scene_id": scene_id,
            "label": updated["label"],
            "caption": updated["caption"],
            "offset_x": updated["offset_x"],
            "offset_y": updated["offset_y"],
            "rotation_deg": updated.get("rotation_deg", 0.0),
        },
    )
    return {"scene": _serialize_scene(updated)}


@app.post("/api/scenes/{scene_id}/toggle-lr")
async def toggle_scene_lr(scene_id: int) -> dict[str, Any]:
    updated = db.swap_scene_lr(scene_id)
    if updated is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    log_step(
        "LR_TOGGLE",
        (
            f"Swapped L/R on scene #{scene_id}: "
            f"L='{updated['left_filename']}', R='{updated['right_filename']}'"
        ),
        details={
            "scene_id": scene_id,
            "left_filename": updated["left_filename"],
            "right_filename": updated["right_filename"],
            "offset_x": updated["offset_x"],
            "offset_y": updated["offset_y"],
            "rotation_deg": updated.get("rotation_deg", 0.0),
        },
    )
    return {"scene": _serialize_scene(updated)}


@app.post("/api/scenes/{scene_id}/auto-align")
def auto_align_scene(scene_id: int) -> dict[str, Any]:
    scene = db.get_scene(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    left_path = config.MEDIA_DIR / scene["left_filename"]
    right_path = config.MEDIA_DIR / scene["right_filename"]
    if not (left_path.exists() and right_path.exists()):
        raise HTTPException(status_code=404, detail="Scene media files missing on disk.")

    run_id = uuid.uuid4().hex[:10]
    settings = db.get_settings()
    ref_width = int(settings.get("reference_width_px", 1000))
    offset_x, offset_y, rotation_deg = stereo_engine.estimate_alignment_offset(
        left_path, right_path, reference_width=ref_width, run_id=run_id
    )
    updated = db.update_scene(
        scene_id,
        offset_x=offset_x,
        offset_y=offset_y,
        rotation_deg=rotation_deg,
    )
    return {"scene": _serialize_scene(updated), "run_id": run_id}


@app.post("/api/scenes/{scene_id}/rotate")
def rotate_scene_endpoint(
    scene_id: int,
    payload: RotateScenePayload | None = None,
) -> dict[str, Any]:
    scene = db.get_scene(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    raw_deg = payload.degrees if payload is not None else 90
    deg = int(raw_deg) % 360
    if deg not in {90, 180, 270}:
        raise HTTPException(status_code=400, detail="degrees must be 90, 180, or 270 (mod 360).")

    left_path = config.MEDIA_DIR / scene["left_filename"]
    right_path = config.MEDIA_DIR / scene["right_filename"]
    if not (left_path.exists() and right_path.exists()):
        raise HTTPException(status_code=404, detail="Scene media files missing on disk.")

    updated = _apply_scene_rotation(scene, deg, swap_lr_on_180=False)
    log_step(
        "SCENE_ROTATE",
        f"Rotated scene #{scene_id} '{updated['label']}' by {deg}° CW ({updated['width']}x{updated['height']})",
        details={
            "scene_id": scene_id,
            "degrees_cw": deg,
            "width": updated["width"],
            "height": updated["height"],
            "media_version": updated.get("media_version", 0),
        },
    )
    return {"scene": _serialize_scene(updated), "rotated_cw": deg}


@app.post("/api/scenes/{scene_id}/auto-rotate-sky")
def auto_rotate_sky_scene_endpoint(scene_id: int) -> dict[str, Any]:
    scene = db.get_scene(scene_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    left_path = config.MEDIA_DIR / scene["left_filename"]
    right_path = config.MEDIA_DIR / scene["right_filename"]
    if not (left_path.exists() and right_path.exists()):
        raise HTTPException(status_code=404, detail="Scene media files missing on disk.")

    run_id = uuid.uuid4().hex[:10]
    sky = stereo_engine.estimate_sky_up_rotation(left_path, right_path, run_id=run_id)
    rot_cw = int(sky["rotate_cw"])
    swapped_lr = False
    if rot_cw in {90, 180, 270}:
        updated = _apply_scene_rotation(scene, rot_cw, swap_lr_on_180=True)
        swapped_lr = rot_cw == 180
    else:
        updated = scene

    return {
        "scene": _serialize_scene(updated),
        "rotated_cw": rot_cw,
        "confidence": sky["confidence"],
        "scores": sky["scores"],
        "baseline_axis": sky["baseline_axis"],
        "swapped_lr": swapped_lr,
        "run_id": run_id,
    }


@app.delete("/api/scenes/{scene_id}")
async def remove_scene(scene_id: int) -> dict[str, Any]:
    deleted = db.delete_scene(scene_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Scene not found.")

    for fname in {deleted["left_filename"], deleted["right_filename"]}:
        if db.count_media_references(fname) == 0:
            media_path = config.MEDIA_DIR / fname
            if media_path.exists():
                media_path.unlink()

    log_step(
        "SCENE_DELETE",
        f"Deleted scene #{scene_id} '{deleted['label']}'",
        details={"scene_id": scene_id, "label": deleted["label"]},
    )
    return {"deleted_id": scene_id}


@app.get("/api/settings")
async def read_settings() -> dict[str, Any]:
    return {"settings": db.get_settings()}


@app.patch("/api/settings")
async def patch_settings(payload: SettingsUpdatePayload) -> dict[str, Any]:
    updates = payload.model_dump(exclude_none=True)
    if "viewing_mode" in updates and updates["viewing_mode"] not in {"parallel", "cross"}:
        raise HTTPException(
            status_code=400, detail="viewing_mode must be 'parallel' or 'cross'."
        )

    settings = db.update_settings(updates)
    log_step(
        "SETTINGS_UPDATE",
        f"Updated gallery settings: {updates}",
        details={"updates": updates, "settings": settings},
    )
    return {"settings": settings}


@app.post("/api/settings/reset")
async def reset_settings_endpoint() -> dict[str, Any]:
    settings = db.reset_settings()
    log_step(
        "SETTINGS_RESET",
        "Reset gallery and matching settings to best defaults",
        details={"settings": settings},
    )
    return {"settings": settings}


@app.get("/api/logs")
async def get_logs(
    limit: int = Query(default=200, ge=1, le=1000),
    stage: str | None = Query(default=None),
    run_id: str | None = Query(default=None),
) -> dict[str, Any]:
    logs = db.list_logs(limit=limit, stage=stage or None, run_id=run_id or None)
    return {"logs": logs}


@app.delete("/api/logs")
async def wipe_logs() -> dict[str, Any]:
    deleted_count = db.clear_logs()
    return {"deleted_count": deleted_count}
