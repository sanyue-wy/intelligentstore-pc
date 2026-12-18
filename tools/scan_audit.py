#!/usr/bin/env python3
"""Build a provenance-only inventory of scan images and model outputs.

This utility never infers ground truth or evaluation splits from predictions or
file names. Run it with an explicit output path; existing output is never
silently overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 3
UNKNOWN = "unknown"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _read_prediction(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot parse prediction output {path}: {exc}") from exc


def _prediction_output_status(path: Path | None, payload: Any) -> str:
    if path is None:
        return "missing_output"
    if isinstance(payload, list):
        return "empty_list" if not payload else "nonempty_list"
    return "nonempty_nonlist"


def audit_scans(scan_root: Path) -> dict[str, Any]:
    """Return an auditable inventory; all unprovided provenance/GT stays unknown."""
    scan_root = scan_root.resolve()
    project_root = scan_root.parent.parent
    raw_dir = scan_root / "raw"
    ann_dir = scan_root / "ann"
    if not raw_dir.is_dir() or not ann_dir.is_dir():
        raise FileNotFoundError(f"expected raw/ and ann/ directories under {scan_root}")

    raw_by_stem = {p.stem: p for p in raw_dir.glob("*.jpg") if p.is_file()}
    prediction_by_stem = {p.stem: p for p in ann_dir.glob("*.json") if p.is_file()}
    annotation_images = {p.stem: p for p in ann_dir.glob("*.jpg") if p.is_file()}
    current_configuration_identity = {
        "vision_config_sha256": sha256_file(project_root / "vision/vision_config.json") if (project_root / "vision/vision_config.json").is_file() else UNKNOWN,
        "calib_config_sha256": sha256_file(project_root / "vision/calib_config.json") if (project_root / "vision/calib_config.json").is_file() else UNKNOWN,
        "classes_sha256": sha256_file(project_root / "vision/classes.json") if (project_root / "vision/classes.json").is_file() else UNKNOWN,
    }

    samples: list[dict[str, Any]] = []
    for stem in sorted(raw_by_stem):
        raw_path = raw_by_stem[stem]
        prediction_path = prediction_by_stem.get(stem)
        model_predictions = _read_prediction(prediction_path) if prediction_path else None
        sample_locator = _relative(raw_path, scan_root)
        samples.append({
            "sample_id": hashlib.sha256(sample_locator.encode("utf-8")).hexdigest()[:20],
            "source_capture_token": stem,
            "timestamp_from_filename": stem,
            "raw_frame": _relative(raw_path, scan_root),
            "raw_sha256": sha256_file(raw_path),
            "annotation_frame": (
                _relative(annotation_images[stem], scan_root)
                if stem in annotation_images else None
            ),
            "model_output_file": (
                _relative(prediction_path, scan_root) if prediction_path else None
            ),
            "model_output_sha256": (
                sha256_file(prediction_path) if prediction_path else None
            ),
            "model_predictions": model_predictions,
            "prediction_output_status": _prediction_output_status(prediction_path, model_predictions),
            "provenance": {
                "session_id": UNKNOWN,
                "run_id": UNKNOWN,
                "source_video_or_capture_id": UNKNOWN,
                "placement_id": UNKNOWN,
                "robot_state": UNKNOWN,
                "robot_occluded_target": UNKNOWN,
                "tray_region": UNKNOWN,
            },
            "current_configuration_identity": current_configuration_identity,
            "capture_time_identity": {
                "model_sha256_at_capture": UNKNOWN,
                "backend_at_capture": UNKNOWN,
                "environment_overrides_at_capture": UNKNOWN,
                "competition_lock_and_gates_at_capture": UNKNOWN,
            },
            "manual_ground_truth": {
                "manual_shape": UNKNOWN,
                "manual_color": UNKNOWN,
                "occlusion_or_cutoff": UNKNOWN,
                "object_height_mm": UNKNOWN,
                "independent_xy_mm": UNKNOWN,
                "pick_result": UNKNOWN,
                "failure_type": UNKNOWN,
            },
            "review": {"reviewer": None, "review_status": "unreviewed"},
            "group_split": None,
            "warning": "Model output is not manual ground truth; split/provenance not inferred.",
            "evidence_status": {
                "raw_file_present_at_generation": True,
                "annotation_image_present_at_generation": stem in annotation_images,
                "model_output_present_at_generation": prediction_path is not None,
            },
        })

    orphan_prediction_files = [prediction_by_stem[s] for s in sorted(set(prediction_by_stem) - set(raw_by_stem))]
    # Preserve unmatched prediction outputs as explicit audit rows; they are not labels.
    for prediction_path in orphan_prediction_files:
        model_predictions = _read_prediction(prediction_path)
        sample_locator = _relative(prediction_path, scan_root)
        samples.append({
            "sample_id": hashlib.sha256(sample_locator.encode("utf-8")).hexdigest()[:20],
            "source_capture_token": prediction_path.stem,
            "timestamp_from_filename": prediction_path.stem,
            "raw_frame": None,
            "raw_sha256": None,
            "annotation_frame": (
                _relative(annotation_images[prediction_path.stem], scan_root)
                if prediction_path.stem in annotation_images else None
            ),
            "model_output_file": _relative(prediction_path, scan_root),
            "model_output_sha256": sha256_file(prediction_path),
            "model_predictions": model_predictions,
            "prediction_output_status": _prediction_output_status(prediction_path, model_predictions),
            "provenance": {
                "session_id": UNKNOWN,
                "run_id": UNKNOWN,
                "source_video_or_capture_id": UNKNOWN,
                "placement_id": UNKNOWN,
                "robot_state": UNKNOWN,
                "robot_occluded_target": UNKNOWN,
                "tray_region": UNKNOWN,
            },
            "current_configuration_identity": current_configuration_identity,
            "capture_time_identity": {
                "model_sha256_at_capture": UNKNOWN,
                "backend_at_capture": UNKNOWN,
                "environment_overrides_at_capture": UNKNOWN,
                "competition_lock_and_gates_at_capture": UNKNOWN,
            },
            "manual_ground_truth": {
                "manual_shape": UNKNOWN,
                "manual_color": UNKNOWN,
                "occlusion_or_cutoff": UNKNOWN,
                "object_height_mm": UNKNOWN,
                "independent_xy_mm": UNKNOWN,
                "pick_result": UNKNOWN,
                "failure_type": UNKNOWN,
            },
            "review": {"reviewer": None, "review_status": "unreviewed"},
            "group_split": None,
            "warning": "Orphan model output; not manual ground truth.",
            "evidence_status": {
                "raw_file_present_at_generation": False,
                "annotation_image_present_at_generation": prediction_path.stem in annotation_images,
                "model_output_present_at_generation": True,
            },
        })

    samples.sort(key=lambda row: (row["source_capture_token"], row["raw_frame"] is None))
    raw_count = len(raw_by_stem)
    pred_count = len(prediction_by_stem)
    paired_count = len(set(raw_by_stem) & set(prediction_by_stem))
    return {
        "schema": "pc_test_stm.scan_audit_manifest",
        "schema_version": SCHEMA_VERSION,
        "source_root": ".",
        "configuration_at_manifest_generation": current_configuration_identity,
        "interpretation": "Inventory only. Model predictions are kept separate from manual ground truth.",
        "height_range_reported_by_operator_mm": [0, 40],
        "height_range_basis": "User-reported actual-object height range; individual sample heights, measurement method, and measurement uncertainty remain unknown.",
        "height_range_supporting_document": "User statement recorded 2026-12-15; no per-sample measurement records supplied.",
        "sample_field_coverage": {
            "raw_sha256": sum(row["raw_sha256"] is not None for row in samples),
            "annotation_frame": sum(row["annotation_frame"] is not None for row in samples),
            "model_output_file": sum(row["model_output_file"] is not None for row in samples),
            "model_output_sha256": sum(row["model_output_sha256"] is not None for row in samples),
        },
        "evidence_file_counts": {
            "raw_jpg": len(raw_by_stem),
            "annotation_jpg": len(annotation_images),
            "prediction_json": len(prediction_by_stem),
            "raw_with_annotation_jpg": len(set(raw_by_stem) & set(annotation_images)),
            "raw_without_annotation_jpg": len(set(raw_by_stem) - set(annotation_images)),
            "raw_with_prediction_json": len(set(raw_by_stem) & set(prediction_by_stem)),
            "raw_without_prediction_json": len(set(raw_by_stem) - set(prediction_by_stem)),
            "annotation_jpg_without_raw": len(set(annotation_images) - set(raw_by_stem)),
            "prediction_json_without_raw": len(set(prediction_by_stem) - set(raw_by_stem)),
            "prediction_json_empty_list": sum(row["prediction_output_status"] == "empty_list" for row in samples),
            "prediction_json_nonempty_list": sum(row["prediction_output_status"] == "nonempty_list" for row in samples),
            "prediction_target_records": sum(
                len(row["model_predictions"])
                for row in samples
                if isinstance(row["model_predictions"], list)
            ),
        },
        "counts": {
            "raw_jpg": raw_count,
            "prediction_json": pred_count,
            "paired_raw_prediction": paired_count,
            "raw_without_prediction": raw_count - paired_count,
            "prediction_without_raw": pred_count - paired_count,
            "samples": len(samples),
            "manual_ground_truth_rows": 0,
            "group_assignments": 0,
        },
        "samples": samples,
    }


def write_manifest(result: dict[str, Any], output: Path, *, overwrite: bool = False) -> None:
    """Write a manifest; replacement requires an explicit overwrite flag."""
    output.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    mode = "w" if overwrite else "x"
    with output.open(mode, encoding="utf-8", newline="\n") as stream:
        stream.write(data)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-root", type=Path, required=True, help="records/scans directory containing raw/ and ann/")
    parser.add_argument("--output", type=Path, required=True, help="JSON manifest destination")
    parser.add_argument("--overwrite", action="store_true", help="explicitly replace an existing manifest")
    args = parser.parse_args()
    result = audit_scans(args.scan_root)
    write_manifest(result, args.output, overwrite=args.overwrite)
    print(json.dumps({"output": str(args.output), **result["counts"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
