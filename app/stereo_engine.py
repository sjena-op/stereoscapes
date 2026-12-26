"""Computer vision pipeline for grouping, L/R eye detection, and aligning stereo photos."""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from app import config
from app.logger import log_step

# Regex patterns prioritized for extracting capture timestamps from filenames.
_FILENAME_TS_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})(?!\d)"),
        "compact_ymd_hms",
    ),
    (
        re.compile(
            r"(?<!\d)(20\d{2})[-_](\d{2})[-_](\d{2})[T _-](\d{2})[-_:](\d{2})[-_:](\d{2})(?!\d)"
        ),
        "delimited_ymd_hms",
    ),
]


@dataclass
class ImageInfo:
    """Normalized representation and extracted features for a candidate stereo image."""

    path: Path
    original_name: str
    width: int
    height: int
    work_width: int
    work_height: int
    exif_orientation: int
    focal_35mm: float | None
    timestamp: datetime | None
    timestamp_source: str
    small_gray: np.ndarray
    work_gray: np.ndarray
    keypoints: tuple[cv2.KeyPoint, ...] = field(default_factory=tuple)
    descriptors: np.ndarray | None = None
    detector_name: str = "SIFT"
    exif_timestamp: datetime | None = None
    sha256: str = ""


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 checksum of a file using streaming 64 KB chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def extract_exif_datetime(path: Path) -> datetime | None:
    """Extract capture datetime from EXIF IFD (36867, 36868) or root DateTime (306)."""
    if not path.is_file():
        return None
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            candidates: list[Any] = []
            try:
                exif_ifd = exif.get_ifd(0x8769)
                if exif_ifd:
                    candidates.extend([exif_ifd.get(36867), exif_ifd.get(36868)])
            except Exception:
                pass
            candidates.extend([exif.get(36867), exif.get(306)])

            for raw_dt in candidates:
                if isinstance(raw_dt, str) and raw_dt.strip():
                    cleaned = raw_dt.strip().replace("\x00", "")
                    try:
                        return datetime.strptime(cleaned, "%Y:%m:%d %H:%M:%S")
                    except ValueError:
                        continue
    except Exception:
        pass
    return None


def extract_timestamp(path: Path | None, filename: str) -> tuple[datetime | None, str]:
    """Extract capture timestamp, prioritizing filename patterns before EXIF metadata."""
    for pattern, _ in _FILENAME_TS_PATTERNS:
        match = pattern.search(filename)
        if match:
            try:
                year, month, day, hour, minute, second = map(int, match.groups())
                return datetime(year, month, day, hour, minute, second), "filename"
            except ValueError:
                pass

    if path is not None:
        exif_dt = extract_exif_datetime(path)
        if exif_dt is not None:
            return exif_dt, "exif"

    return None, "none"


def extract_capture_datetime(path: Path | None, filename: str) -> datetime | None:
    """Prefer EXIF capture datetime when available, falling back to filename timestamp."""
    if path is not None:
        exif_dt = extract_exif_datetime(path)
        if exif_dt is not None:
            return exif_dt
    ts, _ = extract_timestamp(path, filename)
    return ts


def _create_feature_detector() -> tuple[Any, str]:
    if hasattr(cv2, "SIFT_create"):
        return cv2.SIFT_create(nfeatures=1500), "SIFT"
    return cv2.ORB_create(nfeatures=2000), "ORB"


def _resize_max_dim(gray: np.ndarray, max_dim: int) -> np.ndarray:
    h, w = gray.shape[:2]
    scale = min(1.0, max_dim / float(max(w, h)))
    if scale >= 1.0:
        return gray
    new_w = max(16, int(round(w * scale)))
    new_h = max(16, int(round(h * scale)))
    return cv2.resize(gray, (new_w, new_h), interpolation=cv2.INTER_AREA)


def load_image_info(
    path: Path,
    original_name: str,
    *,
    sha256: str | None = None,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> ImageInfo:
    """Load an image, normalize EXIF orientation, extract timestamp, and compute features."""
    file_hash = sha256 or compute_file_sha256(path)
    timestamp, ts_source = extract_timestamp(path, original_name)
    exif_timestamp = extract_capture_datetime(path, original_name)

    with Image.open(path) as raw_img:
        exif = raw_img.getexif()
        exif_orientation = int(exif.get(274, 1) or 1)
        raw_focal_35 = exif.get(41989)
        focal_35mm: float | None = None
        if raw_focal_35 is not None:
            try:
                focal_35mm = float(raw_focal_35)
                if focal_35mm <= 0:
                    focal_35mm = None
            except (TypeError, ValueError):
                focal_35mm = None

        transposed = ImageOps.exif_transpose(raw_img)
        rgb = transposed.convert("RGB")
        width, height = rgb.size
        rgb_np = np.array(rgb)

    work_gray_full = cv2.cvtColor(rgb_np, cv2.COLOR_RGB2GRAY)
    work_gray = _resize_max_dim(work_gray_full, 960)
    work_h, work_w = work_gray.shape[:2]
    small_gray = _resize_max_dim(work_gray, 256)

    detector, detector_name = _create_feature_detector()
    keypoints, descriptors = detector.detectAndCompute(work_gray, None)

    log_step(
        "IMAGE_LOAD",
        f"Loaded '{original_name}' ({width}x{height}, EXIF orient={exif_orientation})",
        run_id=run_id,
        details={
            "filename": original_name,
            "transposed_size": [width, height],
            "work_size": [work_w, work_h],
            "exif_orientation": exif_orientation,
            "focal_35mm": focal_35mm,
            "timestamp": timestamp.isoformat() if timestamp else None,
            "timestamp_source": ts_source,
            "detector": detector_name,
            "keypoints": len(keypoints),
        },
        db_path=db_path,
    )

    return ImageInfo(
        path=path,
        original_name=original_name,
        width=width,
        height=height,
        work_width=work_w,
        work_height=work_h,
        exif_orientation=exif_orientation,
        focal_35mm=focal_35mm,
        timestamp=timestamp,
        timestamp_source=ts_source,
        small_gray=small_gray,
        work_gray=work_gray,
        keypoints=tuple(keypoints),
        descriptors=descriptors,
        detector_name=detector_name,
        exif_timestamp=exif_timestamp,
        sha256=file_hash,
    )


def _compute_shift_tolerant_ncc(small_a: np.ndarray, small_b: np.ndarray) -> float:
    """Compute coarse shift-aligned Normalized Cross-Correlation in [0, 1]."""
    ha, wa = small_a.shape[:2]
    hb, wb = small_b.shape[:2]

    if (ha, wa) != (hb, wb):
        aspect_a = wa / float(ha)
        aspect_b = wb / float(hb)
        if abs(aspect_a - aspect_b) > 0.25:
            return 0.0
        small_b = cv2.resize(small_b, (wa, ha), interpolation=cv2.INTER_AREA)

    a_f = small_a.astype(np.float32)
    b_f = small_b.astype(np.float32)

    try:
        hann = cv2.createHanningWindow((wa, ha), cv2.CV_32F)
        (dx, dy), _ = cv2.phaseCorrelate(a_f, b_f, hann)
    except cv2.error:
        dx, dy = 0.0, 0.0

    # Clamp extreme bogus shifts to 35% of image dimensions
    max_dx = wa * 0.35
    max_dy = ha * 0.35
    if abs(dx) > max_dx or abs(dy) > max_dy:
        dx, dy = 0.0, 0.0

    shift_x = int(round(-dx))
    shift_y = int(round(-dy))

    x0 = max(0, shift_x)
    y0 = max(0, shift_y)
    x1 = min(wa, wa + shift_x)
    y1 = min(ha, ha + shift_y)

    if (x1 - x0) < wa * 0.35 or (y1 - y0) < ha * 0.35:
        crop_a = a_f
        crop_b = b_f
    else:
        crop_a = a_f[y0:y1, x0:x1]
        crop_b = b_f[y0 - shift_y : y1 - shift_y, x0 - shift_x : x1 - shift_x]

    a_zero = crop_a - float(np.mean(crop_a))
    b_zero = crop_b - float(np.mean(crop_b))
    denom = float(np.sqrt(np.sum(a_zero * a_zero) * np.sum(b_zero * b_zero)))
    if denom < 1e-6:
        return 0.0
    corr = float(np.sum(a_zero * b_zero) / denom)
    return max(0.0, min(1.0, corr))


def _match_keypoints(
    info_a: ImageInfo, info_b: ImageInfo
) -> tuple[np.ndarray, np.ndarray, int, int]:
    """Match keypoints between two images and filter with RANSAC Fundamental matrix."""
    if info_a.descriptors is None or info_b.descriptors is None:
        return np.empty((0, 2)), np.empty((0, 2)), 0, 0
    if len(info_a.keypoints) < 4 or len(info_b.keypoints) < 4:
        return np.empty((0, 2)), np.empty((0, 2)), 0, 0

    norm_type = cv2.NORM_L2 if info_a.detector_name == "SIFT" else cv2.NORM_HAMMING
    matcher = cv2.BFMatcher(norm_type)
    knn_matches = matcher.knnMatch(info_a.descriptors, info_b.descriptors, k=2)

    good_matches: list[cv2.DMatch] = []
    for pair in knn_matches:
        if len(pair) < 2:
            continue
        m, n = pair
        if m.distance < 0.75 * n.distance:
            good_matches.append(m)

    good_count = len(good_matches)
    if good_count < 8:
        pts_a = np.float32([info_a.keypoints[m.queryIdx].pt for m in good_matches])
        pts_b = np.float32([info_b.keypoints[m.trainIdx].pt for m in good_matches])
        return pts_a, pts_b, good_count, 0

    pts_a = np.float32([info_a.keypoints[m.queryIdx].pt for m in good_matches])
    pts_b = np.float32([info_b.keypoints[m.trainIdx].pt for m in good_matches])
    _, mask = cv2.findFundamentalMat(pts_a, pts_b, cv2.FM_RANSAC, 3.0, 0.99)
    if mask is None:
        return pts_a, pts_b, good_count, 0

    inlier_mask = mask.ravel().astype(bool)
    pts_a_in = pts_a[inlier_mask]
    pts_b_in = pts_b[inlier_mask]
    return pts_a_in, pts_b_in, good_count, int(np.sum(inlier_mask))


def compute_pair_similarity(
    info_a: ImageInfo,
    info_b: ImageInfo,
    settings: dict[str, Any],
    *,
    run_id: str | None = None,
    db_path: Path | None = None,
    require_valid: bool = True,
) -> dict[str, Any]:
    """Score pairwise similarity using filename time closeness and pixel/feature matching."""
    pixel_ncc = _compute_shift_tolerant_ncc(info_a.small_gray, info_b.small_gray)
    pts_a_in, pts_b_in, good_count, inlier_count = _match_keypoints(info_a, info_b)

    inlier_ratio = (inlier_count / float(good_count)) if good_count > 0 else 0.0
    feature_score = min(1.0, inlier_count / 120.0) * 0.6 + min(1.0, inlier_ratio) * 0.4
    visual_similarity = 0.45 * pixel_ncc + 0.55 * feature_score

    dt_seconds: float | None = None
    time_score: float | None = None
    ts_priority_source = "none"

    if info_a.timestamp is not None and info_b.timestamp is not None:
        dt_seconds = abs((info_a.timestamp - info_b.timestamp).total_seconds())
        max_window = max(10.0, float(settings.get("max_time_window_sec", 120.0)))
        decay_scale = max_window / 4.0
        time_score = math.exp(-dt_seconds / decay_scale)
        if info_a.timestamp_source == "filename" and info_b.timestamp_source == "filename":
            ts_priority_source = "filename"
        else:
            ts_priority_source = f"{info_a.timestamp_source}+{info_b.timestamp_source}"

    min_visual = float(settings.get("min_visual_similarity", 0.22))
    time_weight = max(0.0, min(1.0, float(settings.get("time_priority_weight", 0.55))))

    is_visually_compatible = not (
        visual_similarity < min_visual and inlier_count < 15 and pixel_ncc < 0.50
    )

    if require_valid and not is_visually_compatible:
        combined_score = 0.0
    elif time_score is not None:
        combined_score = time_weight * time_score + (1.0 - time_weight) * visual_similarity
    else:
        combined_score = visual_similarity

    result = {
        "pixel_ncc": round(pixel_ncc, 4),
        "good_matches": good_count,
        "inliers": inlier_count,
        "inlier_ratio": round(inlier_ratio, 4),
        "feature_score": round(feature_score, 4),
        "visual_similarity": round(visual_similarity, 4),
        "dt_seconds": round(dt_seconds, 2) if dt_seconds is not None else None,
        "time_score": round(time_score, 4) if time_score is not None else None,
        "timestamp_priority_source": ts_priority_source,
        "is_visually_compatible": is_visually_compatible,
        "combined_score": round(combined_score, 4),
        "pts_a": pts_a_in,
        "pts_b": pts_b_in,
    }

    log_step(
        "PAIR_SIMILARITY",
        (
            f"Compared '{info_a.original_name}' vs '{info_b.original_name}': "
            f"combined={result['combined_score']:.3f} (vis={result['visual_similarity']:.3f}, "
            f"ncc={result['pixel_ncc']:.3f}, inliers={inlier_count}, dt={result['dt_seconds']}s)"
        ),
        run_id=run_id,
        details={
            "a": info_a.original_name,
            "b": info_b.original_name,
            "pixel_ncc": result["pixel_ncc"],
            "good_matches": good_count,
            "inliers": inlier_count,
            "visual_similarity": result["visual_similarity"],
            "dt_seconds": result["dt_seconds"],
            "time_score": result["time_score"],
            "timestamp_priority_source": ts_priority_source,
            "is_visually_compatible": is_visually_compatible,
            "combined_score": result["combined_score"],
        },
        db_path=db_path,
    )
    return result


def _filename_lr_hint(name: str) -> str | None:
    stem = Path(name).stem.lower()
    if re.search(r"(^|[_\-\s])(l|left)([_\-\s]|$)", stem):
        return "left"
    if re.search(r"(^|[_\-\s])(r|right)([_\-\s]|$)", stem):
        return "right"
    return None


def detect_left_right(
    info_a: ImageInfo,
    info_b: ImageInfo,
    match_data: dict[str, Any],
    *,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Determine which image is the LEFT-eye view and which is the RIGHT-eye view."""
    pts_a: np.ndarray = match_data["pts_a"]
    pts_b: np.ndarray = match_data["pts_b"]
    w = float(info_a.work_width)
    h = float(info_a.work_height)

    n_pose = 0
    cam_b_in_a = np.zeros(3, dtype=np.float64)
    horiz_ratio = 0.0
    parallax_y_corr = 0.0

    if len(pts_a) >= 8:
        dx = pts_b[:, 0] - pts_a[:, 0]
        y_norm = pts_a[:, 1] / max(1.0, h)
        if np.std(dx) > 1e-6 and np.std(y_norm) > 1e-6:
            parallax_y_corr = float(np.corrcoef(y_norm, dx)[0, 1])
            if math.isnan(parallax_y_corr):
                parallax_y_corr = 0.0

        focal_px = 0.85 * max(w, h)
        if info_a.focal_35mm is not None:
            est_f = (info_a.focal_35mm / 36.0) * max(w, h)
            focal_px = max(0.5 * max(w, h), min(2.0 * max(w, h), est_f))

        K = np.array(
            [[focal_px, 0.0, w / 2.0], [0.0, focal_px, h / 2.0], [0.0, 0.0, 1.0]],
            dtype=np.float64,
        )

        E, mask_e = cv2.findEssentialMat(
            pts_a, pts_b, K, method=cv2.RANSAC, prob=0.999, threshold=1.5
        )
        if E is not None and E.shape == (3, 3):
            n_pose, R, t, _ = cv2.recoverPose(E, pts_a, pts_b, K, mask=mask_e)
            cam_b_in_a = (-R.T @ t).reshape(3)
            norm_c = float(np.linalg.norm(cam_b_in_a))
            if norm_c > 1e-9:
                horiz_ratio = float(abs(cam_b_in_a[0]) / norm_c)

    chosen_left = info_a
    chosen_right = info_b
    method = "essential_matrix"
    confidence = 0.5

    if n_pose >= 12 and horiz_ratio >= 0.15:
        if cam_b_in_a[0] > 0:
            chosen_left, chosen_right = info_a, info_b
        else:
            chosen_left, chosen_right = info_b, info_a
        inlier_strength = min(1.0, n_pose / 60.0)
        confidence = round(min(0.99, 0.5 * horiz_ratio + 0.5 * inlier_strength), 3)
    else:
        hint_a = _filename_lr_hint(info_a.original_name)
        hint_b = _filename_lr_hint(info_b.original_name)
        if hint_a == "left" or hint_b == "right":
            chosen_left, chosen_right = info_a, info_b
            method = "filename_hint"
            confidence = 0.75
        elif hint_a == "right" or hint_b == "left":
            chosen_left, chosen_right = info_b, info_a
            method = "filename_hint"
            confidence = 0.75
        elif abs(parallax_y_corr) > 0.20:
            if parallax_y_corr < 0:
                chosen_left, chosen_right = info_a, info_b
            else:
                chosen_left, chosen_right = info_b, info_a
            method = "parallax_y_corr"
            confidence = round(min(0.85, abs(parallax_y_corr)), 3)
        elif info_a.timestamp is not None and info_b.timestamp is not None:
            if info_a.timestamp <= info_b.timestamp:
                chosen_left, chosen_right = info_a, info_b
            else:
                chosen_left, chosen_right = info_b, info_a
            method = "chronological_fallback"
            confidence = 0.4
        else:
            method = "order_fallback"
            confidence = 0.3

    log_step(
        "LR_DETECTION",
        (
            f"Assigned LEFT='{chosen_left.original_name}', RIGHT='{chosen_right.original_name}' "
            f"via {method} (confidence={confidence:.3f}, n_pose={n_pose})"
        ),
        run_id=run_id,
        details={
            "left": chosen_left.original_name,
            "right": chosen_right.original_name,
            "method": method,
            "confidence": confidence,
            "n_pose_inliers": int(n_pose),
            "cam_b_in_a": [round(float(v), 4) for v in cam_b_in_a],
            "horiz_ratio": round(horiz_ratio, 4),
            "parallax_y_corr": round(parallax_y_corr, 4),
        },
        db_path=db_path,
    )

    return {
        "left": chosen_left,
        "right": chosen_right,
        "method": method,
        "confidence": confidence,
        "n_pose": int(n_pose),
        "cam_b_in_a": cam_b_in_a.tolist(),
        "horiz_ratio": horiz_ratio,
        "parallax_y_corr": parallax_y_corr,
    }


def _build_default_label(
    index: int, left: ImageInfo, right: ImageInfo
) -> str:
    timestamps = [t for t in (left.timestamp, right.timestamp) if t is not None]
    if timestamps:
        earliest = min(timestamps)
        return f"Scene {index:03d} ({earliest.strftime('%Y-%m-%d %H:%M')})"
    return f"Scene {index:03d}"


def group_scenes(
    infos: list[ImageInfo],
    settings: dict[str, Any],
    *,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], list[ImageInfo]]:
    """Group candidate images into stereo pairs using a timestamp sliding window."""
    n = len(infos)
    pair_window_sec = max(10.0, float(settings.get("pair_search_window_sec", 3600.0)))

    timed: list[tuple[int, datetime]] = []
    untimed: list[int] = []
    for idx, info in enumerate(infos):
        ts = info.timestamp or info.exif_timestamp
        if ts is not None:
            timed.append((idx, ts))
        else:
            untimed.append(idx)

    timed.sort(key=lambda item: item[1])
    pairs_to_eval: set[tuple[int, int]] = set()

    for p in range(len(timed)):
        idx_a, ts_a = timed[p]
        for q in range(p + 1, len(timed)):
            idx_b, ts_b = timed[q]
            if (ts_b - ts_a).total_seconds() > pair_window_sec:
                break
            a, b = (idx_a, idx_b) if idx_a < idx_b else (idx_b, idx_a)
            pairs_to_eval.add((a, b))

    for u_idx in untimed:
        for other_idx in range(n):
            if u_idx == other_idx:
                continue
            a, b = (u_idx, other_idx) if u_idx < other_idx else (other_idx, u_idx)
            pairs_to_eval.add((a, b))

    total_possible = n * (n - 1) // 2
    if n > 1:
        log_step(
            "SLIDING_WINDOW",
            (
                f"Evaluating {len(pairs_to_eval)}/{total_possible} candidate pair(s) "
                f"within {pair_window_sec:.0f}s window"
            ),
            run_id=run_id,
            details={
                "image_count": n,
                "evaluated_pairs": len(pairs_to_eval),
                "total_possible_pairs": total_possible,
                "pair_search_window_sec": pair_window_sec,
            },
            db_path=db_path,
        )

    candidates: list[tuple[float, int, int, dict[str, Any]]] = []
    for i, j in sorted(pairs_to_eval):
        sim = compute_pair_similarity(
            infos[i], infos[j], settings, run_id=run_id, db_path=db_path
        )
        if sim["is_visually_compatible"] and sim["combined_score"] > 0:
            candidates.append((sim["combined_score"], i, j, sim))

    candidates.sort(key=lambda item: item[0], reverse=True)

    used_indices: set[int] = set()
    groups: list[dict[str, Any]] = []

    for score, i, j, sim in candidates:
        if i in used_indices or j in used_indices:
            continue
        used_indices.add(i)
        used_indices.add(j)

        lr = detect_left_right(infos[i], infos[j], sim, run_id=run_id, db_path=db_path)
        label = _build_default_label(len(groups) + 1, lr["left"], lr["right"])
        groups.append(
            {
                "label": label,
                "left": lr["left"],
                "right": lr["right"],
                "similarity_score": sim["combined_score"],
                "visual_similarity": sim["visual_similarity"],
                "time_diff_seconds": sim["dt_seconds"],
                "lr_confidence": lr["confidence"],
                "lr_method": lr["method"],
            }
        )
        log_step(
            "SCENE_GROUP",
            (
                f"Formed '{label}': L='{lr['left'].original_name}' | "
                f"R='{lr['right'].original_name}' (score={score:.3f})"
            ),
            run_id=run_id,
            details={
                "label": label,
                "left": lr["left"].original_name,
                "right": lr["right"].original_name,
                "combined_score": score,
                "time_diff_seconds": sim["dt_seconds"],
                "lr_method": lr["method"],
            },
            db_path=db_path,
        )

    unpaired = [infos[idx] for idx in range(n) if idx not in used_indices]
    if unpaired:
        log_step(
            "SCENE_GROUP",
            f"{len(unpaired)} image(s) remained unpaired after grouping",
            run_id=run_id,
            level="WARNING",
            details={"unpaired": [u.original_name for u in unpaired]},
            db_path=db_path,
        )

    return groups, unpaired


def estimate_alignment_offset(
    left_path: Path,
    right_path: Path,
    *,
    reference_width: int = 1000,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> tuple[int, int, float]:
    """Estimate (offset_x, offset_y, rotation_deg) to align right image wrt left."""
    info_l = load_image_info(left_path, left_path.name, run_id=run_id, db_path=db_path)
    info_r = load_image_info(right_path, right_path.name, run_id=run_id, db_path=db_path)

    pts_l, pts_r, _, inliers = _match_keypoints(info_l, info_r)
    scale_to_ref = float(reference_width) / float(max(1, info_l.work_width))
    rotation_deg = 0.0

    if inliers >= 8 and len(pts_l) >= 8:
        affine_m, _ = cv2.estimateAffinePartial2D(
            pts_r, pts_l, method=cv2.RANSAC, ransacReprojThreshold=4.0
        )
        if affine_m is not None:
            raw_deg = math.degrees(math.atan2(float(affine_m[1, 0]), float(affine_m[0, 0])))
            rotation_deg = round(max(-5.0, min(5.0, raw_deg)), 1)

        if abs(rotation_deg) >= 0.05:
            rad = math.radians(rotation_deg)
            cos_a, sin_a = math.cos(rad), math.sin(rad)
            cx = info_r.work_width / 2.0
            cy = info_r.work_height / 2.0
            dx_c = pts_r[:, 0] - cx
            dy_c = pts_r[:, 1] - cy
            pts_r_rot_x = cx + dx_c * cos_a - dy_c * sin_a
            pts_r_rot_y = cy + dx_c * sin_a + dy_c * cos_a
            dx_med = float(np.median(pts_l[:, 0] - pts_r_rot_x))
            dy_med = float(np.median(pts_l[:, 1] - pts_r_rot_y))
        else:
            dx_med = float(np.median(pts_l[:, 0] - pts_r[:, 0]))
            dy_med = float(np.median(pts_l[:, 1] - pts_r[:, 1]))
        method = "feature_affine"
    else:
        ha, wa = info_l.small_gray.shape[:2]
        hb, wb = info_r.small_gray.shape[:2]
        small_r = (
            info_r.small_gray
            if (ha, wa) == (hb, wb)
            else cv2.resize(info_r.small_gray, (wa, ha), interpolation=cv2.INTER_AREA)
        )
        hann = cv2.createHanningWindow((wa, ha), cv2.CV_32F)
        (dx, dy), _ = cv2.phaseCorrelate(
            info_l.small_gray.astype(np.float32), small_r.astype(np.float32), hann
        )
        scale_small = float(reference_width) / float(max(1, wa))
        offset_x = int(max(-150, min(150, round(-dx * scale_small))))
        offset_y = int(max(-200, min(200, round(-dy * scale_small))))
        log_step(
            "AUTO_ALIGN",
            (
                f"Estimated alignment via phase_correlate: "
                f"offset_x={offset_x}, offset_y={offset_y}, rotation_deg=0.0"
            ),
            run_id=run_id,
            details={
                "method": "phase_correlate",
                "offset_x": offset_x,
                "offset_y": offset_y,
                "rotation_deg": 0.0,
            },
            db_path=db_path,
        )
        return offset_x, offset_y, 0.0

    offset_x = int(max(-150, min(150, round(dx_med * scale_to_ref))))
    offset_y = int(max(-200, min(200, round(dy_med * scale_to_ref))))

    log_step(
        "AUTO_ALIGN",
        (
            f"Estimated alignment via {method} ({inliers} inliers): "
            f"offset_x={offset_x}, offset_y={offset_y}, rotation_deg={rotation_deg}"
        ),
        run_id=run_id,
        details={
            "method": method,
            "inliers": inliers,
            "offset_x": offset_x,
            "offset_y": offset_y,
            "rotation_deg": rotation_deg,
        },
        db_path=db_path,
    )
    return offset_x, offset_y, rotation_deg


def save_normalized_image(
    src_path: Path,
    dest_dir: Path,
    original_name: str,
    *,
    max_dim: int | None = None,
) -> tuple[str, int, int]:
    """Save image at full resolution (or capped if max_dim > 0), transposing EXIF orientation when needed."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    cap_dim = max_dim if max_dim is not None else config.MAX_STORED_IMAGE_DIM
    safe_orig = Path(original_name).name
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(safe_orig).stem) or "image"
    ext = Path(safe_orig).suffix.lower()
    if ext not in {".jpg", ".jpeg", ".png", ".webp"}:
        ext = ".jpg"

    candidate_name = f"{stem}{ext}"
    dest_path = dest_dir / candidate_name
    if dest_path.exists():
        candidate_name = f"{stem}_{uuid.uuid4().hex[:8]}{ext}"
        dest_path = dest_dir / candidate_name

    copy_verbatim = False
    with Image.open(src_path) as img:
        orig_orient = 1
        try:
            exif = img.getexif()
            if exif:
                orig_orient = int(exif.get(274, 1) or 1)
        except Exception:
            orig_orient = 1

        w0, h0 = img.size
        needs_resize = cap_dim > 0 and max(w0, h0) > cap_dim
        if orig_orient == 1 and not needs_resize and Path(safe_orig).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
            copy_verbatim = True
            width, height = w0, h0
        else:
            # IMPORTANT: transpose BEFORE mutating EXIF tag 274; Pillow caches getexif() on img.
            normalized = ImageOps.exif_transpose(img)
            exif_bytes: bytes | None = None
            try:
                out_exif = normalized.getexif()
                if out_exif:
                    out_exif[274] = 1
                    exif_bytes = out_exif.tobytes()
            except Exception:
                exif_bytes = None
            nw, nh = normalized.size
            if cap_dim > 0 and max(nw, nh) > cap_dim:
                scale = cap_dim / float(max(nw, nh))
                new_size = (max(1, int(round(nw * scale))), max(1, int(round(nh * scale))))
                normalized = normalized.resize(new_size, Image.Resampling.LANCZOS)

            if ext in {".jpg", ".jpeg"}:
                out_img = normalized.convert("RGB")
                if exif_bytes:
                    try:
                        out_img.save(
                            dest_path,
                            format="JPEG",
                            quality=95,
                            subsampling=0,
                            optimize=True,
                            progressive=True,
                            exif=exif_bytes,
                        )
                    except Exception:
                        out_img.save(
                            dest_path,
                            format="JPEG",
                            quality=95,
                            subsampling=0,
                            optimize=True,
                            progressive=True,
                        )
                else:
                    out_img.save(
                        dest_path,
                        format="JPEG",
                        quality=95,
                        subsampling=0,
                        optimize=True,
                        progressive=True,
                    )
            elif ext == ".webp":
                out_img = normalized.convert("RGB")
                if exif_bytes:
                    try:
                        out_img.save(dest_path, format="WEBP", quality=95, exif=exif_bytes)
                    except Exception:
                        out_img.save(dest_path, format="WEBP", quality=95)
                else:
                    out_img.save(dest_path, format="WEBP", quality=95)
            else:
                out_img = normalized.convert("RGBA" if normalized.mode in ("RGBA", "LA") else "RGB")
                out_img.save(dest_path, format="PNG")
            width, height = out_img.size

    if copy_verbatim:
        shutil.copy2(src_path, dest_path)

    return candidate_name, width, height


def rotate_image_file_cw(
    src_path: Path,
    degrees_cw: int,
    dest_path: Path | None = None,
) -> tuple[int, int]:
    """Rotate an image clockwise by 90/180/270 degrees, writing atomically."""
    deg = int(degrees_cw) % 360
    target_path = dest_path if dest_path is not None else src_path
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ext = target_path.suffix.lower()

    with Image.open(src_path) as img:
        # IMPORTANT: transpose BEFORE mutating EXIF tag 274; Pillow caches getexif() on img.
        normalized = ImageOps.exif_transpose(img)
        exif_bytes: bytes | None = None
        try:
            out_exif = normalized.getexif()
            if out_exif:
                out_exif[274] = 1
                exif_bytes = out_exif.tobytes()
        except Exception:
            exif_bytes = None

        if deg == 0:
            if target_path != src_path:
                shutil.copy2(src_path, target_path)
            return normalized.size
        if deg == 90:
            rotated = normalized.transpose(Image.Transpose.ROTATE_270)
        elif deg == 180:
            rotated = normalized.transpose(Image.Transpose.ROTATE_180)
        elif deg == 270:
            rotated = normalized.transpose(Image.Transpose.ROTATE_90)
        else:
            raise ValueError(f"Unsupported rotation degrees: {degrees_cw}")

        tmp_path = target_path.with_name(f".{target_path.stem}.rot_{uuid.uuid4().hex[:8]}{target_path.suffix}")
        try:
            if ext in {".jpg", ".jpeg"}:
                out_img = rotated.convert("RGB")
                save_kwargs: dict[str, Any] = {
                    "format": "JPEG",
                    "quality": 95,
                    "subsampling": 0,
                    "optimize": True,
                    "progressive": True,
                }
                if exif_bytes:
                    try:
                        out_img.save(tmp_path, exif=exif_bytes, **save_kwargs)
                    except Exception:
                        out_img.save(tmp_path, **save_kwargs)
                else:
                    out_img.save(tmp_path, **save_kwargs)
            elif ext == ".webp":
                out_img = rotated.convert("RGB")
                if exif_bytes:
                    try:
                        out_img.save(tmp_path, format="WEBP", quality=95, exif=exif_bytes)
                    except Exception:
                        out_img.save(tmp_path, format="WEBP", quality=95)
                else:
                    out_img.save(tmp_path, format="WEBP", quality=95)
            else:
                out_img = rotated.convert("RGBA" if rotated.mode in ("RGBA", "LA") else "RGB")
                out_img.save(tmp_path, format="PNG")
            width, height = out_img.size
            os.replace(tmp_path, target_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    return width, height


def _score_sky_up_orientation(rgb_arr: np.ndarray) -> float:
    """Return upright sky-up score for an RGB image array (higher = sky more likely on top)."""
    h, w = rgb_arr.shape[:2]
    if h < 16 or w < 16:
        return 0.0
    strip = max(8, int(round(h * 0.32)))

    hsv = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2HSV)
    hue = hsv[:, :, 0]
    sat = hsv[:, :, 1]
    val = hsv[:, :, 2]

    gray = cv2.cvtColor(rgb_arr, cv2.COLOR_RGB2GRAY).astype(np.float32)
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    grad = np.hypot(gx, gy)

    blue_sky = (hue >= 85) & (hue <= 135) & (sat >= 28) & (val >= 90)
    overcast_sky = (val >= 175) & (sat <= 50) & (grad <= 18.0)
    sky_mask = (blue_sky | overcast_sky).astype(np.float32)

    sky_top = float(np.mean(sky_mask[:strip, :]))
    sky_bot = float(np.mean(sky_mask[h - strip :, :]))
    sky_diff = sky_top - sky_bot

    lum_top = float(np.mean(val[:strip, :]))
    lum_bot = float(np.mean(val[h - strip :, :]))
    lum_diff = (lum_top - lum_bot) / 255.0

    r_top = float(np.mean(rgb_arr[:strip, :, 0]))
    b_top = float(np.mean(rgb_arr[:strip, :, 2]))
    r_bot = float(np.mean(rgb_arr[h - strip :, :, 0]))
    b_bot = float(np.mean(rgb_arr[h - strip :, :, 2]))
    cool_diff = max(-1.0, min(1.0, ((b_top - r_top) - (b_bot - r_bot)) / 255.0))

    grad_top = float(np.mean(grad[:strip, :]))
    grad_bot = float(np.mean(grad[h - strip :, :]))
    tex_diff = max(-1.0, min(1.0, (grad_bot - grad_top) / 45.0))

    return 0.45 * sky_diff + 0.22 * lum_diff + 0.13 * cool_diff + 0.20 * tex_diff


def _load_thumb_rgb(path: Path, max_dim: int = 320) -> np.ndarray:
    with Image.open(path) as img:
        normalized = ImageOps.exif_transpose(img).convert("RGB")
        normalized.thumbnail((max_dim, max_dim), Image.Resampling.BILINEAR)
        return np.array(normalized, dtype=np.uint8)


def estimate_sky_up_rotation(
    left_path: Path,
    right_path: Path,
    *,
    run_id: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Estimate clockwise rotation (0/90/180/270) to orient sky at the top."""
    thumb_l = _load_thumb_rgb(left_path, max_dim=320)
    thumb_r = _load_thumb_rgb(right_path, max_dim=320)

    rot_codes = {
        0: None,
        90: cv2.ROTATE_90_CLOCKWISE,
        180: cv2.ROTATE_180,
        270: cv2.ROTATE_90_COUNTERCLOCKWISE,
    }
    scores: dict[int, float] = {}
    for deg, code in rot_codes.items():
        arr_l = thumb_l if code is None else cv2.rotate(thumb_l, code)
        arr_r = thumb_r if code is None else cv2.rotate(thumb_r, code)
        scores[deg] = 0.5 * (
            _score_sky_up_orientation(arr_l) + _score_sky_up_orientation(arr_r)
        )

    baseline_axis = "unknown"
    try:
        info_l = load_image_info(left_path, left_path.name, run_id=run_id, db_path=db_path)
        info_r = load_image_info(right_path, right_path.name, run_id=run_id, db_path=db_path)
        pts_l, pts_r, _, inliers = _match_keypoints(info_l, info_r)
        if inliers >= 12 and len(pts_l) >= 12:
            med_dx = float(np.median(np.abs(pts_r[:, 0] - pts_l[:, 0])))
            med_dy = float(np.median(np.abs(pts_r[:, 1] - pts_l[:, 1])))
            if med_dx >= 2.2 * max(1.0, med_dy):
                baseline_axis = "horizontal"
                scores[0] += 0.12
                scores[180] += 0.12
            elif med_dy >= 2.2 * max(1.0, med_dx):
                baseline_axis = "vertical"
                scores[90] += 0.12
                scores[270] += 0.12
    except Exception:
        baseline_axis = "unknown"

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    best_rot, best_score = ranked[0]
    second_score = ranked[1][1]
    margin_over_zero = best_score - scores[0]
    confidence = round(max(0.0, min(1.0, best_score - second_score)), 3)

    chosen_rot = 0
    if best_rot != 0 and best_score >= 0.08 and margin_over_zero >= 0.10:
        chosen_rot = best_rot

    rounded_scores = {str(k): round(v, 4) for k, v in scores.items()}
    log_step(
        "AUTO_ROTATE_SKY",
        (
            f"Sky-up check for '{left_path.name}' / '{right_path.name}': "
            f"rotate_cw={chosen_rot}° (best={best_rot}°, score={best_score:.3f}, "
            f"baseline={baseline_axis}, conf={confidence:.3f})"
        ),
        run_id=run_id,
        details={
            "left": left_path.name,
            "right": right_path.name,
            "chosen_rot_cw": chosen_rot,
            "best_rot_cw": best_rot,
            "confidence": confidence,
            "baseline_axis": baseline_axis,
            "scores": rounded_scores,
        },
        db_path=db_path,
    )
    return {
        "rotate_cw": chosen_rot,
        "confidence": confidence,
        "scores": rounded_scores,
        "baseline_axis": baseline_axis,
    }
