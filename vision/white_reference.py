"""Bounded, camera-coordinate white-tray flat-field calibration.

The input must be raw (or consistently undistorted) BGR, NOT globally white-
balanced. Corners are the same locked TL/TR/BR/BL corners used at capture and
inference. HSV is only a white-sample gate/diagnostic; hue is never corrected.
Grid coordinates are normalized tray coordinates, independent of tray mm size.
No camera, configuration, detector or filesystem activity occurs on import.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import numbers
import os
import tempfile

import cv2
import numpy as np

DEFAULT_SETTINGS = dict(
    enabled=False, path="white_reference_map.json", rows=8, cols=8, frames=25,
    strength=0.5, s_max=70, v_min=150, v_max=245, min_pixels=40,
    min_fraction=0.2, min_valid_fraction=0.75, gain_min=0.85, gain_max=1.15,
    min_frame_fraction=0.8, max_temporal_cv=0.04,
)
# Fixed resource ceilings also bound malicious calibration files and images.
_MAX_PIXELS = 8_388_608
_MAX_FRAME_BYTES = 512 * 1024 * 1024
_MAX_SAMPLES = 262_144
_MAX_CELL_SAMPLES = 4096
_MAX_FILE_BYTES = 4 * 1024 * 1024
_SCHEMA = "white_reference_map"
_VERSION = 1
_ALGORITHM = "bgr-grid-v1"
_RUNTIME_KEYS = {"enabled", "path", "strength", "gain_min", "gain_max"}
_BUILD_KEYS = set(DEFAULT_SETTINGS) - _RUNTIME_KEYS
_CELL_KEYS = {"valid", "reason", "spatial_pixels", "sampled_pixels",
              "white_pixels", "white_fraction", "valid_frames", "temporal_cv",
              "bgr", "hsv"}
_ROOT_KEYS = {"schema", "version", "algorithm", "id", "settings", "image_shape",
              "corners", "context", "target_bgr", "cells", "valid_mask", "gains",
              "frames", "valid_cells", "total_cells", "valid_fraction"}


def _number(value, name, low, high, integer=False):
    kind = numbers.Integral if integer else numbers.Real
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, kind):
        raise ValueError(f"{name} must be a {'integer' if integer else 'number'}")
    try:
        finite = math.isfinite(float(value))
    except (ValueError, OverflowError):
        finite = False
    if not finite or not low <= value <= high:
        raise ValueError(f"{name} must be finite in [{low}, {high}]")
    return int(value) if integer else float(value)


def validate_settings(settings=None):
    """Return a complete independent settings dict, rejecting typos/coercions.

    min_frame_fraction: a spatial pixel must pass the white gate in at least
    this fraction of captured frames; a cell must also have this fraction of
    sufficiently populated frames. max_temporal_cv: maximum channel relative
    RMS variation of per-frame robust BGR medians (not pixel noise).
    """
    if settings is None:
        settings = {}
    if not isinstance(settings, dict) or set(settings) - set(DEFAULT_SETTINGS):
        raise ValueError("unknown settings or settings is not a dict")
    out = dict(DEFAULT_SETTINGS)
    out.update(settings)
    if type(out["enabled"]) is not bool:
        raise ValueError("enabled must be boolean")
    path = out["path"]
    if not isinstance(path, str) or not path or "\x00" in path or len(path) > 1024:
        raise ValueError("path must be a nonempty string of at most 1024 characters")
    for name, low, high in (("rows", 2, 32), ("cols", 2, 32), ("frames", 3, 60),
                             ("s_max", 0, 255), ("v_min", 0, 255),
                             ("v_max", 0, 255), ("min_pixels", 1, _MAX_CELL_SAMPLES)):
        out[name] = _number(out[name], name, low, high, integer=True)
    for name, low, high in (("strength", 0, 1), ("min_fraction", 0.001, 1),
                             ("min_valid_fraction", 0.001, 1),
                             ("gain_min", 0.5, 1), ("gain_max", 1, 2),
                             ("min_frame_fraction", 0.5, 1),
                             ("max_temporal_cv", 0.001, 0.5)):
        out[name] = _number(out[name], name, low, high)
    if out["v_min"] >= out["v_max"]:
        raise ValueError("v_min must be less than v_max")
    if out["min_pixels"] * out["rows"] * out["cols"] > _MAX_SAMPLES:
        raise ValueError("grid and min_pixels exceed the spatial sample budget")
    return out


def _shape(shape, allow_pair=False):
    if not isinstance(shape, (tuple, list)) or len(shape) not in ((2, 3) if allow_pair else (3,)):
        raise ValueError("image_shape must be [height, width, 3]")
    height = _number(shape[0], "height", 1, 8192, True)
    width = _number(shape[1], "width", 1, 8192, True)
    if len(shape) == 3 and _number(shape[2], "channels", 3, 3, True) != 3:
        raise ValueError("BGR image must have three channels")
    if height * width > _MAX_PIXELS:
        raise ValueError("image exceeds pixel budget")
    return [height, width, 3]


def _image(image):
    if not isinstance(image, np.ndarray) or image.dtype != np.uint8:
        raise ValueError("expected uint8 BGR ndarray")
    return _shape(image.shape)


def _array(value, shape, name, low, high):
    # Do not silently coerce booleans, numeric strings, NaN or object arrays.
    if isinstance(value, np.ndarray):
        if value.shape != tuple(shape) or value.dtype.kind not in "iuf":
            raise ValueError(f"invalid {name} array")
        if not np.isfinite(value).all() or (value < low).any() or (value > high).any():
            raise ValueError(f"invalid {name} values")
        return value.astype(np.float64)
    def visit(item, dims):
        if not dims:
            return _number(item, name, low, high)
        if not isinstance(item, (list, tuple)) or len(item) != dims[0]:
            raise ValueError(f"invalid {name} shape")
        return [visit(child, dims[1:]) for child in item]
    return np.asarray(visit(value, tuple(shape)), dtype=np.float64)


def _geometry(corners, shape):
    q = _array(corners, (4, 2), "corners", 0, 8191)
    if (q[:, 0] > shape[1] - 1).any() or (q[:, 1] > shape[0] - 1).any():
        raise ValueError("corners lie outside image")
    edges = np.roll(q, -1, axis=0) - q
    cross = edges[:, 0] * np.roll(edges[:, 1], -1) - edges[:, 1] * np.roll(edges[:, 0], -1)
    area = 0.5 * float(np.sum(q[:, 0] * np.roll(q[:, 1], -1) - q[:, 1] * np.roll(q[:, 0], -1)))
    if area < 16 or (np.sum(edges * edges, axis=1) < 4).any() or (cross <= 1e-4).any():
        raise ValueError("corners must be a nondegenerate clockwise convex TL/TR/BR/BL quad")
    if q[:2, 1].mean() >= q[2:, 1].mean() or q[[0, 3], 0].mean() >= q[[1, 2], 0].mean():
        raise ValueError("corners are not in TL/TR/BR/BL order")
    transform = cv2.getPerspectiveTransform(q.astype(np.float32),
                                           np.float32([[0, 0], [1, 0], [1, 1], [0, 1]]))
    denom = q[:, 0] * transform[2, 0] + q[:, 1] * transform[2, 1] + transform[2, 2]
    if not np.isfinite(transform).all() or (np.abs(denom) < 1e-9).any() or not ((denom > 0).all() or (denom < 0).all()):
        raise ValueError("degenerate perspective transform")
    recovered = cv2.perspectiveTransform(q.astype(np.float32).reshape(-1, 1, 2), transform).reshape(4, 2)
    if not np.isfinite(recovered).all() or np.max(np.abs(recovered - [[0, 0], [1, 0], [1, 1], [0, 1]])) > 1e-3:
        raise ValueError("unstable perspective transform")
    return q, transform


def _canonical(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _context(value):
    if not isinstance(value, dict):
        raise ValueError("context must be a JSON object")
    nodes = [0]
    def visit(item, depth):
        nodes[0] += 1
        if depth > 16 or nodes[0] > 10000:
            raise ValueError("context exceeds complexity budget")
        if item is None or type(item) in (bool, str):
            return
        if type(item) in (int, float):
            _number(item, "context number", -(2 ** 53), 2 ** 53)
        elif type(item) is list:
            for child in item:
                visit(child, depth + 1)
        elif type(item) is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("context keys must be strings")
                visit(child, depth + 1)
        else:
            raise ValueError("context must contain only JSON types")
    visit(value, 0)
    encoded = _canonical(value)
    if len(encoded) > 65536:
        raise ValueError("context exceeds size budget")
    return json.loads(encoded)


def _identity(payload):
    return hashlib.sha256(_canonical({k: v for k, v in payload.items() if k != "id"}).encode("utf-8")).hexdigest()


def _coordinates(left, top, width, height, transform):
    xy = np.empty((height, width, 2), dtype=np.float32)
    xy[:, :, 0] = np.arange(left, left + width, dtype=np.float32)[None, :]
    xy[:, :, 1] = np.arange(top, top + height, dtype=np.float32)[:, None]
    projected = cv2.perspectiveTransform(xy.reshape(-1, 1, 2), transform).reshape(height, width, 2)
    # OpenCV emits (0,0) at a projective pole. Never mistake that for the
    # tray's TL corner when processing a full frame outside the quad.
    denominator = xy[:, :, 0] * transform[2, 0] + xy[:, :, 1] * transform[2, 1] + transform[2, 2]
    projected[np.abs(denominator) < 1e-9] = np.nan
    return projected


def _inside(uv):
    # float32 homography roundoff can put a boundary point just below zero.
    epsilon = 1e-7
    return np.isfinite(uv).all(axis=2) & (uv[:, :, 0] >= -epsilon) & (uv[:, :, 0] <= 1 + epsilon) & (uv[:, :, 1] >= -epsilon) & (uv[:, :, 1] <= 1 + epsilon)


def _quad_mask(left, top, width, height, corners):
    """Exact source-coordinate half planes exclude even subpixel exterior."""
    xs = np.arange(left, left + width, dtype=np.float64)[None, :]
    ys = np.arange(top, top + height, dtype=np.float64)[:, None]
    mask = np.ones((height, width), dtype=bool)
    for start, end in zip(corners, np.roll(corners, -1, axis=0)):
        edge = end - start
        mask &= edge[0] * (ys - start[1]) - edge[1] * (xs - start[0]) >= 0
    return mask


def _sample_locations(shape, corners, transform, settings, counts_only=False):
    """Deterministic unique SOURCE pixels, never rectified/duplicated samples.

    Projection is stripe-bounded; sorting groups each original pixel exactly
    once. At most 262144 sampled pixels overall and 4096 per cell are retained.
    """
    left, top = np.floor(corners.min(axis=0)).astype(int)
    right, bottom = np.ceil(corners.max(axis=0)).astype(int)
    width, height = right - left + 1, bottom - top + 1
    labels = np.full((height, width), -1, dtype=np.int16)
    rows, cols = settings["rows"], settings["cols"]
    for offset in range(0, height, 128):
        uv = _coordinates(left, top + offset, width, min(128, height - offset), transform)
        inside = _inside(uv) & _quad_mask(left, top + offset, width, uv.shape[0], corners)
        safe = np.where(inside[:, :, None], np.clip(uv, 0, 1), 0)
        ids = np.minimum((safe[:, :, 1] * rows).astype(int), rows - 1) * cols + np.minimum((safe[:, :, 0] * cols).astype(int), cols - 1)
        labels[offset:offset + uv.shape[0]][inside] = ids[inside]
    indices = np.flatnonzero(labels.ravel() >= 0)
    cell_ids = labels.ravel()[indices]
    counts = np.bincount(cell_ids, minlength=rows * cols)
    if counts_only:
        return counts.tolist()
    order = np.argsort(cell_ids, kind="stable")
    indices = indices[order]
    cap = min(_MAX_CELL_SAMPLES, _MAX_SAMPLES // (rows * cols))
    result, start = [], 0
    for count in counts:
        count = int(count)
        selected = indices[start:start + count]
        if count > cap:
            selected = selected[np.linspace(0, count - 1, cap, dtype=int)]
        result.append((selected // width + top, selected % width + left, count))
        start += count
    return result


def _reason(cell, settings):
    if cell["white_pixels"] < settings["min_pixels"] or cell["white_fraction"] < settings["min_fraction"]:
        return "insufficient_spatial_white"
    if cell["valid_frames"] < math.ceil(settings["frames"] * settings["min_frame_fraction"]):
        return "insufficient_frames"
    if cell["bgr"] is None or min(cell["bgr"]) < 1:
        return "dark_channels"
    if cell["temporal_cv"] is None or cell["temporal_cv"] > settings["max_temporal_cv"]:
        return "unstable"
    return "ok"


def _cell_stats(frames, ys, xs, spatial_pixels, settings):
    sampled = len(ys)
    cell = dict(valid=False, reason="insufficient_spatial_white", spatial_pixels=int(spatial_pixels),
                sampled_pixels=sampled, white_pixels=0, white_fraction=0.0,
                valid_frames=0, temporal_cv=None, bgr=None, hsv=None)
    if sampled == 0:
        return cell
    bgr = np.stack([frame[ys, xs] for frame in frames], axis=0)
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    good = ((hsv[:, :, 1] <= settings["s_max"]) & (hsv[:, :, 2] >= settings["v_min"]) &
            (hsv[:, :, 2] <= settings["v_max"]))
    reliable = good.sum(axis=0) >= math.ceil(len(frames) * settings["min_frame_fraction"])
    count = int(reliable.sum())
    cell["white_pixels"] = count
    cell["white_fraction"] = count / sampled
    if count:
        # Only accepted observations of reliable DISTINCT spatial pixels enter
        # robust statistics. Rejected frames must not bias the reference even
        # if min_frame_fraction is deliberately relaxed to 0.5.
        accepted_observations = good & reliable[None, :]
        reference = np.median(bgr[accepted_observations], axis=0)
        cell["bgr"] = reference.tolist()
        cell["hsv"] = np.median(hsv[accepted_observations], axis=0).tolist()
        frame_medians = []
        for index in range(len(frames)):
            accepted = good[index] & reliable
            n = int(accepted.sum())
            if n >= settings["min_pixels"] and n / sampled >= settings["min_fraction"]:
                frame_medians.append(np.median(bgr[index, accepted], axis=0))
        cell["valid_frames"] = len(frame_medians)
        if frame_medians:
            delta = (np.asarray(frame_medians) - reference) / np.maximum(reference, 1)
            cell["temporal_cv"] = float(np.sqrt(np.mean(delta * delta, axis=0)).max())
    cell["reason"] = _reason(cell, settings)
    cell["valid"] = cell["reason"] == "ok"
    return cell


def _derived(cells, rows, cols):
    refs = [c["bgr"] for row in cells for c in row if c["valid"]]
    if not refs:
        raise ValueError("no valid white-reference cells")
    # ONE common achromatic brightness corrects shading AND channel cast.
    # A separate per-cell gray target would leave spatial shading untouched.
    brightness = float(np.median(np.asarray(refs)))
    target = [brightness] * 3
    gains = np.ones((rows, cols, 3), dtype=np.float64)
    for y, row in enumerate(cells):
        for x, cell in enumerate(row):
            if cell["valid"]:
                gains[y, x] = np.clip(brightness / np.asarray(cell["bgr"]), 0.5, 2.0)
    # Invalid cells deliberately stay unit; never nearest-neighbor extrapolate
    # an unbounded hole. Bilinear blending toward unit is finite and local.
    return target, gains


def _validate_payload(payload):
    if not isinstance(payload, dict) or set(payload) != _ROOT_KEYS:
        raise ValueError("invalid white-reference schema keys")
    if payload["schema"] != _SCHEMA or type(payload["version"]) is not int or payload["version"] != _VERSION or payload["algorithm"] != _ALGORITHM:
        raise ValueError("unsupported white-reference schema/version/algorithm")
    settings = validate_settings(payload["settings"])
    if set(payload["settings"]) != set(DEFAULT_SETTINGS):
        raise ValueError("incomplete stored settings")
    shape = _shape(payload["image_shape"])
    if shape[0] * shape[1] * 3 * settings["frames"] > _MAX_FRAME_BYTES:
        raise ValueError("capture exceeds frame byte budget")
    corners, transform = _geometry(payload["corners"], shape)
    _context(payload["context"])
    rows, cols = settings["rows"], settings["cols"]
    _number(payload["frames"], "frames", settings["frames"], settings["frames"], True)
    _number(payload["total_cells"], "total_cells", rows * cols, rows * cols, True)
    cells, mask = payload["cells"], payload["valid_mask"]
    if not isinstance(cells, list) or len(cells) != rows or not isinstance(mask, list) or len(mask) != rows:
        raise ValueError("invalid cell/mask row count")
    valid_count, spatial_total = 0, 0
    spatial_counts = _sample_locations(shape, corners, transform, settings, counts_only=True)
    cap = min(_MAX_CELL_SAMPLES, _MAX_SAMPLES // (rows * cols))
    for y, row in enumerate(cells):
        if not isinstance(row, list) or len(row) != cols or not isinstance(mask[y], list) or len(mask[y]) != cols:
            raise ValueError("invalid cell/mask column count")
        for x, cell in enumerate(row):
            if not isinstance(cell, dict) or set(cell) != _CELL_KEYS or type(cell["valid"]) is not bool:
                raise ValueError("invalid cell schema")
            if type(mask[y][x]) is not bool or mask[y][x] != cell["valid"]:
                raise ValueError("invalid valid_mask")
            spatial = _number(cell["spatial_pixels"], "spatial_pixels", 0, shape[0] * shape[1], True)
            sampled = _number(cell["sampled_pixels"], "sampled_pixels", 0, cap, True)
            if spatial != spatial_counts[y * cols + x] or sampled != min(spatial, cap):
                raise ValueError("inconsistent spatial sampling metadata")
            white = _number(cell["white_pixels"], "white_pixels", 0, sampled, True)
            fraction = _number(cell["white_fraction"], "white_fraction", 0, 1)
            if abs(fraction - (white / sampled if sampled else 0)) > 1e-12:
                raise ValueError("inconsistent white_fraction")
            frame_count = _number(cell["valid_frames"], "valid_frames", 0, settings["frames"], True)
            if (cell["bgr"] is None) != (white == 0) or (cell["hsv"] is None) != (white == 0):
                raise ValueError("inconsistent reference availability")
            if white:
                _array(cell["bgr"], (3,), "cell BGR", 0, 255)
                hsv = _array(cell["hsv"], (3,), "cell HSV", 0, 255)
                if hsv[0] > 179 or hsv[1] > settings["s_max"] or not settings["v_min"] <= hsv[2] <= settings["v_max"]:
                    raise ValueError("HSV reference outside accepted white gate")
                if max(cell["bgr"]) > settings["v_max"]:
                    raise ValueError("BGR reference outside accepted white gate")
            elif frame_count:
                raise ValueError("frames without spatial white samples")
            if (cell["temporal_cv"] is None) != (frame_count == 0):
                raise ValueError("inconsistent temporal statistics")
            if frame_count:
                _number(cell["temporal_cv"], "temporal_cv", 0, 255)
            reason = _reason(cell, settings)
            if cell["reason"] != reason or cell["valid"] != (reason == "ok"):
                raise ValueError("inconsistent cell validity/reason")
            valid_count += int(cell["valid"])
            spatial_total += spatial
    if spatial_total > shape[0] * shape[1]:
        raise ValueError("inflated spatial pixel count")
    _number(payload["valid_cells"], "valid_cells", valid_count, valid_count, True)
    fraction = _number(payload["valid_fraction"], "valid_fraction", 0, 1)
    if abs(fraction - valid_count / (rows * cols)) > 1e-12 or fraction < settings["min_valid_fraction"]:
        raise ValueError("insufficient/inconsistent valid cell coverage")
    target, gains = _derived(cells, rows, cols)
    stored_target = _array(payload["target_bgr"], (3,), "target_bgr", 1, 255)
    stored_gains = _array(payload["gains"], (rows, cols, 3), "gains", 0.5, 2)
    if np.max(np.abs(stored_target - target)) > 1e-9 or np.max(np.abs(stored_gains - gains)) > 1e-9:
        raise ValueError("inconsistent target or gains")
    identity = payload["id"]
    if not isinstance(identity, str) or len(identity) != 64 or identity != _identity(payload):
        raise ValueError("invalid calibration identity/checksum")
    return settings, shape, corners, transform, gains


class WhiteReferenceMap:
    """Versioned white-background gain grid, built offline and applied by crop.

    Build requires exactly settings.frames equally sized uint8 BGR frames.
    Invalid cells use unit gain; invalid coverage rejects the entire capture.
    apply() uses cell-center, edge-clamped bilinear gains in original-camera
    coordinates. It does not perform or combine with global white balance.
    """

    def __init__(self, payload):
        settings, shape, corners, transform, gains = _validate_payload(payload)
        self._payload = copy.deepcopy(payload)
        self._settings = settings
        self._shape = shape
        self._corners = corners
        self._transform = transform
        self._gains = gains.astype(np.float32)

    @classmethod
    def build(cls, frames, corners, settings=None, context=None):
        settings = validate_settings(settings)
        if not isinstance(frames, (list, tuple)) or len(frames) != settings["frames"]:
            raise ValueError("capture must contain exactly settings.frames frames")
        shape = _image(frames[0])
        if shape[0] * shape[1] * 3 * len(frames) > _MAX_FRAME_BYTES:
            raise ValueError("capture exceeds frame byte budget")
        for frame in frames[1:]:
            if _image(frame) != shape:
                raise ValueError("all capture frames must have equal image shape")
        corners, transform = _geometry(corners, shape)
        context = _context(context)
        samples = _sample_locations(shape, corners, transform, settings)
        flat = [_cell_stats(frames, ys, xs, spatial, settings) for ys, xs, spatial in samples]
        rows, cols = settings["rows"], settings["cols"]
        valid = sum(int(cell["valid"]) for cell in flat)
        if valid / (rows * cols) < settings["min_valid_fraction"]:
            raise ValueError(f"insufficient valid white cells: {valid}/{rows * cols}")
        cells = [flat[y * cols:(y + 1) * cols] for y in range(rows)]
        target, gains = _derived(cells, rows, cols)
        payload = dict(schema=_SCHEMA, version=_VERSION, algorithm=_ALGORITHM,
                       settings=settings, image_shape=shape, corners=corners.tolist(),
                       context=context, target_bgr=target, cells=cells,
                       valid_mask=[[cell["valid"] for cell in row] for row in cells],
                       gains=gains.tolist(), frames=len(frames), valid_cells=valid,
                       total_cells=rows * cols, valid_fraction=valid / (rows * cols))
        payload["id"] = _identity(payload)
        return cls(payload)

    def apply(self, bgr, origin=(0, 0), strength=None, gain_min=None, gain_max=None):
        """Return a corrected uint8 copy; origin=(x,y) is in original pixels.

        Effective gain = 1 + strength * (clip(grid_gain, min, max) - 1).
        The input is never modified. Pixels outside the calibrated quad remain
        byte-identical. Crops must lie fully inside the capture image.
        """
        shape = _image(bgr)
        if not isinstance(origin, (tuple, list)) or len(origin) != 2:
            raise ValueError("origin must be an integer (x, y) pair")
        x = _number(origin[0], "origin x", 0, self._shape[1] - 1, True)
        y = _number(origin[1], "origin y", 0, self._shape[0] - 1, True)
        if x + shape[1] > self._shape[1] or y + shape[0] > self._shape[0]:
            raise ValueError("crop lies outside calibration image")
        strength = self._settings["strength"] if strength is None else _number(strength, "strength", 0, 1)
        lo = self._settings["gain_min"] if gain_min is None else _number(gain_min, "gain_min", 0.5, 1)
        hi = self._settings["gain_max"] if gain_max is None else _number(gain_max, "gain_max", 1, 2)
        result = bgr.copy()
        if strength == 0 or (lo == 1 and hi == 1):
            return result
        gains = np.clip(self._gains, lo, hi)
        rows, cols = self._settings["rows"], self._settings["cols"]
        for offset in range(0, shape[0], 128):
            height = min(128, shape[0] - offset)
            uv = _coordinates(x, y + offset, shape[1], height, self._transform)
            inside = _inside(uv) & _quad_mask(x, y + offset, shape[1], height, self._corners)
            if not inside.any():
                continue
            # Index only valid pixels; pathological/nonfinite projections never
            # reach float->integer conversion or index outside the gain grid.
            points = uv[inside]
            gx = np.clip(points[:, 0] * cols - 0.5, 0, cols - 1)
            gy = np.clip(points[:, 1] * rows - 0.5, 0, rows - 1)
            x0, y0 = gx.astype(np.int32), gy.astype(np.int32)
            x1, y1 = np.minimum(x0 + 1, cols - 1), np.minimum(y0 + 1, rows - 1)
            wx = (gx - x0.astype(np.float32))[:, None]
            wy = (gy - y0.astype(np.float32))[:, None]
            gain = ((1 - wy) * ((1 - wx) * gains[y0, x0] + wx * gains[y0, x1]) +
                    wy * ((1 - wx) * gains[y1, x0] + wx * gains[y1, x1]))
            source = bgr[offset:offset + height][inside]
            corrected = np.clip(np.rint(source * (1 + strength * (gain - 1))), 0, 255).astype(np.uint8)
            result[offset:offset + height][inside] = corrected
        return result

    def compatible(self, image_shape, corners, context, settings=None):
        """False on invalid/mismatched inputs. Runtime knobs require no rebuild.

        The locked corners must agree within 0.0001 pixel; do not feed noisy
        live detections here. Context must include camera/intrinsics/exposure/
        distortion state and tray dimensions/height as relevant to integration.
        """
        try:
            shape = _shape(image_shape, allow_pair=True)
            q, _ = _geometry(corners, shape)
            if shape != self._shape or np.max(np.abs(q - self._corners)) > 1e-4:
                return False
            if _canonical(_context(context)) != _canonical(self._payload["context"]):
                return False
            if settings is not None:
                other = validate_settings(settings)
                if any(other[key] != self._settings[key] for key in _BUILD_KEYS):
                    return False
            return True
        except (ValueError, TypeError, OverflowError, cv2.error):
            return False

    def summary(self):
        """Independent JSON-safe metadata, including per-cell diagnostics.

        bgr/hsv are robust references or null; temporal_cv is relative RMS or
        null; white_pixels counts distinct source pixels, not pixel*frames.
        gains are hard-bounded base gains, before runtime strength/clamps.
        """
        out = copy.deepcopy(self._payload)
        out.update(rows=self._settings["rows"], cols=self._settings["cols"],
                   fallback_cells=self._payload["total_cells"] - self._payload["valid_cells"])
        return out

    def save(self, path):
        """Atomically replace path only after a complete validated/fsynced JSON.

        Integration owns and fixes this path; settings.path is inert metadata,
        never automatically opened. Failure before os.replace leaves the old
        file untouched. No pickle, executable objects, or external resources.
        """
        _validate_payload(self._payload)
        encoded = _canonical(self._payload).encode("utf-8")
        if len(encoded) > _MAX_FILE_BYTES:
            raise ValueError("calibration exceeds file size budget")
        path = os.path.abspath(os.fspath(path))
        temporary = None
        try:
            fd, temporary = tempfile.mkstemp(prefix=".white-reference-", suffix=".tmp", dir=os.path.dirname(path))
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    @classmethod
    def load(cls, path):
        """Read bounded UTF-8 JSON and reject corrupt/malicious calibration data."""
        with open(path, "rb") as stream:
            encoded = stream.read(_MAX_FILE_BYTES + 1)
        if len(encoded) > _MAX_FILE_BYTES:
            raise ValueError("calibration exceeds file size budget")
        def pairs(items):
            out = {}
            for key, value in items:
                if key in out:
                    raise ValueError("duplicate JSON key")
                out[key] = value
            return out
        def constant(value):
            raise ValueError(f"nonfinite JSON constant: {value}")
        try:
            payload = json.loads(encoded.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
            return cls(payload)
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError, cv2.error) as exc:
            raise ValueError(f"invalid white-reference file: {exc}") from exc
