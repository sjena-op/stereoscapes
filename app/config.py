"""Configuration constants and runtime directory management for Stereoscapes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

BASE_DIR: Path = Path(__file__).resolve().parent.parent
IMAGEDUMP_DIR: Path = BASE_DIR / "imagedump"
DATA_DIR: Path = BASE_DIR / "data"
TEMP_UPLOAD_DIR: Path = DATA_DIR / "temp_uploads"
MEDIA_DIR: Path = DATA_DIR / "media"
LOGS_DIR: Path = BASE_DIR / "logs"
DB_PATH: Path = DATA_DIR / "stereoscapes.db"
STATIC_DIR: Path = Path(__file__).resolve().parent / "static"

ALLOWED_IMAGE_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp"}

DEFAULT_SETTINGS: dict[str, Any] = {
    "viewing_mode": "parallel",  # "parallel" (L | R) or "cross" (R | L)
    "max_time_window_sec": 120.0,
    "time_priority_weight": 0.55,
    "min_visual_similarity": 0.22,
    "reference_width_px": 1000,
    "animations_enabled": True,
}


def ensure_directories() -> None:
    """Create required runtime directories if they do not exist."""
    for directory in (DATA_DIR, TEMP_UPLOAD_DIR, MEDIA_DIR, LOGS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
