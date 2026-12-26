"""Configuration constants and runtime directory management for Stereoscapes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

BASE_DIR: Path = Path(__file__).resolve().parent.parent
DATA_DIR: Path = BASE_DIR / "data"
TEMP_UPLOAD_DIR: Path = DATA_DIR / "temp_uploads"
MEDIA_DIR: Path = DATA_DIR / "media"
UNPAIRED_DIR: Path = DATA_DIR / "unpaired"
LOGS_DIR: Path = BASE_DIR / "logs"
DB_PATH: Path = DATA_DIR / "stereoscapes.db"
STATIC_DIR: Path = Path(__file__).resolve().parent / "static"

ALLOWED_IMAGE_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp"}
MAX_STORED_IMAGE_DIM: int = 0  # 0 preserves full original resolution
MAX_PROCESSING_LOGS: int = 1000

DEFAULT_SETTINGS: dict[str, Any] = {
    "viewing_mode": "parallel",  # "parallel" (L | R) or "cross" (R | L)
    "max_time_window_sec": 120.0,
    "pair_search_window_sec": 3600.0,
    "time_priority_weight": 0.55,
    "min_visual_similarity": 0.22,
    "reference_width_px": 1000,
    "animations_enabled": True,
    "auto_rotate_sky_up": False,
}


def ensure_directories() -> None:
    """Create required runtime directories if they do not exist."""
    for directory in (DATA_DIR, TEMP_UPLOAD_DIR, MEDIA_DIR, UNPAIRED_DIR, LOGS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
