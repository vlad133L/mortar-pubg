#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Color/shape marker detection for screenshots and recorded game footage.

This module analyzes image pixels only. It does not access another process,
read game memory, inject code, or intercept game input.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Iterable

import cv2
import numpy as np
from PIL import Image


COLOR_RANGES = {
    # OpenCV HSV hue is 0..179.
    "Оранжевый": (5, 19, 150, 255, 150, 255),
    "Жёлтый": (20, 38, 150, 255, 150, 255),
    "Зелёный": (39, 89, 125, 255, 120, 255),
    "Синий": (90, 135, 125, 255, 120, 255),
}


@dataclass(frozen=True)
class MarkerCandidate:
    color: str
    kind: str             # "player", "target", or "other"
    x: float              # detected point in source-image pixels
    y: float
    box: tuple[int, int, int, int]
    area: int
    fill_ratio: float
    aspect_ratio: float
    confidence: float


def _classify_shape(x: int, y: int, w: int, h: int, area: int, cx: float, cy: float) -> tuple[str, float, float, float]:
    fill = area / max(1.0, float(w * h))
    aspect = w / max(1.0, float(h))

    # A filled, compact circle with a small center dot is treated as player marker.
    if 0.67 <= fill <= 0.95 and 0.78 <= aspect <= 1.28:
        confidence = max(0.0, 1.0 - abs(fill - 0.80) / 0.35 - abs(aspect - 1.0) / 0.65)
        return "player", float(cx), float(cy), confidence

    # A hollow teardrop/pin has a lower fill ratio and is taller than it is wide.
    if 0.34 <= fill <= 0.66 and h >= w * 0.95 and 0.52 <= aspect <= 1.12:
        # For a map pin, its geographic anchor is the tip at the bottom, not its centroid.
        confidence = max(0.0, 1.0 - abs(fill - 0.52) / 0.25 - abs(aspect - 0.83) / 0.60)
        return "target", x + w / 2.0, float(y + h - 1), confidence

    return "other", float(cx), float(cy), 0.15



def _merge_composite_player_markers(candidates: list[MarkerCandidate]) -> list[MarkerCandidate]:
    """Join PUBG's nested green-ring + yellow-centre player glyph.

    The old detector treated the green outer ring as a pin and the yellow
    square inside it as a weak player.  In the Training map these two colour
    components are one composite player symbol.  Pair only tightly nested
    components, so unrelated nearby map icons are not merged.
    """
    if not candidates:
        return candidates

    greens = [c for c in candidates if c.color == "Зелёный" and c.box[2] >= 8 and c.box[3] >= 8]
    yellows = [c for c in candidates if c.color == "Жёлтый" and c.box[2] >= 5 and c.box[3] >= 5]
    used_yellow: set[int] = set()
    paired_green: dict[int, MarkerCandidate] = {}

    for gi, outer in enumerate(greens):
        gx, gy, gw, gh = outer.box
        gcx, gcy = gx + gw / 2.0, gy + gh / 2.0
        possible = []
        for yi, inner in enumerate(yellows):
            if yi in used_yellow:
                continue
            ix, iy, iw, ih = inner.box
            icx, icy = ix + iw / 2.0, iy + ih / 2.0
            # Inner yellow square must be smaller and almost concentric.
            if iw > gw * 0.92 or ih > gh * 0.92:
                continue
            if abs(icx - gcx) > max(2.5, gw * 0.22) or abs(icy - gcy) > max(2.5, gh * 0.22):
                continue
            if ix < gx - 2 or iy < gy - 2 or ix + iw > gx + gw + 2 or iy + ih > gy + gh + 2:
                continue
            scale_ratio = (iw / max(1, gw) + ih / max(1, gh)) / 2.0
            centre_error = math.hypot(icx - gcx, icy - gcy)
            score = centre_error + abs(scale_ratio - 0.68) * 4.0
            possible.append((score, yi, inner))

        if possible:
            _score, yi, inner = min(possible, key=lambda item: item[0])
            used_yellow.add(yi)
            # The outer ring is the most stable anchor for this icon.
            paired_green[gi] = replace(
                outer,
                color="Зелёный/жёлтый",
                kind="player",
                x=gcx,
                y=gcy,
                area=max(outer.area, inner.area),
                confidence=max(0.90, min(0.98, 0.90 + 0.04 * (1.0 - min(1.0, _score / 5.0)))),
            )

    if not paired_green:
        return candidates

    remove_ids = set()
    for gi, outer in enumerate(greens):
        if gi in paired_green:
            remove_ids.add(id(outer))
            # Remove the paired yellow centre too.
            merged = paired_green[gi]
            for inner in yellows:
                ix, iy, iw, ih = inner.box
                mx, my, mw, mh = merged.box
                if (inner.color == "Жёлтый" and
                    abs((ix + iw / 2) - (mx + mw / 2)) <= max(2.5, mw * 0.22) and
                    abs((iy + ih / 2) - (my + mh / 2)) <= max(2.5, mh * 0.22) and
                    iw <= mw * 0.92 and ih <= mh * 0.92 and
                    ix >= mx - 2 and iy >= my - 2 and
                    ix + iw <= mx + mw + 2 and iy + ih <= my + mh + 2):
                    remove_ids.add(id(inner))
                    break

    out = [c for c in candidates if id(c) not in remove_ids]
    out.extend(paired_green.values())
    out.sort(key=lambda c: (c.confidence, c.area), reverse=True)
    return out

def detect_markers(image: Image.Image, color_mode: str = "Авто (4 цвета)", min_area: int = 18) -> list[MarkerCandidate]:
    """Find saturated green/orange/yellow/blue marker-like blobs in an image.

    Shape is used in addition to color so a yellow player circle and a yellow
    target pin can be separated. Results still need visual confirmation.
    """
    if image is None:
        raise ValueError("Сначала загрузите изображение.")
    rgb = np.asarray(image.convert("RGB"))
    if rgb.size == 0:
        return []
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)

    colors = list(COLOR_RANGES) if color_mode.startswith("Авто") else [color_mode]
    candidates: list[MarkerCandidate] = []
    kernel = np.ones((2, 2), dtype=np.uint8)

    for color_name in colors:
        if color_name not in COLOR_RANGES:
            continue
        h1, h2, s1, s2, v1, v2 = COLOR_RANGES[color_name]
        mask = cv2.inRange(
            hsv,
            np.array([h1, s1, v1], dtype=np.uint8),
            np.array([h2, s2, v2], dtype=np.uint8),
        )
        # Close tiny gaps but do not erode small icons; markers can be only ~10 px wide.
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        count, _labels, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)

        for index in range(1, count):
            x, y, w, h, area = (int(v) for v in stats[index])
            if area < max(8, int(min_area)) or area > 1800:
                continue
            if w < 8 or h < 8 or w > 65 or h > 65:
                continue
            aspect = w / max(1.0, float(h))
            if not 0.50 <= aspect <= 1.50:
                continue
            cx, cy = (float(v) for v in centers[index])
            kind, point_x, point_y, confidence = _classify_shape(x, y, w, h, area, cx, cy)
            fill = area / max(1.0, float(w * h))
            candidates.append(
                MarkerCandidate(
                    color=color_name,
                    kind=kind,
                    x=point_x,
                    y=point_y,
                    box=(x, y, w, h),
                    area=area,
                    fill_ratio=fill,
                    aspect_ratio=aspect,
                    confidence=confidence,
                )
            )

    # Suppress duplicate detections caused by neighbouring components/masks.
    candidates.sort(key=lambda c: (c.confidence, c.area), reverse=True)
    deduped: list[MarkerCandidate] = []
    for candidate in candidates:
        if any((candidate.x - old.x) ** 2 + (candidate.y - old.y) ** 2 < 7 ** 2 for old in deduped):
            continue
        deduped.append(candidate)
    return _merge_composite_player_markers(deduped)


def image_from_video_frame(path: str, frame_index: int = 0) -> tuple[Image.Image, int]:
    """Read a frame from a video file; returns (RGB PIL image, total frame count)."""
    capture = cv2.VideoCapture(path)
    try:
        if not capture.isOpened():
            raise ValueError("Не удалось открыть видеофайл.")
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = float(capture.get(cv2.CAP_PROP_FPS) or 0)
        if total > 0:
            frame_index = max(0, min(frame_index, total - 1))
        capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
        ok, frame = capture.read()
        if not ok or frame is None:
            raise ValueError("Не удалось прочитать выбранный кадр видео.")
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        return Image.fromarray(rgb), total
    finally:
        capture.release()


class VideoFrameReader:
    """Reusable reader for frame-by-frame review of a local video recording."""

    def __init__(self, path: str):
        self.capture = cv2.VideoCapture(path)
        if not self.capture.isOpened():
            self.capture.release()
            raise ValueError("Не удалось открыть видеофайл.")
        self.total_frames = int(self.capture.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        self.fps = float(self.capture.get(cv2.CAP_PROP_FPS) or 0.0)
        if not np.isfinite(self.fps) or self.fps <= 0 or self.fps > 240:
            self.fps = 30.0
        self.current_index = -1

    def read(self, frame_index: int) -> Image.Image:
        if self.capture is None or not self.capture.isOpened():
            raise ValueError("Источник видео уже закрыт.")
        if self.total_frames > 0:
            frame_index = max(0, min(int(frame_index), self.total_frames - 1))
        else:
            frame_index = max(0, int(frame_index))

        # Sequential reads are cheaper and more accurate for common codecs.
        if frame_index == self.current_index + 1:
            ok, frame = self.capture.read()
        else:
            self.capture.set(cv2.CAP_PROP_POS_FRAMES, frame_index)
            ok, frame = self.capture.read()
        if not ok or frame is None:
            raise ValueError("Не удалось прочитать кадр видео.")
        self.current_index = frame_index
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        return Image.fromarray(rgb)

    def release(self) -> None:
        if self.capture is not None:
            self.capture.release()
            self.capture = None


def detect_map_viewport(
    image: Image.Image,
    expected_aspect: float = 1.0,
) -> tuple[tuple[float, float, float, float], float] | None:
    """Detect a rectangular in-game map viewport from long image boundaries.

    This is deliberately conservative: it only returns a rectangle when four
    strong, roughly straight edges form a region with an aspect ratio close to
    the selected map profile. It does not infer the coastline or map contents.
    The returned box is (left, top, right, bottom) in source-image pixels.
    """
    if image is None:
        raise ValueError("Сначала загрузите изображение.")
    if not np.isfinite(expected_aspect) or expected_aspect <= 0:
        raise ValueError("Неверное соотношение сторон профиля карты.")

    rgb_full = np.asarray(image.convert("RGB"))
    if rgb_full.size == 0:
        return None
    source_h, source_w = rgb_full.shape[:2]

    # Keep the analysis fast on large desktop captures while preserving enough
    # detail to locate long panel boundaries.
    analysis_limit = 1800
    scale = min(1.0, analysis_limit / float(max(source_w, source_h)))
    if scale < 1.0:
        resized_w = max(1, int(round(source_w * scale)))
        resized_h = max(1, int(round(source_h * scale)))
        rgb = cv2.resize(rgb_full, (resized_w, resized_h), interpolation=cv2.INTER_AREA)
    else:
        rgb = rgb_full
    height, width = rgb.shape[:2]
    if width < 320 or height < 240:
        return None

    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    lab = cv2.GaussianBlur(lab, (3, 3), 0.65)

    # Color-gradient profiles reveal panel boundaries much more reliably than
    # a single Canny contour: each candidate is averaged along a long edge.
    grad_x = np.linalg.norm(lab[:, 2:, :] - lab[:, :-2, :], axis=2)
    grad_y = np.linalg.norm(lab[2:, :, :] - lab[:-2, :, :], axis=2)
    vertical_profile = grad_x[int(0.06 * height):int(0.96 * height), :].mean(axis=0)
    horizontal_profile = grad_y[:, int(0.10 * width):int(0.94 * width)].mean(axis=1)

    def strong_peaks(profile: np.ndarray, lo: int, hi: int, top_n: int = 28):
        smoothed = cv2.GaussianBlur(profile.astype(np.float32).reshape(1, -1), (0, 0), sigmaX=1.25).ravel()
        lo = max(2, int(lo))
        hi = min(len(smoothed) - 2, int(hi))
        if hi <= lo:
            return []
        values = smoothed[lo:hi]
        baseline = float(np.median(values))
        mad = float(np.median(np.abs(values - baseline)))
        threshold = baseline + max(2.0, 1.25 * mad)
        order = np.argsort(values)[::-1] + lo
        min_distance = max(8, int(round(min(width, height) * 0.008)))
        found: list[tuple[int, float]] = []
        for raw_index in order:
            index = int(raw_index)
            score = float(smoothed[index])
            if score < threshold:
                break
            if any(abs(index - old_index) < min_distance for old_index, _ in found):
                continue
            found.append((index + 1, score))
            if len(found) >= top_n:
                break
        return found

    x_peaks = strong_peaks(vertical_profile, 0.08 * width, 0.96 * width)
    y_peaks = strong_peaks(horizontal_profile, 0.04 * height, 0.99 * height)
    if len(x_peaks) < 2 or len(y_peaks) < 2:
        return None

    minimum_side = 0.35 * min(width, height)
    max_ratio_error = math.log(1.12)  # allow mild viewport stretching, reject unrelated panels
    best = None
    for left, left_score in x_peaks:
        for right, right_score in x_peaks:
            if right <= left:
                continue
            box_width = right - left
            if box_width < minimum_side:
                continue
            for top, top_score in y_peaks:
                for bottom, bottom_score in y_peaks:
                    if bottom <= top:
                        continue
                    box_height = bottom - top
                    if box_height < minimum_side:
                        continue
                    ratio = box_width / float(box_height)
                    ratio_error = abs(math.log(ratio / expected_aspect))
                    if ratio_error > max_ratio_error:
                        continue
                    edge_scores = (left_score, right_score, top_score, bottom_score)
                    if min(edge_scores) < 8.0:
                        continue
                    edge_strength = float(np.mean(np.log1p(edge_scores)))
                    score = edge_strength - 2.5 * ratio_error
                    if best is None or score > best[0]:
                        best = (score, left, top, right, bottom, edge_scores, ratio_error)

    if best is None:
        return None

    _score, left, top, right, bottom, edge_scores, ratio_error = best
    edge_quality = float(np.clip(np.mean(edge_scores) / 45.0, 0.0, 1.0))
    ratio_quality = float(np.clip(1.0 - ratio_error / max_ratio_error, 0.0, 1.0))
    confidence = 0.65 * edge_quality + 0.35 * ratio_quality
    if confidence < 0.58:
        return None

    # Convert detected coordinates back to the original source resolution.
    inv_scale = 1.0 / scale
    box = (
        max(0.0, min(float(source_w), left * inv_scale)),
        max(0.0, min(float(source_h), top * inv_scale)),
        max(0.0, min(float(source_w), right * inv_scale)),
        max(0.0, min(float(source_h), bottom * inv_scale)),
    )
    if box[2] - box[0] < 30 or box[3] - box[1] < 30:
        return None
    return box, confidence


def detect_markers_in_viewport(
    image: Image.Image,
    viewport: tuple[float, float, float, float],
    color_mode: str = "Авто (4 цвета)",
) -> list[MarkerCandidate]:
    """Detect player/target markers inside a viewport with scale-adaptive fallback.

    NVIDIA screenshots can have different resolutions and UI scales. The map crop
    is normalized to a roughly 1200 px wide image before detection. If the strict
    HSV detector finds too few marker types, a relaxed HSV/shape pass is used.
    Returned coordinates and boxes are converted back to the original image.
    """
    left, top, right, bottom = viewport
    x0 = max(0, int(round(left)))
    y0 = max(0, int(round(top)))
    x1 = min(image.width, int(round(right)))
    y1 = min(image.height, int(round(bottom)))
    if x1 <= x0 or y1 <= y0:
        return []

    crop = image.crop((x0, y0, x1, y1)).convert("RGB")
    crop_w, crop_h = crop.size
    # Normalize viewport width so small UI-scaled markers survive the min-size
    # thresholds and large screenshots do not exceed the detector's max bounds.
    scale = max(0.45, min(3.0, 1200.0 / max(1, crop_w)))
    norm_w = max(1, int(round(crop_w * scale)))
    norm_h = max(1, int(round(crop_h * scale)))
    rgb = cv2.cvtColor(np.asarray(crop), cv2.COLOR_RGB2BGR)
    if (norm_w, norm_h) != (crop_w, crop_h):
        interp = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA
        rgb = cv2.resize(rgb, (norm_w, norm_h), interpolation=interp)
    norm_image = Image.fromarray(cv2.cvtColor(rgb, cv2.COLOR_BGR2RGB))

    strict = detect_markers(norm_image, color_mode=color_mode, min_area=10)
    players = [c for c in strict if c.kind == "player" and c.confidence >= 0.35]
    targets = [c for c in strict if c.kind == "target" and c.confidence >= 0.35]
    relaxed: list[MarkerCandidate] = []
    if not players or not targets:
        relaxed = _detect_markers_relaxed(norm_image, color_mode=color_mode)

    # Merge both passes and suppress duplicate points from color masks / passes.
    merged = sorted(strict + relaxed, key=lambda c: (c.confidence, c.area), reverse=True)
    deduped: list[MarkerCandidate] = []
    for candidate in merged:
        if any(
            old.kind == candidate.kind
            and (candidate.x - old.x) ** 2 + (candidate.y - old.y) ** 2 < 10 ** 2
            for old in deduped
        ):
            continue
        deduped.append(candidate)

    # Convert normalized crop coordinates into original screenshot coordinates.
    converted: list[MarkerCandidate] = []
    inv_scale = 1.0 / scale
    for c in deduped:
        bx, by, bw, bh = c.box
        converted.append(
            MarkerCandidate(
                color=c.color,
                kind=c.kind,
                x=x0 + c.x * inv_scale,
                y=y0 + c.y * inv_scale,
                box=(
                    int(round(x0 + bx * inv_scale)),
                    int(round(y0 + by * inv_scale)),
                    max(1, int(round(bw * inv_scale))),
                    max(1, int(round(bh * inv_scale))),
                ),
                area=max(1, int(round(c.area * inv_scale * inv_scale))),
                fill_ratio=c.fill_ratio,
                aspect_ratio=c.aspect_ratio,
                confidence=c.confidence,
            )
        )
    return _merge_composite_player_markers(converted)


def _detect_markers_relaxed(image: Image.Image, color_mode: str = "Авто (4 цвета)") -> list[MarkerCandidate]:
    """Second-pass detector for compressed, dim, or UI-scaled screenshots."""
    rgb = np.asarray(image.convert("RGB"))
    if rgb.size == 0:
        return []
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    # Wider hue and lower saturation/value thresholds tolerate NVIDIA compression,
    # display capture gamma, and accessibility/UI color settings.
    ranges = {
        "Оранжевый": (3, 23, 65, 255, 70, 255),
        "Жёлтый": (18, 43, 65, 255, 70, 255),
        "Зелёный": (37, 92, 60, 255, 65, 255),
        "Синий": (88, 140, 60, 255, 65, 255),
    }
    colors = list(ranges) if color_mode.startswith("Авто") else [color_mode]
    candidates: list[MarkerCandidate] = []
    kernel = np.ones((3, 3), dtype=np.uint8)

    for name in colors:
        if name not in ranges:
            continue
        h1, h2, s1, s2, v1, v2 = ranges[name]
        mask = cv2.inRange(
            hsv,
            np.array([h1, s1, v1], dtype=np.uint8),
            np.array([h2, s2, v2], dtype=np.uint8),
        )
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        count, _labels, stats, centers = cv2.connectedComponentsWithStats(mask, connectivity=8)
        for idx in range(1, count):
            x, y, w, h, area = (int(v) for v in stats[idx])
            if area < 12 or area > 4200 or w < 6 or h < 6 or w > 82 or h > 82:
                continue
            aspect = w / max(1.0, float(h))
            if not 0.48 <= aspect <= 1.48:
                continue
            fill = area / max(1.0, float(w * h))
            cx, cy = (float(v) for v in centers[idx])

            # Filled round/square player glyph (sometimes with a center dot).
            if 0.55 <= fill <= 1.0 and 0.68 <= aspect <= 1.32:
                score_fill = 1.0 - abs(fill - 0.82) / 0.52
                score_aspect = 1.0 - abs(aspect - 1.0) / 0.55
                confidence = max(0.0, min(0.92, 0.52 + 0.22 * score_fill + 0.18 * score_aspect))
                kind, px, py = "player", cx, cy
            # Hollow pin/teardrop: taller than wide, with an open or hollow body.
            elif 0.16 <= fill <= 0.78 and h >= w * 0.82 and 0.50 <= aspect <= 1.22:
                score_fill = 1.0 - abs(fill - 0.45) / 0.55
                score_aspect = 1.0 - abs(aspect - 0.82) / 0.62
                confidence = max(0.0, min(0.90, 0.48 + 0.24 * score_fill + 0.18 * score_aspect))
                kind, px, py = "target", x + w / 2.0, float(y + h - 1)
            else:
                continue

            if confidence < 0.50:
                continue
            candidates.append(
                MarkerCandidate(
                    color=name,
                    kind=kind,
                    x=float(px),
                    y=float(py),
                    box=(x, y, w, h),
                    area=area,
                    fill_ratio=fill,
                    aspect_ratio=aspect,
                    confidence=confidence,
                )
            )

    candidates.sort(key=lambda c: (c.confidence, c.area), reverse=True)
    deduped: list[MarkerCandidate] = []
    for candidate in candidates:
        if any((candidate.x - old.x) ** 2 + (candidate.y - old.y) ** 2 < 10 ** 2 for old in deduped):
            continue
        deduped.append(candidate)
    return deduped
