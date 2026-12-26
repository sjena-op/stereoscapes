"""SQLite persistence layer for Stereoscapes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app import config


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _get_db_path(db_path: Path | None = None) -> Path:
    return db_path if db_path is not None else config.DB_PATH


@contextmanager
def get_connection(db_path: Path | None = None) -> Iterator[sqlite3.Connection]:
    """Yield an open SQLite connection configured with Row factory and WAL mode."""
    target = _get_db_path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | None = None) -> None:
    """Initialize SQLite schema and seed default application settings."""
    config.ensure_directories()
    with get_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scenes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                left_filename TEXT NOT NULL,
                right_filename TEXT NOT NULL,
                left_original_name TEXT NOT NULL,
                right_original_name TEXT NOT NULL,
                offset_x INTEGER NOT NULL DEFAULT 0,
                offset_y INTEGER NOT NULL DEFAULT 0,
                rotation_deg REAL NOT NULL DEFAULT 0.0,
                media_version INTEGER NOT NULL DEFAULT 0,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                similarity_score REAL,
                time_diff_seconds REAL,
                lr_confidence REAL,
                lr_method TEXT,
                left_taken_at TEXT,
                right_taken_at TEXT,
                left_sha256 TEXT,
                right_sha256 TEXT,
                sort_order INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS unpaired_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                taken_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_unpaired_sha256 ON unpaired_images(sha256);

            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS processing_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                run_id TEXT,
                stage TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                details_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_logs_run_id ON processing_logs(run_id);
            CREATE INDEX IF NOT EXISTS idx_logs_stage ON processing_logs(stage);
            """
        )

        _migrate_and_backfill_scenes(conn)

        now = utc_now_iso()
        for key, value in config.DEFAULT_SETTINGS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(value), now),
            )


def _resolve_taken_at(stored_filename: str, original_name: str) -> str | None:
    from app import stereo_engine

    candidate = config.MEDIA_DIR / stored_filename
    if candidate.is_file():
        dt = stereo_engine.extract_capture_datetime(candidate, original_name)
        if dt is not None:
            return dt.isoformat()
    dt = stereo_engine.extract_capture_datetime(None, original_name)
    return dt.isoformat() if dt is not None else None


def _resolve_media_sha256(stored_filename: str) -> str | None:
    from app import stereo_engine

    candidate = config.MEDIA_DIR / stored_filename
    if candidate.is_file():
        return stereo_engine.compute_file_sha256(candidate)
    return None


def _prune_logs(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        DELETE FROM processing_logs
        WHERE id NOT IN (
            SELECT id FROM processing_logs ORDER BY id DESC LIMIT ?
        )
        """,
        (int(config.MAX_PROCESSING_LOGS),),
    )


def _migrate_and_backfill_scenes(conn: sqlite3.Connection) -> None:
    existing_cols = {
        row["name"] for row in conn.execute("PRAGMA table_info(scenes)").fetchall()
    }
    migrations = [
        ("rotation_deg", "REAL NOT NULL DEFAULT 0.0"),
        ("media_version", "INTEGER NOT NULL DEFAULT 0"),
        ("left_taken_at", "TEXT"),
        ("right_taken_at", "TEXT"),
        ("left_sha256", "TEXT"),
        ("right_sha256", "TEXT"),
        ("sort_order", "INTEGER"),
    ]
    for col_name, col_type in migrations:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE scenes ADD COLUMN {col_name} {col_type}")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_scenes_left_sha256 ON scenes(left_sha256)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scenes_right_sha256 ON scenes(right_sha256)")

    null_order_rows = conn.execute(
        "SELECT id FROM scenes WHERE sort_order IS NULL ORDER BY id DESC"
    ).fetchall()
    if null_order_rows:
        max_row = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) AS max_so FROM scenes WHERE sort_order IS NOT NULL"
        ).fetchone()
        next_order = int(max_row["max_so"]) + 1
        for r in null_order_rows:
            conn.execute("UPDATE scenes SET sort_order = ? WHERE id = ?", (next_order, r["id"]))
            next_order += 1

    missing_meta_rows = conn.execute(
        """
        SELECT id, left_filename, right_filename, left_original_name, right_original_name,
               left_taken_at, right_taken_at, left_sha256, right_sha256
        FROM scenes
        WHERE left_taken_at IS NULL OR right_taken_at IS NULL
           OR left_sha256 IS NULL OR right_sha256 IS NULL
        """
    ).fetchall()
    for r in missing_meta_rows:
        left_ts = r["left_taken_at"] or _resolve_taken_at(
            r["left_filename"], r["left_original_name"]
        )
        right_ts = r["right_taken_at"] or _resolve_taken_at(
            r["right_filename"], r["right_original_name"]
        )
        left_sha = r["left_sha256"] or _resolve_media_sha256(r["left_filename"])
        right_sha = r["right_sha256"] or _resolve_media_sha256(r["right_filename"])
        if (
            left_ts != r["left_taken_at"]
            or right_ts != r["right_taken_at"]
            or left_sha != r["left_sha256"]
            or right_sha != r["right_sha256"]
        ):
            conn.execute(
                """
                UPDATE scenes
                SET left_taken_at = ?, right_taken_at = ?, left_sha256 = ?, right_sha256 = ?
                WHERE id = ?
                """,
                (left_ts, right_ts, left_sha, right_sha, r["id"]),
            )

    _prune_logs(conn)


def _deserialize_setting_value(key: str, raw_value: str) -> Any:
    try:
        parsed = json.loads(raw_value)
    except (json.JSONDecodeError, TypeError):
        parsed = raw_value

    default_val = config.DEFAULT_SETTINGS.get(key)
    if isinstance(default_val, bool):
        if isinstance(parsed, str):
            return parsed.strip().lower() in {"true", "1", "yes", "on"}
        return bool(parsed)
    if isinstance(default_val, float):
        return float(parsed)
    if isinstance(default_val, int):
        return int(parsed)
    return parsed


def get_settings(db_path: Path | None = None) -> dict[str, Any]:
    """Return all configurable settings merged with defaults."""
    settings = dict(config.DEFAULT_SETTINGS)
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        for row in rows:
            settings[row["key"]] = _deserialize_setting_value(row["key"], row["value"])
    return settings


def update_settings(updates: dict[str, Any], db_path: Path | None = None) -> dict[str, Any]:
    """Persist validated settings updates and return full settings dictionary."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        for key, value in updates.items():
            if key not in config.DEFAULT_SETTINGS:
                continue
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), now),
            )
    return get_settings(db_path)


def reset_settings(db_path: Path | None = None) -> dict[str, Any]:
    """Reset all configurable settings back to DEFAULT_SETTINGS."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        for key, value in config.DEFAULT_SETTINGS.items():
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), now),
            )
    return get_settings(db_path)


def _row_to_scene(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def create_scene(
    *,
    label: str,
    caption: str = "",
    left_filename: str,
    right_filename: str,
    left_original_name: str,
    right_original_name: str,
    offset_x: int = 0,
    offset_y: int = 0,
    rotation_deg: float = 0.0,
    width: int = 0,
    height: int = 0,
    similarity_score: float | None = None,
    time_diff_seconds: float | None = None,
    lr_confidence: float | None = None,
    lr_method: str | None = None,
    left_taken_at: str | None = None,
    right_taken_at: str | None = None,
    left_sha256: str | None = None,
    right_sha256: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Insert a new stereo scene and return its persisted record."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        min_row = conn.execute(
            "SELECT MIN(sort_order) AS min_so FROM scenes"
        ).fetchone()
        next_sort_order = (
            int(min_row["min_so"]) - 1 if min_row and min_row["min_so"] is not None else 0
        )
        cursor = conn.execute(
            """
            INSERT INTO scenes (
                label, caption, left_filename, right_filename,
                left_original_name, right_original_name,
                offset_x, offset_y, rotation_deg, width, height,
                similarity_score, time_diff_seconds, lr_confidence, lr_method,
                left_taken_at, right_taken_at, left_sha256, right_sha256,
                sort_order, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                label,
                caption,
                left_filename,
                right_filename,
                left_original_name,
                right_original_name,
                int(offset_x),
                int(offset_y),
                round(float(rotation_deg), 2),
                int(width),
                int(height),
                similarity_score,
                time_diff_seconds,
                lr_confidence,
                lr_method,
                left_taken_at,
                right_taken_at,
                left_sha256,
                right_sha256,
                next_sort_order,
                now,
                now,
            ),
        )
        scene_id = cursor.lastrowid
        row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        return dict(row)


def list_scenes(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Return all scenes ordered by custom sort_order ascending, then newest first."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM scenes ORDER BY COALESCE(sort_order, 0) ASC, id DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_scene(scene_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    """Return a single scene by ID or None if missing."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        return _row_to_scene(row)


def update_scene(
    scene_id: int,
    *,
    label: str | None = None,
    caption: str | None = None,
    offset_x: int | None = None,
    offset_y: int | None = None,
    rotation_deg: float | None = None,
    width: int | None = None,
    height: int | None = None,
    media_version: int | None = None,
    left_filename: str | None = None,
    right_filename: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any] | None:
    """Update editable fields on an existing scene."""
    fields: list[str] = []
    values: list[Any] = []
    if label is not None:
        fields.append("label = ?")
        values.append(label)
    if caption is not None:
        fields.append("caption = ?")
        values.append(caption)
    if offset_x is not None:
        fields.append("offset_x = ?")
        values.append(int(offset_x))
    if offset_y is not None:
        fields.append("offset_y = ?")
        values.append(int(offset_y))
    if rotation_deg is not None:
        fields.append("rotation_deg = ?")
        values.append(round(float(rotation_deg), 2))
    if width is not None:
        fields.append("width = ?")
        values.append(int(width))
    if height is not None:
        fields.append("height = ?")
        values.append(int(height))
    if media_version is not None:
        fields.append("media_version = ?")
        values.append(int(media_version))
    if left_filename is not None:
        fields.append("left_filename = ?")
        values.append(left_filename)
    if right_filename is not None:
        fields.append("right_filename = ?")
        values.append(right_filename)

    if not fields:
        return get_scene(scene_id, db_path)

    fields.append("updated_at = ?")
    values.append(utc_now_iso())
    values.append(scene_id)

    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE scenes SET {', '.join(fields)} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        return _row_to_scene(row)


def swap_scene_lr(scene_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    """Swap left and right files/metadata and negate alignment offsets & rotation."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        if row is None:
            return None
        new_ox = -int(row["offset_x"] or 0)
        new_oy = -int(row["offset_y"] or 0)
        new_rot = round(-float(row["rotation_deg"] or 0.0), 2)
        conn.execute(
            """
            UPDATE scenes
            SET left_filename = ?,
                right_filename = ?,
                left_original_name = ?,
                right_original_name = ?,
                left_taken_at = ?,
                right_taken_at = ?,
                left_sha256 = ?,
                right_sha256 = ?,
                offset_x = ?,
                offset_y = ?,
                rotation_deg = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                row["right_filename"],
                row["left_filename"],
                row["right_original_name"],
                row["left_original_name"],
                row["right_taken_at"],
                row["left_taken_at"],
                row["right_sha256"],
                row["left_sha256"],
                new_ox,
                new_oy,
                new_rot,
                now,
                scene_id,
            ),
        )
        updated = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        return _row_to_scene(updated)


def reset_all_offsets(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Reset offset_x, offset_y, and rotation_deg to 0 on all scenes."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE scenes SET offset_x = 0, offset_y = 0, rotation_deg = 0.0, updated_at = ?",
            (now,),
        )
    return list_scenes(db_path)


def reorder_scenes(scene_ids: list[int], db_path: Path | None = None) -> list[dict[str, Any]]:
    """Persist explicit display ordering for scenes."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        all_rows = conn.execute(
            "SELECT id FROM scenes ORDER BY COALESCE(sort_order, 0) ASC, id DESC"
        ).fetchall()
        existing_ids = [int(r["id"]) for r in all_rows]
        existing_set = set(existing_ids)

        ordered: list[int] = []
        seen: set[int] = set()
        for sid in scene_ids:
            if sid in existing_set and sid not in seen:
                ordered.append(sid)
                seen.add(sid)
        for sid in existing_ids:
            if sid not in seen:
                ordered.append(sid)
                seen.add(sid)

        for idx, sid in enumerate(ordered):
            conn.execute(
                "UPDATE scenes SET sort_order = ?, updated_at = ? WHERE id = ?",
                (idx, now, sid),
            )
    return list_scenes(db_path)


def sort_scenes_by_left_exif(
    direction: str = "asc", db_path: Path | None = None
) -> list[dict[str, Any]]:
    """Sort all scenes by left_taken_at EXIF time and persist sort_order."""
    order_clause = "DESC" if direction == "desc" else "ASC"
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT id FROM scenes
            ORDER BY (left_taken_at IS NULL) ASC, left_taken_at {order_clause}, id ASC
            """
        ).fetchall()
        for idx, row in enumerate(rows):
            conn.execute(
                "UPDATE scenes SET sort_order = ?, updated_at = ? WHERE id = ?",
                (idx, now, row["id"]),
            )
    return list_scenes(db_path)


def delete_scene(scene_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    """Delete a scene record and return the deleted row if it existed."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM scenes WHERE id = ?", (scene_id,)).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM scenes WHERE id = ?", (scene_id,))
        return dict(row)


def count_media_references(filename: str, db_path: Path | None = None) -> int:
    """Return number of scene slots referencing a stored media filename."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM scenes
            WHERE left_filename = ? OR right_filename = ?
            """,
            (filename, filename),
        ).fetchone()
        return int(row["cnt"])


def find_existing_checksums(
    checksums: set[str], db_path: Path | None = None
) -> set[str]:
    """Return subset of checksums already present in scenes or unpaired_images."""
    clean = [c for c in checksums if c]
    if not clean:
        return set()
    placeholders = ",".join("?" for _ in clean)
    found: set[str] = set()
    with get_connection(db_path) as conn:
        rows_l = conn.execute(
            f"SELECT left_sha256 AS sha FROM scenes WHERE left_sha256 IN ({placeholders})",
            clean,
        ).fetchall()
        rows_r = conn.execute(
            f"SELECT right_sha256 AS sha FROM scenes WHERE right_sha256 IN ({placeholders})",
            clean,
        ).fetchall()
        rows_u = conn.execute(
            f"SELECT sha256 AS sha FROM unpaired_images WHERE sha256 IN ({placeholders})",
            clean,
        ).fetchall()
        for r in (*rows_l, *rows_r, *rows_u):
            if r["sha"]:
                found.add(str(r["sha"]))
    return found


def create_unpaired_image(
    *,
    filename: str,
    original_name: str,
    sha256: str,
    width: int = 0,
    height: int = 0,
    taken_at: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Insert an unpaired staged image and return its persisted record."""
    now = utc_now_iso()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO unpaired_images (
                filename, original_name, sha256, width, height, taken_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (filename, original_name, sha256, int(width), int(height), taken_at, now),
        )
        row = conn.execute(
            "SELECT * FROM unpaired_images WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
        return dict(row)


def list_unpaired_images(db_path: Path | None = None) -> list[dict[str, Any]]:
    """Return all staged unpaired images ordered newest first."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT * FROM unpaired_images ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def get_unpaired_image(item_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    """Return a single staged unpaired image or None if missing."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM unpaired_images WHERE id = ?", (item_id,)).fetchone()
        return _row_to_scene(row)


def delete_unpaired_image(item_id: int, db_path: Path | None = None) -> dict[str, Any] | None:
    """Delete a staged unpaired image record and return it if found."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM unpaired_images WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM unpaired_images WHERE id = ?", (item_id,))
        return dict(row)


def insert_log(
    *,
    timestamp: str,
    run_id: str | None,
    stage: str,
    level: str,
    message: str,
    details_json: str | None,
    db_path: Path | None = None,
) -> int:
    """Persist a processing log entry and enforce rolling cap of MAX_PROCESSING_LOGS."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO processing_logs (timestamp, run_id, stage, level, message, details_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (timestamp, run_id, stage, level, message, details_json),
        )
        log_id = int(cursor.lastrowid)
        _prune_logs(conn)
        return log_id


def list_logs(
    *,
    limit: int = 200,
    stage: str | None = None,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Query recent processing logs ordered newest first."""
    clauses: list[str] = []
    params: list[Any] = []
    if stage:
        clauses.append("stage = ?")
        params.append(stage)
    if run_id:
        clauses.append("run_id = ?")
        params.append(run_id)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 1000)))

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM processing_logs {where_sql} ORDER BY id DESC LIMIT ?",
            params,
        ).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            raw_details = item.pop("details_json", None)
            item["details"] = json.loads(raw_details) if raw_details else None
            results.append(item)
        return results


def clear_logs(db_path: Path | None = None) -> int:
    """Delete all persisted processing logs and return deleted row count."""
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM processing_logs")
        return int(cursor.rowcount)
