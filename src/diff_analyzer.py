"""Compute pixel difference maps and associate high-difference regions with DOM nodes."""

from pathlib import Path

import cv2
import numpy as np
from PIL import Image


def read_rgb(path: Path):
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB"))


def _align_canvas(image, height, width):
    h, w = image.shape[:2]
    if h == height and w == width:
        return image
    canvas = np.full((height, width, 3), 255, dtype=image.dtype)
    copy_h, copy_w = min(h, height), min(w, width)
    canvas[:copy_h, :copy_w] = image[:copy_h, :copy_w]
    return canvas


def diff_map(target, rendered):
    h = max(target.shape[0], rendered.shape[0])
    w = max(target.shape[1], rendered.shape[1])
    t = _align_canvas(target, h, w).astype(np.float32)
    r = _align_canvas(rendered, h, w).astype(np.float32)
    return np.abs(t - r).mean(axis=2) / 255.0


def match_dom(region, elements, limit=5):
    x, y, width, height = region
    region_area = width * height
    matches = []
    for element in elements:
        box = element["box"]
        left, top = box["x"], box["y"]
        right, bottom = left + box["width"], top + box["height"]
        overlap_width = max(0, min(right, x + width) - max(left, x))
        overlap_height = max(0, min(bottom, y + height) - max(top, y))
        overlap = overlap_width * overlap_height
        if not overlap:
            continue
        node_area = box["width"] * box["height"]
        coverage = overlap / node_area
        iou = overlap / (region_area + node_area - overlap)
        if coverage >= 0.15 or iou >= 0.05:
            rank = 0.7 * iou + 0.3 * coverage
            matches.append((rank, element))
    matches.sort(key=lambda match: match[0], reverse=True)
    return [element for _, element in matches[:limit]]


def locate_regions(error_map, elements, top_k=3):
    # Close small gaps between nearby changed pixels before scoring components.
    severity = np.round(error_map * 255).astype(np.uint8)
    threshold, _ = cv2.threshold(severity, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    changed = severity > max(12, round(threshold))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    mask = cv2.morphologyEx(changed.astype(np.uint8), cv2.MORPH_CLOSE, kernel)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    # Use only original high-error pixels when scoring merged components.
    weights = error_map[changed]
    scores = np.bincount(labels[changed], weights=weights, minlength=len(stats))
    candidates = []
    for label, (x, y, width, height, area) in enumerate(stats[1:], start=1):
        if area >= 9 and scores[label] > 0:
            candidates.append((float(scores[label]), (int(x), int(y), int(width), int(height))))
    candidates.sort(key=lambda candidate: candidate[0], reverse=True)
    return [
        {
            "id": number,
            "box": dict(zip(("x", "y", "width", "height"), box)),
            "difference_score": round(score, 3),
            "dom": match_dom(box, elements),
        }
        for number, (score, box) in enumerate(candidates[:top_k], start=1)
    ]


def draw_regions(rendered, regions, path: Path, target=None):
    base = rendered
    if target is not None:
        aligned_target = _align_canvas(target, rendered.shape[0], rendered.shape[1])
        base = np.clip(0.75 * rendered.astype(np.float32) + 0.25 * aligned_target.astype(np.float32), 0, 255).astype(np.uint8)
    annotated = cv2.cvtColor(base, cv2.COLOR_RGB2BGR)
    height_img, width_img = annotated.shape[:2]
    grid_color = (210, 210, 210)
    tick_color = (90, 90, 90)
    for x in range(100, width_img, 100):
        cv2.line(annotated, (x, 0), (x, height_img - 1), grid_color, 1)
        cv2.putText(annotated, str(x), (x + 2, 12),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.38, tick_color, 1, cv2.LINE_AA)
    for y in range(100, height_img, 100):
        cv2.line(annotated, (0, y), (width_img - 1, y), grid_color, 1)
        cv2.putText(annotated, str(y), (2, y - 3),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.38, tick_color, 1, cv2.LINE_AA)
    for region in regions:
        box = region["box"]
        x, y, width, height = (box[k] for k in ("x", "y", "width", "height"))
        red = (0, 0, 255)
        cv2.rectangle(annotated, (x, y), (x + width - 1, y + height - 1), red, 2)
        label_x = min(x, max(0, width_img - 22))
        label_y = min(max(0, y - 22), max(0, height_img - 22))
        cv2.rectangle(annotated, (label_x, label_y), (label_x + 21, label_y + 21), red, -1)
        cv2.putText(annotated, str(region["id"]), (label_x + 4, label_y + 16),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 2, cv2.LINE_AA)
    Image.fromarray(cv2.cvtColor(annotated, cv2.COLOR_BGR2RGB)).save(path)
