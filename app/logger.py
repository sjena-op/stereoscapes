"""Structured step-by-step logger writing to stdout, file, and SQLite."""

from __future__ import annotations

import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from app import config, db


def _configure_logger() -> logging.Logger:
    config.ensure_directories()
    logger = logging.getLogger("stereoscapes")
    if logger.handlers:
        return logger

    logger.setLevel(logging.DEBUG)
    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.INFO)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    log_file = config.LOGS_DIR / "stereoscapes.log"
    file_handler = RotatingFileHandler(
        log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    logger.propagate = False
    return logger


_LOGGER = _configure_logger()


def log_step(
    stage: str,
    message: str,
    *,
    run_id: str | None = None,
    level: str = "INFO",
    details: dict[str, Any] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Log a pipeline/API step to stdout, log file, and SQLite processing_logs."""
    timestamp = db.utc_now_iso()
    norm_level = level.upper()
    prefix = f"[run={run_id}] " if run_id else ""
    details_suffix = f" | details={json.dumps(details, default=str)}" if details else ""
    line = f"[{stage}] {prefix}{message}{details_suffix}"

    log_method = getattr(_LOGGER, norm_level.lower(), _LOGGER.info)
    log_method(line)

    details_json = json.dumps(details, default=str) if details is not None else None
    try:
        log_id = db.insert_log(
            timestamp=timestamp,
            run_id=run_id,
            stage=stage,
            level=norm_level,
            message=message,
            details_json=details_json,
            db_path=db_path,
        )
    except Exception as exc:
        _LOGGER.warning("Failed to persist log entry to SQLite: %s", exc)
        log_id = -1

    return {
        "id": log_id,
        "timestamp": timestamp,
        "run_id": run_id,
        "stage": stage,
        "level": norm_level,
        "message": message,
        "details": details,
    }
