"""Automated verification tests for Stereoscapes CV pipeline and FastAPI API."""

from __future__ import annotations

import io
import sqlite3
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import config, db, main, stereo_engine


def _make_synthetic_stereo_pair(
    seed: int = 42,
    size: tuple[int, int] = (480, 360),
    shift_x: int = -12,
    shift_y: int = 0,
    rotate_right_deg: float = 0.0,
) -> tuple[bytes, bytes]:
    """Generate two textured JPEG frames with horizontal/vertical/roll offset."""
    rng = np.random.default_rng(seed)
    w, h = size
    bg = rng.integers(30, 220, size=(h, w, 3), dtype=np.uint8)
    left_img = Image.fromarray(bg, mode="RGB")
    draw_l = ImageDraw.Draw(left_img)
    draw_l.rectangle([w // 6, h // 5, w // 2, h * 2 // 3], fill=(240, 120, 40), outline=(255, 255, 255))
    draw_l.ellipse([w // 2 + 20, h // 4, w - 40, h * 3 // 4], fill=(40, 180, 240))

    right_arr = np.roll(np.array(left_img), shift=shift_x, axis=1)
    if shift_y:
        right_arr = np.roll(right_arr, shift=shift_y, axis=0)
    right_img = Image.fromarray(right_arr, mode="RGB")
    if abs(rotate_right_deg) > 1e-4:
        right_img = right_img.rotate(rotate_right_deg, resample=Image.Resampling.BICUBIC)

    buf_l, buf_r = io.BytesIO(), io.BytesIO()
    left_img.save(buf_l, format="JPEG", quality=92)
    right_img.save(buf_r, format="JPEG", quality=92)
    return buf_l.getvalue(), buf_r.getvalue()


def _make_distinct_image(seed: int, size: tuple[int, int] = (400, 300), color: tuple[int, int, int] = (20, 200, 90)) -> bytes:
    """Generate a single unique textured image that won't visually match unrelated scenes."""
    rng = np.random.default_rng(seed)
    w, h = size
    arr = rng.integers(10, 90, size=(h, w, 3), dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(img)
    draw.polygon([(20, h - 20), (w // 2, 20), (w - 20, h - 20)], fill=color, outline=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate DB, media, unpaired, and temp upload paths in tmp_path."""
    data_dir = tmp_path / "data"
    temp_dir = data_dir / "temp_uploads"
    media_dir = data_dir / "media"
    unpaired_dir = data_dir / "unpaired"
    db_path = data_dir / "stereoscapes.db"

    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "TEMP_UPLOAD_DIR", temp_dir)
    monkeypatch.setattr(config, "MEDIA_DIR", media_dir)
    monkeypatch.setattr(config, "UNPAIRED_DIR", unpaired_dir)
    monkeypatch.setattr(config, "DB_PATH", db_path)

    config.ensure_directories()
    db.init_db(db_path)
    return {
        "data_dir": data_dir,
        "temp_dir": temp_dir,
        "media_dir": media_dir,
        "unpaired_dir": unpaired_dir,
        "db_path": db_path,
    }


def test_timestamp_extraction_filename_and_exif(tmp_path: Path) -> None:
    raw, _ = _make_synthetic_stereo_pair(seed=10)
    p1 = tmp_path / "20261129_132554.jpg"
    p1.write_bytes(raw)
    ts1, src1 = stereo_engine.extract_timestamp(p1, p1.name)
    assert ts1 == datetime(2026, 11, 29, 13, 25, 54)
    assert src1 == "filename"

    img = Image.open(io.BytesIO(raw))
    exif = img.getexif()
    exif[36867] = "2026:12:01 09:15:30"
    p2 = tmp_path / "custom_photo.jpg"
    img.save(p2, format="JPEG", exif=exif)
    ts2, src2 = stereo_engine.extract_timestamp(p2, p2.name)
    assert ts2 == datetime(2026, 12, 1, 9, 15, 30)
    assert src2 == "exif"


def test_exif_orientation_transposed(isolated_env, tmp_path: Path) -> None:
    raw, _ = _make_synthetic_stereo_pair(seed=11, size=(320, 200))
    img = Image.open(io.BytesIO(raw))
    exif = img.getexif()
    exif[274] = 6  # Rotate 90 CW (270 CCW in EXIF convention) -> becomes portrait
    p = tmp_path / "20261129_134700.jpg"
    img.save(p, format="JPEG", exif=exif)

    info = stereo_engine.load_image_info(
        p, p.name, run_id="test-orient", db_path=isolated_env["db_path"]
    )
    assert info.exif_orientation == 6
    assert (info.width, info.height) == (200, 320)
    assert info.work_height > info.work_width
    assert len(info.sha256) == 64

    saved_name, sw, sh = stereo_engine.save_normalized_image(
        p, isolated_env["media_dir"], p.name
    )
    assert (sw, sh) == (200, 320)
    with Image.open(isolated_env["media_dir"] / saved_name) as saved:
        assert saved.size == (200, 320)
        assert int(saved.getexif().get(274, 1) or 1) == 1


def test_sliding_window_prevents_far_apart_pairing(isolated_env, tmp_path: Path) -> None:
    db_path = isolated_env["db_path"]
    settings = db.get_settings(db_path)
    settings["pair_search_window_sec"] = 3600.0  # 1 hour window

    # Identical visual scene shot at 10:00:00, 10:00:04, and 15:00:00 (5h later).
    f_l, f_r = _make_synthetic_stereo_pair(seed=77)
    p1 = tmp_path / "20261129_100000.jpg"
    p2 = tmp_path / "20261129_100004.jpg"
    p3 = tmp_path / "20261129_150000.jpg"
    p4 = tmp_path / "20261129_170000.jpg"  # 2h after p3 -> outside 1h sliding window
    p1.write_bytes(f_l)
    p2.write_bytes(f_r)
    p3.write_bytes(f_l)
    p4.write_bytes(f_r)

    infos = [
        stereo_engine.load_image_info(p, p.name, run_id="test-window", db_path=db_path)
        for p in (p1, p2, p3, p4)
    ]
    groups, unpaired = stereo_engine.group_scenes(
        infos, settings, run_id="test-window", db_path=db_path
    )
    assert len(groups) == 1
    assert {groups[0]["left"].original_name, groups[0]["right"].original_name} == {
        "20261129_100000.jpg",
        "20261129_100004.jpg",
    }
    assert {u.original_name for u in unpaired} == {"20261129_150000.jpg", "20261129_170000.jpg"}


def test_full_resolution_preserved_by_default_and_optional_cap(isolated_env, tmp_path: Path) -> None:
    assert config.MAX_STORED_IMAGE_DIM == 0
    large = Image.new("RGB", (4500, 3000), color=(40, 110, 180))
    src = tmp_path / "fullres_4500x3000.jpg"
    large.save(src, format="JPEG", quality=92)

    filename, w, h = stereo_engine.save_normalized_image(
        src, isolated_env["media_dir"], "fullres_4500x3000.jpg"
    )
    out_path = isolated_env["media_dir"] / filename
    assert (w, h) == (4500, 3000)
    assert out_path.read_bytes() == src.read_bytes()

    capped_name, cw, ch = stereo_engine.save_normalized_image(
        src, isolated_env["media_dir"], "capped_4500x3000.jpg", max_dim=2160
    )
    assert (cw, ch) == (2160, 1440)
    with Image.open(isolated_env["media_dir"] / capped_name) as saved:
        assert saved.size == (2160, 1440)


def test_rotation_and_alignment_estimation(isolated_env, tmp_path: Path) -> None:
    f_l, f_r = _make_synthetic_stereo_pair(seed=99, shift_x=-14, shift_y=6, rotate_right_deg=1.5)
    p_l = tmp_path / "l.jpg"
    p_r = tmp_path / "r.jpg"
    p_l.write_bytes(f_l)
    p_r.write_bytes(f_r)

    ox, oy, rot = stereo_engine.estimate_alignment_offset(
        p_l, p_r, reference_width=1000, run_id="test-align", db_path=isolated_env["db_path"]
    )
    assert isinstance(ox, int)
    assert isinstance(oy, int)
    assert isinstance(rot, float)
    assert -10.0 <= rot <= 10.0


def test_api_end_to_end_flows(isolated_env) -> None:
    f1, f2 = _make_synthetic_stereo_pair(seed=101, shift_x=-12, shift_y=4)
    f_solo1 = _make_distinct_image(seed=201, color=(220, 40, 40))
    f_solo2 = _make_distinct_image(seed=301, color=(40, 220, 220))
    f_seq_l, f_seq_r = _make_synthetic_stereo_pair(seed=401, shift_x=-8, shift_y=-3)

    with TestClient(main.app) as client:
        # 1. Health check & confirm removed imagedump routes return 404
        assert client.get("/api/health").json()["status"] == "ok"
        assert client.get("/api/imagedump").status_code == 404
        assert client.post("/api/upload/import-dump").status_code == 404

        # 2. Bulk upload: 1 stereo pair + 1 unrelated image -> 1 created scene + 1 queued unpaired
        r_bulk = client.post(
            "/api/upload/bulk",
            files=[
                ("files", ("20261130_130946.jpg", f1, "image/jpeg")),
                ("files", ("20261130_130950.jpg", f2, "image/jpeg")),
                ("files", ("20261130_140000.jpg", f_solo1, "image/jpeg")),
            ],
        )
        assert r_bulk.status_code == 200
        bulk_body = r_bulk.json()
        assert len(bulk_body["created_scenes"]) == 1
        assert len(bulk_body["unpaired_items"]) == 1
        assert bulk_body["skipped_duplicates"] == []
        created_bulk = bulk_body["created_scenes"][0]
        assert len(created_bulk["left_sha256"]) == 64
        assert len(created_bulk["right_sha256"]) == 64

        # 3. Re-uploading identical images skips them via SHA-256 deduplication
        r_dup = client.post(
            "/api/upload/bulk",
            files=[
                ("files", ("dup_left.jpg", f1, "image/jpeg")),
                ("files", ("dup_unpaired.jpg", f_solo1, "image/jpeg")),
            ],
        )
        assert r_dup.status_code == 200
        dup_body = r_dup.json()
        assert dup_body["created_scenes"] == []
        assert len(dup_body["skipped_duplicates"]) == 2

        # 4. Stage another unpaired image, test /api/unpaired + manual pair
        r_bulk2 = client.post(
            "/api/upload/bulk",
            files=[("files", ("20261130_140010.jpg", f_solo2, "image/jpeg"))],
        )
        assert r_bulk2.status_code == 200
        r_unpaired = client.get("/api/unpaired")
        assert r_unpaired.status_code == 200
        unpaired_items = r_unpaired.json()["items"]
        assert len(unpaired_items) == 2

        r_reprocess = client.post("/api/unpaired/reprocess")
        assert r_reprocess.status_code == 200

        if len(client.get("/api/unpaired").json()["items"]) == 2:
            u_items = client.get("/api/unpaired").json()["items"]
            r_pair = client.post(
                "/api/unpaired/pair",
                json={"left_id": u_items[0]["id"], "right_id": u_items[1]["id"], "label": "Manually Paired"},
            )
            assert r_pair.status_code == 200
            assert r_pair.json()["scene"]["lr_method"] == "manual_unpaired"
            assert client.get("/api/unpaired").json()["items"] == []

        # Test DELETE /api/unpaired/{id}
        f_solo3 = _make_distinct_image(seed=501, color=(200, 200, 40))
        r_bulk3 = client.post(
            "/api/upload/bulk",
            files=[("files", ("20261130_150000.jpg", f_solo3, "image/jpeg"))],
        )
        temp_u_id = r_bulk3.json()["unpaired_items"][0]["id"]
        r_u_del = client.delete(f"/api/unpaired/{temp_u_id}")
        assert r_u_del.status_code == 200
        assert client.get("/api/unpaired").json()["items"] == []

        # 5. Sequential upload + duplicate rejection (409)
        r_seq = client.post(
            "/api/upload/sequential",
            data={"label": "Manual Desk Pair", "caption": "Uploaded sequentially"},
            files=[
                ("left_file", ("left_desk.jpg", f_seq_l, "image/jpeg")),
                ("right_file", ("right_desk.jpg", f_seq_r, "image/jpeg")),
            ],
        )
        assert r_seq.status_code == 200
        seq_scene = r_seq.json()["scene"]
        assert seq_scene["label"] == "Manual Desk Pair"
        assert seq_scene["lr_method"] == "manual_sequential"

        r_seq_dup = client.post(
            "/api/upload/sequential",
            data={"label": "Duplicate Pair", "caption": ""},
            files=[
                ("left_file", ("dup_l.jpg", f_seq_l, "image/jpeg")),
                ("right_file", ("dup_r.jpg", f_seq_r, "image/jpeg")),
            ],
        )
        assert r_seq_dup.status_code == 409

        # Verify media serving includes immutable cache header
        r_media = client.get(seq_scene["left_url"])
        assert r_media.status_code == 200
        assert "immutable" in r_media.headers.get("cache-control", "")

        # 6. Edit label, caption, offsets, and rotation_deg
        scene_id = seq_scene["id"]
        r_patch = client.patch(
            f"/api/scenes/{scene_id}",
            json={
                "label": "Renamed Desk Pair",
                "caption": "Updated caption",
                "offset_x": -14,
                "offset_y": 9,
                "rotation_deg": 1.3,
            },
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()["scene"]
        assert patched["label"] == "Renamed Desk Pair"
        assert patched["offset_x"] == -14
        assert patched["offset_y"] == 9
        assert patched["rotation_deg"] == pytest.approx(1.3)

        # 7. Toggle L-R negates offset_x, offset_y, and rotation_deg
        r_swap = client.post(f"/api/scenes/{scene_id}/toggle-lr")
        assert r_swap.status_code == 200
        swapped = r_swap.json()["scene"]
        assert swapped["left_filename"] == seq_scene["right_filename"]
        assert swapped["right_filename"] == seq_scene["left_filename"]
        assert swapped["offset_x"] == 14
        assert swapped["offset_y"] == -9
        assert swapped["rotation_deg"] == pytest.approx(-1.3)

        # 8. Auto-align (sets offsets + rotation)
        r_align = client.post(f"/api/scenes/{scene_id}/auto-align")
        assert r_align.status_code == 200
        aligned = r_align.json()["scene"]
        assert isinstance(aligned["offset_x"], int)
        assert isinstance(aligned["offset_y"], int)
        assert isinstance(aligned["rotation_deg"], float)

        # 9. Batch Auto-Align All, Reset All, Reorder, EXIF Sort
        remaining = len(client.get("/api/scenes").json()["scenes"])
        assert remaining == 3
        r_align_all = client.post("/api/scenes/auto-align-all")
        assert r_align_all.status_code == 200
        assert r_align_all.json()["updated_count"] == remaining

        r_reset_all = client.post("/api/scenes/reset-all")
        assert r_reset_all.status_code == 200
        reset_body = r_reset_all.json()
        assert all(
            s["offset_x"] == 0 and s["offset_y"] == 0 and s["rotation_deg"] == 0
            for s in reset_body["scenes"]
        )

        reversed_ids = list(reversed([s["id"] for s in reset_body["scenes"]]))
        r_reorder = client.post("/api/scenes/reorder", json={"scene_ids": reversed_ids})
        assert [s["id"] for s in r_reorder.json()["scenes"]] == reversed_ids

        # 10. Settings & reset
        r_cfg = client.patch(
            "/api/settings",
            json={"viewing_mode": "cross", "pair_search_window_sec": 1800, "animations_enabled": False},
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["settings"]["pair_search_window_sec"] == 1800.0
        assert r_cfg.json()["settings"]["animations_enabled"] is False

        r_cfg_reset = client.post("/api/settings/reset")
        assert r_cfg_reset.status_code == 200
        assert r_cfg_reset.json()["settings"] == config.DEFAULT_SETTINGS

        # 11. Delete scene, favicon, logo, static no-cache
        assert client.delete(f"/api/scenes/{scene_id}").status_code == 200
        assert client.get("/favicon.ico").status_code == 200
        assert client.get("/static/assets/logo.png").status_code == 200
        r_css = client.get("/static/styles.css")
        assert "no-cache" in r_css.headers.get("cache-control", "")


def test_processing_logs_capped_at_1000(isolated_env) -> None:
    db_path = isolated_env["db_path"]
    for i in range(config.MAX_PROCESSING_LOGS + 50):
        db.insert_log(
            timestamp=db.utc_now_iso(),
            run_id="cap-run",
            stage="TEST",
            level="INFO",
            message=f"Log line {i}",
            details_json=None,
            db_path=db_path,
        )

    with db.get_connection(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM processing_logs").fetchone()[0]
    assert count == config.MAX_PROCESSING_LOGS


def test_legacy_db_migration_and_sha_backfill(isolated_env) -> None:
    f1, f2 = _make_synthetic_stereo_pair(seed=88)
    (isolated_env["media_dir"] / "20261130_130946.jpg").write_bytes(f1)
    (isolated_env["media_dir"] / "20261130_130950.jpg").write_bytes(f2)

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
    assert scenes[0]["rotation_deg"] == 0.0
    assert scenes[0]["left_taken_at"] == "2026-11-30T13:09:46"
    assert scenes[0]["right_taken_at"] == "2026-11-30T13:09:50"
    assert len(scenes[0]["left_sha256"]) == 64
    assert len(scenes[0]["right_sha256"]) == 64


def test_reverse_proxy_subpath_prefix(isolated_env) -> None:
    f1, f2 = _make_synthetic_stereo_pair(seed=123)
    with TestClient(main.app) as client:
        # 1. HTML references relative static paths and detects base subpath
        r_html = client.get("/")
        assert r_html.status_code == 200
        html = r_html.text
        assert "__STEREOSCAPES_BASE__" in html
        assert 'href="static/styles.css' in html
        assert 'src="static/app.js' in html
        assert 'href="static/assets/favicon.png' in html
        assert 'src="static/assets/logo.png' in html

        # 2. Stripped path with X-Forwarded-Prefix: /vr
        headers = {"X-Forwarded-Prefix": "/vr"}
        assert client.get("/api/health", headers=headers).status_code == 200
        r_css = client.get("/static/styles.css", headers=headers)
        assert r_css.status_code == 200
        assert "no-cache" in r_css.headers.get("cache-control", "")

        # 3. Unstripped path with prefix /vr
        assert client.get("/vr", headers=headers).status_code == 200
        assert client.get("/vr/api/health", headers=headers).status_code == 200
        r_css_vr = client.get("/vr/static/styles.css", headers=headers)
        assert r_css_vr.status_code == 200
        assert "no-cache" in r_css_vr.headers.get("cache-control", "")

        # 4. Uploaded scene URLs honor detected reverse-proxy prefix
        r_upload = client.post(
            "/vr/api/upload/bulk",
            headers=headers,
            files=[
                ("files", ("20261201_100000.jpg", f1, "image/jpeg")),
                ("files", ("20261201_100003.jpg", f2, "image/jpeg")),
            ],
        )
        assert r_upload.status_code == 200
        scene = r_upload.json()["created_scenes"][0]
        assert scene["left_url"].startswith("/vr/media/")
        assert scene["right_url"].startswith("/vr/media/")
        assert client.get(scene["left_url"], headers=headers).status_code == 200


def _make_sky_ground_pair(rotate_cw_deg: int = 0) -> tuple[bytes, bytes]:
    """Generate a synthetic outdoor stereo pair with blue smooth sky on top and textured ground below."""
    w, h = 480, 320
    rng = np.random.default_rng(777)
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    # Smooth bright blue sky gradient on top half
    for y in range(h // 2):
        frac = y / float(h // 2)
        arr[y, :, 0] = int(70 + 60 * frac)
        arr[y, :, 1] = int(145 + 60 * frac)
        arr[y, :, 2] = int(235 - 15 * frac)
    # Textured warm brown/green ground on bottom half
    ground = rng.integers(30, 150, size=(h - h // 2, w, 3), dtype=np.uint8)
    ground[:, :, 0] = np.clip(ground[:, :, 0].astype(int) + 45, 0, 255).astype(np.uint8)
    ground[:, :, 2] = np.clip(ground[:, :, 2].astype(int) - 35, 0, 255).astype(np.uint8)
    arr[h // 2 :, :, :] = ground

    left_img = Image.fromarray(arr, mode="RGB")
    draw = ImageDraw.Draw(left_img)
    draw.rectangle([120, h // 2 + 20, 180, h // 2 + 90], fill=(190, 90, 40), outline=(255, 255, 255))
    right_img = Image.fromarray(np.roll(np.array(left_img), shift=-10, axis=1), mode="RGB")

    if rotate_cw_deg == 90:
        left_img = left_img.transpose(Image.Transpose.ROTATE_270)
        right_img = right_img.transpose(Image.Transpose.ROTATE_270)
    elif rotate_cw_deg == 180:
        left_img = left_img.transpose(Image.Transpose.ROTATE_180)
        right_img = right_img.transpose(Image.Transpose.ROTATE_180)
    elif rotate_cw_deg == 270:
        left_img = left_img.transpose(Image.Transpose.ROTATE_90)
        right_img = right_img.transpose(Image.Transpose.ROTATE_90)

    bl, br = io.BytesIO(), io.BytesIO()
    left_img.save(bl, format="JPEG", quality=92)
    right_img.save(br, format="JPEG", quality=92)
    return bl.getvalue(), br.getvalue()


def test_sky_up_auto_rotate_and_manual_rotate(isolated_env, tmp_path: Path) -> None:
    db_path = isolated_env["db_path"]

    # Check all 4 orientations for estimate_sky_up_rotation
    expected_correction = {0: 0, 90: 270, 180: 180, 270: 90}
    for initial_cw, fix_cw in expected_correction.items():
        b_l, b_r = _make_sky_ground_pair(rotate_cw_deg=initial_cw)
        p_l = tmp_path / f"sky_{initial_cw}_l.jpg"
        p_r = tmp_path / f"sky_{initial_cw}_r.jpg"
        p_l.write_bytes(b_l)
        p_r.write_bytes(b_r)
        res = stereo_engine.estimate_sky_up_rotation(p_l, p_r, db_path=db_path)
        assert res["rotate_cw"] == fix_cw, f"initial={initial_cw}: got {res}"

    # API tests: manual rotate 90°, auto-rotate-sky (180° flips & swaps L/R), batch, and setting
    f_l, f_r = _make_sky_ground_pair(rotate_cw_deg=180)
    with TestClient(main.app) as client:
        r_seq = client.post(
            "/api/upload/sequential",
            data={"label": "Upside Down Sky", "caption": ""},
            files=[
                ("left_file", ("sky_up_l.jpg", f_l, "image/jpeg")),
                ("right_file", ("sky_up_r.jpg", f_r, "image/jpeg")),
            ],
        )
        assert r_seq.status_code == 200
        scene = r_seq.json()["scene"]
        orig_sha_l = scene["left_sha256"]
        orig_left_fn = scene["left_filename"]
        orig_right_fn = scene["right_filename"]
        assert (scene["width"], scene["height"]) == (480, 320)

        # Manual 90° CW rotate swaps width/height, bumps media_version & ?v=1, preserves SHA-256
        r_rot = client.post(f"/api/scenes/{scene['id']}/rotate", json={"degrees": 90})
        assert r_rot.status_code == 200
        rot_scene = r_rot.json()["scene"]
        assert (rot_scene["width"], rot_scene["height"]) == (320, 480)
        assert rot_scene["media_version"] == 1
        assert "?v=1" in rot_scene["left_url"]
        assert rot_scene["left_sha256"] == orig_sha_l

        # Rotate back 90° so it's 180° upside down (now 270° rotated relative to upright -> fix is 90° CW)
        r_rot2 = client.post(f"/api/scenes/{scene['id']}/rotate", json={"degrees": 90})
        assert r_rot2.status_code == 200
        assert (r_rot2.json()["scene"]["width"], r_rot2.json()["scene"]["height"]) == (480, 320)

        # Reset to 180° upside down via new upload & test auto-rotate-sky swaps L/R
        f_l2, f_r2 = _make_sky_ground_pair(rotate_cw_deg=180)
        # Slightly nudge one pixel via re-encoding with a different comment/quality so SHA differs
        r_seq2 = client.post(
            "/api/upload/sequential",
            data={"label": "Auto Flip 180", "caption": ""},
            files=[
                ("left_file", ("flip_l.jpg", _make_sky_ground_pair(rotate_cw_deg=180)[0] + b"\x00", "image/jpeg")),
                ("right_file", ("flip_r.jpg", _make_sky_ground_pair(rotate_cw_deg=180)[1] + b"\x00", "image/jpeg")),
            ],
        )
        assert r_seq2.status_code == 200
        scene2 = r_seq2.json()["scene"]
        s2_left_fn = scene2["left_filename"]
        s2_right_fn = scene2["right_filename"]

        r_sky = client.post(f"/api/scenes/{scene2['id']}/auto-rotate-sky")
        assert r_sky.status_code == 200
        sky_body = r_sky.json()
        assert sky_body["rotated_cw"] == 180
        assert sky_body["swapped_lr"] is True
        assert sky_body["scene"]["left_filename"] == s2_right_fn
        assert sky_body["scene"]["right_filename"] == s2_left_fn

        # Batch auto-rotate-sky-all fixes remaining upside-down scene
        r_sky_all = client.post("/api/scenes/auto-rotate-sky-all")
        assert r_sky_all.status_code == 200
        assert r_sky_all.json()["rotated_count"] == 0  # both scenes are now upright!

        # Setting toggle and reset
        r_cfg = client.patch("/api/settings", json={"auto_rotate_sky_up": True})
        assert r_cfg.status_code == 200
        assert r_cfg.json()["settings"]["auto_rotate_sky_up"] is True
        r_cfg_reset = client.post("/api/settings/reset")
        assert r_cfg_reset.json()["settings"] == config.DEFAULT_SETTINGS
        assert r_cfg_reset.json()["settings"]["auto_rotate_sky_up"] is False

        # Auto-align does NOT perform sky-up rotation on a sideways scene
        side_l, side_r = _make_sky_ground_pair(rotate_cw_deg=270)
        r_side = client.post(
            "/api/upload/sequential",
            data={"label": "Sideways Auto-Align", "caption": ""},
            files=[
                ("left_file", ("side_l.jpg", side_l, "image/jpeg")),
                ("right_file", ("side_r.jpg", side_r, "image/jpeg")),
            ],
        )
        assert r_side.status_code == 200
        side_scene = r_side.json()["scene"]
        assert (side_scene["width"], side_scene["height"]) == (320, 480)

        r_align_side = client.post(f"/api/scenes/{side_scene['id']}/auto-align")
        assert r_align_side.status_code == 200
        align_body = r_align_side.json()
        assert "rotated_cw" not in align_body
        assert (align_body["scene"]["width"], align_body["scene"]["height"]) == (320, 480)
        assert align_body["scene"]["media_version"] == 0
        assert isinstance(align_body["scene"]["offset_x"], int)
        assert isinstance(align_body["scene"]["offset_y"], int)


