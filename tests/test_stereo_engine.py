"""Automated verification tests for Stereoscapes CV pipeline and FastAPI API."""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import config, db, main, stereo_engine

HAS_SAMPLE_DUMP = (
    config.IMAGEDUMP_DIR.exists()
    and len(list(config.IMAGEDUMP_DIR.glob("*.jpg"))) >= 6
)


def _make_synthetic_stereo_pair() -> tuple[bytes, bytes]:
    """Generate two distinct textured JPEG frames shifted horizontally for CI/fresh clones."""
    rng = np.random.default_rng(42)
    bg = rng.integers(30, 220, size=(360, 480, 3), dtype=np.uint8)
    left_img = Image.fromarray(bg, mode="RGB")
    draw_l = ImageDraw.Draw(left_img)
    draw_l.rectangle([80, 80, 200, 240], fill=(240, 120, 40), outline=(255, 255, 255))
    draw_l.ellipse([260, 100, 360, 200], fill=(40, 180, 240))

    right_arr = np.roll(np.array(left_img), shift=-12, axis=1)
    right_img = Image.fromarray(right_arr, mode="RGB")

    buf_l, buf_r = io.BytesIO(), io.BytesIO()
    left_img.save(buf_l, format="JPEG", quality=92)
    right_img.save(buf_r, format="JPEG", quality=92)
    return buf_l.getvalue(), buf_r.getvalue()


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate DB, media, and temp upload paths in tmp_path so runtime data stays clean."""
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp_uploads"
    media_dir = data_dir / "media"
    db_path = data_dir / "stereoscapes.db"

    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "TEMP_UPLOAD_DIR", temp_dir)
    monkeypatch.setattr(config, "MEDIA_DIR", media_dir)
    monkeypatch.setattr(config, "DB_PATH", db_path)

    config.ensure_directories()
    db.init_db(db_path)
    return {
        "data_dir": data_dir,
        "temp_dir": temp_dir,
        "media_dir": media_dir,
        "db_path": db_path,
    }


@pytest.mark.skipif(not HAS_SAMPLE_DUMP, reason="Sample imagedump JPEGs not present")
def test_timestamp_extraction_on_imagedump() -> None:
    expected = {
        "20261129_132554.jpg": datetime(2026, 11, 29, 13, 25, 54),
        "20261129_132557.jpg": datetime(2026, 11, 29, 13, 25, 57),
        "20261129_134700.jpg": datetime(2026, 11, 29, 13, 47, 0),
        "20261129_134706.jpg": datetime(2026, 11, 29, 13, 47, 6),
        "20261130_130946.jpg": datetime(2026, 11, 30, 13, 9, 46),
        "20261130_130950.jpg": datetime(2026, 11, 30, 13, 9, 50),
    }
    for fname, exp_dt in expected.items():
        path = config.IMAGEDUMP_DIR / fname
        ts, source = stereo_engine.extract_timestamp(path, fname)
        assert ts == exp_dt
        assert source == "filename"


@pytest.mark.skipif(not HAS_SAMPLE_DUMP, reason="Sample imagedump JPEGs not present")
def test_exif_orientation_transposed_for_portrait_pair(isolated_env) -> None:
    info = stereo_engine.load_image_info(
        config.IMAGEDUMP_DIR / "20261129_134700.jpg",
        "20261129_134700.jpg",
        run_id="test-orient",
        db_path=isolated_env["db_path"],
    )
    assert info.exif_orientation == 6
    assert (info.width, info.height) == (3000, 4000)
    assert info.work_height > info.work_width


@pytest.mark.skipif(not HAS_SAMPLE_DUMP, reason="Sample imagedump JPEGs not present")
def test_imagedump_grouping_and_left_right_detection(isolated_env) -> None:
    db_path = isolated_env["db_path"]
    settings = db.get_settings(db_path)
    files = sorted(config.IMAGEDUMP_DIR.glob("*.jpg"))
    assert len(files) == 6

    infos = [
        stereo_engine.load_image_info(p, p.name, run_id="test-group", db_path=db_path)
        for p in files
    ]
    groups, unpaired = stereo_engine.group_scenes(
        infos, settings, run_id="test-group", db_path=db_path
    )

    assert len(groups) == 3
    assert len(unpaired) == 0

    pairs = {
        tuple(sorted((g["left"].original_name, g["right"].original_name))): g
        for g in groups
    }
    assert ("20261129_132554.jpg", "20261129_132557.jpg") in pairs
    assert ("20261129_134700.jpg", "20261129_134706.jpg") in pairs
    assert ("20261130_130946.jpg", "20261130_130950.jpg") in pairs

    desk_group = pairs[("20261130_130946.jpg", "20261130_130950.jpg")]
    assert desk_group["left"].original_name == "20261130_130946.jpg"
    assert desk_group["right"].original_name == "20261130_130950.jpg"
    assert desk_group["lr_method"] == "essential_matrix"


def test_api_end_to_end_flows(isolated_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if HAS_SAMPLE_DUMP:
        expected_dump_count = 6
        expected_import_scenes = 3
        f1 = (config.IMAGEDUMP_DIR / "20261130_130946.jpg").read_bytes()
        f2 = (config.IMAGEDUMP_DIR / "20261130_130950.jpg").read_bytes()
    else:
        synth_dump = tmp_path / "imagedump_synth"
        synth_dump.mkdir()
        f1, f2 = _make_synthetic_stereo_pair()
        (synth_dump / "20261130_130946.jpg").write_bytes(f1)
        (synth_dump / "20261130_130950.jpg").write_bytes(f2)
        monkeypatch.setattr(config, "IMAGEDUMP_DIR", synth_dump)
        expected_dump_count = 2
        expected_import_scenes = 1

    with TestClient(main.app) as client:
        # 1. Health & imagedump listing
        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["status"] == "ok"

        r_dump = client.get("/api/imagedump")
        assert r_dump.status_code == 200
        assert len(r_dump.json()["files"]) == expected_dump_count

        # 2. Import imagedump
        r_import = client.post("/api/upload/import-dump")
        assert r_import.status_code == 200
        import_body = r_import.json()
        assert len(import_body["created_scenes"]) == expected_import_scenes
        assert import_body["unpaired"] == []
        assert len(import_body["logs"]) > 0

        # 3. Bulk upload of 2 images
        r_bulk = client.post(
            "/api/upload/bulk",
            files=[
                ("files", ("20261130_130946.jpg", f1, "image/jpeg")),
                ("files", ("20261130_130950.jpg", f2, "image/jpeg")),
            ],
        )
        assert r_bulk.status_code == 200
        assert len(r_bulk.json()["created_scenes"]) == 1

        # 4. Sequential upload
        r_seq = client.post(
            "/api/upload/sequential",
            data={"label": "Manual Desk Pair", "caption": "Uploaded sequentially"},
            files=[
                ("left_file", ("left_desk.jpg", f1, "image/jpeg")),
                ("right_file", ("right_desk.jpg", f2, "image/jpeg")),
            ],
        )
        assert r_seq.status_code == 200
        seq_scene = r_seq.json()["scene"]
        assert seq_scene["label"] == "Manual Desk Pair"
        assert seq_scene["caption"] == "Uploaded sequentially"
        assert seq_scene["lr_method"] == "manual_sequential"

        # Verify media serving works
        r_media = client.get(seq_scene["left_url"])
        assert r_media.status_code == 200

        # 5. List scenes
        r_list = client.get("/api/scenes")
        assert r_list.status_code == 200
        total_before_delete = expected_import_scenes + 2
        assert len(r_list.json()["scenes"]) == total_before_delete

        scene_id = seq_scene["id"]

        # 6. Edit label, caption, offsets (+-px)
        r_patch = client.patch(
            f"/api/scenes/{scene_id}",
            json={
                "label": "Renamed Desk Pair",
                "caption": "Updated caption",
                "offset_x": -14,
                "offset_y": 9,
            },
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()["scene"]
        assert patched["label"] == "Renamed Desk Pair"
        assert patched["caption"] == "Updated caption"
        assert patched["offset_x"] == -14
        assert patched["offset_y"] == 9

        # 7. Toggle L-R
        r_swap = client.post(f"/api/scenes/{scene_id}/toggle-lr")
        assert r_swap.status_code == 200
        swapped = r_swap.json()["scene"]
        assert swapped["left_filename"] == seq_scene["right_filename"]
        assert swapped["right_filename"] == seq_scene["left_filename"]

        # 8. Auto-align
        r_align = client.post(f"/api/scenes/{scene_id}/auto-align")
        assert r_align.status_code == 200
        aligned = r_align.json()["scene"]
        assert isinstance(aligned["offset_x"], int)
        assert isinstance(aligned["offset_y"], int)

        # 9. Global Cross-Parallel toggle
        r_cfg = client.patch("/api/settings", json={"viewing_mode": "cross"})
        assert r_cfg.status_code == 200
        assert r_cfg.json()["settings"]["viewing_mode"] == "cross"
        assert client.get("/api/scenes").json()["viewing_mode"] == "cross"

        # 10. Logs retrieval
        r_logs = client.get("/api/logs?limit=50")
        assert r_logs.status_code == 200
        assert len(r_logs.json()["logs"]) > 0

        # 11. Delete scene
        r_del = client.delete(f"/api/scenes/{scene_id}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted_id"] == scene_id
        remaining = total_before_delete - 1
        assert len(client.get("/api/scenes").json()["scenes"]) == remaining

        # 12. Batch Auto-Align All & Reset All
        r_align_all = client.post("/api/scenes/auto-align-all")
        assert r_align_all.status_code == 200
        align_all_body = r_align_all.json()
        assert align_all_body["updated_count"] == remaining
        assert len(align_all_body["scenes"]) == remaining

        r_reset_all = client.post("/api/scenes/reset-all")
        assert r_reset_all.status_code == 200
        reset_body = r_reset_all.json()
        assert reset_body["updated_count"] == remaining
        assert all(s["offset_x"] == 0 and s["offset_y"] == 0 for s in reset_body["scenes"])

        # 13. Manual Reorder
        current_ids = [s["id"] for s in reset_body["scenes"]]
        reversed_ids = list(reversed(current_ids))
        r_reorder = client.post("/api/scenes/reorder", json={"scene_ids": reversed_ids})
        assert r_reorder.status_code == 200
        assert [s["id"] for s in r_reorder.json()["scenes"]] == reversed_ids

        # 14. Sort by L image EXIF created time (asc & desc)
        r_sort_asc = client.post("/api/scenes/sort-by-exif", json={"direction": "asc"})
        assert r_sort_asc.status_code == 200
        asc_times = [s["left_taken_at"] for s in r_sort_asc.json()["scenes"]]
        assert all(t is not None for t in asc_times)
        assert asc_times == sorted(asc_times)

        r_sort_desc = client.post("/api/scenes/sort-by-exif", json={"direction": "desc"})
        assert r_sort_desc.status_code == 200
        desc_times = [s["left_taken_at"] for s in r_sort_desc.json()["scenes"]]
        assert desc_times == sorted(desc_times, reverse=True)

        # 15. Toggle animations_enabled & reset settings to best defaults
        r_anim_off = client.patch("/api/settings", json={"animations_enabled": False})
        assert r_anim_off.status_code == 200
        assert r_anim_off.json()["settings"]["animations_enabled"] is False

        client.patch("/api/settings", json={"time_priority_weight": 0.9, "viewing_mode": "cross"})
        r_cfg_reset = client.post("/api/settings/reset")
        assert r_cfg_reset.status_code == 200
        assert r_cfg_reset.json()["settings"] == config.DEFAULT_SETTINGS
        assert r_cfg_reset.json()["settings"]["animations_enabled"] is True

        # 16. Logo, favicon, and no-cache headers
        assert client.get("/favicon.ico").status_code == 200
        assert client.get("/static/assets/favicon.png").status_code == 200
        assert client.get("/static/assets/logo.png").status_code == 200
        r_css = client.get("/static/styles.css")
        assert r_css.status_code == 200
        assert "no-cache" in r_css.headers.get("cache-control", "")


def test_legacy_db_migration_and_exif_backfill(isolated_env) -> None:
    import sqlite3

    legacy_db = isolated_env["data_dir"] / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE scenes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            left_filename TEXT NOT NULL,
            right_filename TEXT NOT NULL,
            left_original_name TEXT NOT NULL,
            right_original_name TEXT NOT NULL,
            offset_x INTEGER NOT NULL DEFAULT 0,
            offset_y INTEGER NOT NULL DEFAULT 0,
            width INTEGER NOT NULL DEFAULT 0,
            height INTEGER NOT NULL DEFAULT 0,
            similarity_score REAL,
            time_diff_seconds REAL,
            lr_confidence REAL,
            lr_method TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO scenes (
            label, caption, left_filename, right_filename,
            left_original_name, right_original_name,
            created_at, updated_at
        ) VALUES (
            'Legacy Scene', '', '20261130_130946.jpg', '20261130_130950.jpg',
            '20261130_130946.jpg', '20261130_130950.jpg',
            '2026-11-30T00:00:00Z', '2026-11-30T00:00:00Z'
        );
        """
    )
    conn.commit()
    conn.close()

    db.init_db(legacy_db)
    scenes = db.list_scenes(legacy_db)
    assert len(scenes) == 1
    assert scenes[0]["sort_order"] == 0
    assert scenes[0]["left_taken_at"] in {"2026-11-30T13:09:45", "2026-11-30T13:09:46"}
    assert scenes[0]["right_taken_at"] == "2026-11-30T13:09:50"

