"""FastAPI backend for Stereoscapes stereo photo management & viewing gallery."""

from __future__ import annotations

import shutil
import uuid
from contextlib import asynccontextmanager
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


app = FastAPI(title="Stereoscapes", version="0.1.0", lifespan=lifespan)

config.ensure_directories()
config.STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.middleware("http")
async def add_no_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


class SceneUpdatePayload(BaseModel):
    label: str | None = None
    caption: str | None = None
    offset_x: int | None = Field(default=None, ge=-300, le=300)
    offset_y: int | None = Field(default=None, ge=-300, le=300)


class SettingsUpdatePayload(BaseModel):
    viewing_mode: str | None = None
    max_time_window_sec: float | None = Field(default=None, ge=5.0, le=86400.0)
    time_priority_weight: float | None = Field(default=None, ge=0.0, le=1.0)
    min_visual_similarity: float | None = Field(default=None, ge=0.0, le=1.0)
    reference_width_px: int | None = Field(default=None, ge=200, le=4000)
    animations_enabled: bool | None = None


class ReorderPayload(BaseModel):
    scene_ids: list[int]


class SortExifPayload(BaseModel):
    direction: str = "asc"


def _is_allowed_image(filename: str) -> bool:
    return Path(filename).suffix.lower() in config.ALLOWED_IMAGE_EXTENSIONS


def _serialize_scene(scene: dict[str, Any]) -> dict[str, Any]:
    return {
        **scene,
        "left_url": f"/media/{scene['left_filename']}",
        "right_url": f"/media/{scene['right_filename']}",
    }


def _process_bulk_directory(
    temp_dir: Path,
    file_entries: list[tuple[Path, str]],
    *,
    run_id: str,
    source_name: str,
) -> dict[str, Any]:
    run_logs: list[dict[str, Any]] = []
    settings = db.get_settings()

    run_logs.append(
        log_step(
            source_name,
            f"Starting bulk processing for {len(file_entries)} image(s)",
            run_id=run_id,
            details={"files": [name for _, name in file_entries]},
        )
    )

    infos: list[stereo_engine.ImageInfo] = []
    for path, orig_name in file_entries:
        try:
            info = stereo_engine.load_image_info(path, orig_name, run_id=run_id)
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

        scene = db.create_scene(
            label=group["label"],
            caption="",
            left_filename=left_stored,
            right_filename=right_stored,
            left_original_name=left_info.original_name,
            right_original_name=right_info.original_name,
            offset_x=0,
            offset_y=0,
            width=w_l,
            height=h_l,
            similarity_score=group["similarity_score"],
            time_diff_seconds=group["time_diff_seconds"],
            lr_confidence=group["lr_confidence"],
            lr_method=group["lr_method"],
            left_taken_at=(
                left_info.exif_timestamp.isoformat() if left_info.exif_timestamp else None
            ),
            right_taken_at=(
                right_info.exif_timestamp.isoformat() if right_info.exif_timestamp else None
            ),
        )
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

    run_logs.append(
        log_step(
            source_name,
            f"Completed bulk run: {len(created_scenes)} scene(s) created, {len(unpaired)} unpaired",
            run_id=run_id,
            details={
                "created_count": len(created_scenes),
                "unpaired": [u.original_name for u in unpaired],
            },
        )
    )

    all_run_logs = list(reversed(db.list_logs(limit=300, run_id=run_id)))
    return {
        "run_id": run_id,
        "created_scenes": created_scenes,
        "unpaired": [u.original_name for u in unpaired],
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
    return FileResponse(str(target))


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "db_path": str(config.DB_PATH)}


@app.get("/api/imagedump")
async def list_imagedump() -> dict[str, Any]:
    dump_dir = config.IMAGEDUMP_DIR
    if not dump_dir.exists():
        return {"directory": str(dump_dir), "files": []}

    files: list[dict[str, Any]] = []
    for entry in sorted(dump_dir.iterdir()):
        if entry.is_file() and _is_allowed_image(entry.name):
            ts, ts_source = stereo_engine.extract_timestamp(entry, entry.name)
            files.append(
                {
                    "name": entry.name,
                    "size_bytes": entry.stat().st_size,
                    "timestamp": ts.isoformat() if ts else None,
                    "timestamp_source": ts_source,
                }
            )
    return {"directory": str(dump_dir), "files": files}


@app.post("/api/upload/bulk")
async def upload_bulk(files: list[UploadFile] = File(...)) -> dict[str, Any]:
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded.")

    run_id = uuid.uuid4().hex[:10]
    temp_dir = config.TEMP_UPLOAD_DIR / run_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        entries: list[tuple[Path, str]] = []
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
            dest = temp_dir / f"{idx:03d}_{orig_name}"
            with dest.open("wb") as out:
                shutil.copyfileobj(upload.file, out)
            entries.append((dest, orig_name))
            log_step(
                "UPLOAD_BULK",
                f"Staged uploaded file '{orig_name}' in temp dir",
                run_id=run_id,
                details={"temp_path": str(dest)},
            )

        if not entries:
            raise HTTPException(
                status_code=400,
                detail="No supported image files found (.jpg, .jpeg, .png, .webp).",
            )

        return _process_bulk_directory(
            temp_dir, entries, run_id=run_id, source_name="UPLOAD_BULK"
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        log_step("CLEANUP", f"Removed temp upload directory for run {run_id}", run_id=run_id)


@app.post("/api/upload/import-dump")
async def import_imagedump() -> dict[str, Any]:
    dump_dir = config.IMAGEDUMP_DIR
    if not dump_dir.exists():
        raise HTTPException(status_code=404, detail="imagedump directory not found.")

    source_files = [
        p for p in sorted(dump_dir.iterdir()) if p.is_file() and _is_allowed_image(p.name)
    ]
    if not source_files:
        raise HTTPException(status_code=400, detail="No supported images found in imagedump/.")

    run_id = uuid.uuid4().hex[:10]
    temp_dir = config.TEMP_UPLOAD_DIR / run_id
    temp_dir.mkdir(parents=True, exist_ok=True)

    try:
        entries: list[tuple[Path, str]] = []
        for idx, src in enumerate(source_files):
            dest = temp_dir / f"{idx:03d}_{src.name}"
            shutil.copy2(src, dest)
            entries.append((dest, src.name))
            log_step(
                "IMPORT_DUMP",
                f"Copied '{src.name}' from imagedump/ into temp staging dir",
                run_id=run_id,
                details={"temp_path": str(dest)},
            )

        return _process_bulk_directory(
            temp_dir, entries, run_id=run_id, source_name="IMPORT_DUMP"
        )
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        log_step("CLEANUP", f"Removed temp upload directory for run {run_id}", run_id=run_id)


@app.post("/api/upload/sequential")
async def upload_sequential(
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

        log_step(
            "UPLOAD_SEQUENTIAL",
            f"Staged sequential pair L='{left_orig}', R='{right_orig}'",
            run_id=run_id,
            details={"left": left_orig, "right": right_orig},
        )

        settings = db.get_settings()
        info_l = stereo_engine.load_image_info(left_temp, left_orig, run_id=run_id)
        info_r = stereo_engine.load_image_info(right_temp, right_orig, run_id=run_id)
        sim = stereo_engine.compute_pair_similarity(
            info_l, info_r, settings, run_id=run_id, require_valid=False
        )

        left_stored, w_l, h_l = stereo_engine.save_normalized_image(
            left_temp, config.MEDIA_DIR, left_orig
        )
        right_stored, _, _ = stereo_engine.save_normalized_image(
            right_temp, config.MEDIA_DIR, right_orig
        )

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
            width=w_l,
            height=h_l,
            similarity_score=sim["combined_score"],
            time_diff_seconds=sim["dt_seconds"],
            lr_confidence=1.0,
            lr_method="manual_sequential",
            left_taken_at=info_l.exif_timestamp.isoformat() if info_l.exif_timestamp else None,
            right_taken_at=info_r.exif_timestamp.isoformat() if info_r.exif_timestamp else None,
        )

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
async def auto_align_all_scenes() -> dict[str, Any]:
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
        offset_x, offset_y = stereo_engine.estimate_alignment_offset(
            left_path, right_path, reference_width=ref_width, run_id=run_id
        )
        db.update_scene(scene["id"], offset_x=offset_x, offset_y=offset_y)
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
        },
    )
    return {"scene": _serialize_scene(updated)}


@app.post("/api/scenes/{scene_id}/auto-align")
async def auto_align_scene(scene_id: int) -> dict[str, Any]:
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
    offset_x, offset_y = stereo_engine.estimate_alignment_offset(
        left_path, right_path, reference_width=ref_width, run_id=run_id
    )
    updated = db.update_scene(scene_id, offset_x=offset_x, offset_y=offset_y)
    return {"scene": _serialize_scene(updated), "run_id": run_id}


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
