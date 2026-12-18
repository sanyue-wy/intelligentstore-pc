from __future__ import annotations
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("scan_audit.py")
SPEC = importlib.util.spec_from_file_location("scan_audit", SCRIPT)
scan_audit = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(scan_audit)


class ScanAuditTests(unittest.TestCase):
    def _fixture(self, root: Path):
        (root / "raw").mkdir()
        (root / "ann").mkdir()
        (root / "raw" / "capture_001.jpg").write_bytes(b"raw1")
        (root / "raw" / "capture_002.jpg").write_bytes(b"raw2")
        (root / "ann" / "capture_001.json").write_text(
            json.dumps([{"label": "predicted-shape", "conf": 0.7, "x_mm": 2.0}], ensure_ascii=False),
            encoding="utf-8",
        )
        (root / "ann" / "orphan.json").write_text("[]", encoding="utf-8")
        (root / "ann" / "capture_001.jpg").write_bytes(b"overlay")

    def test_pairs_raw_and_model_output_without_promoting_gt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "scans"
            root.mkdir()
            self._fixture(root)
            result = scan_audit.audit_scans(root)
        self.assertEqual(result["schema_version"], 3)
        self.assertEqual(result["counts"]["raw_jpg"], 2)
        self.assertEqual(result["counts"]["prediction_json"], 2)
        self.assertEqual(result["counts"]["paired_raw_prediction"], 1)
        self.assertEqual(result["counts"]["raw_without_prediction"], 1)
        self.assertEqual(result["counts"]["prediction_without_raw"], 1)
        self.assertEqual(result["evidence_file_counts"]["annotation_jpg"], 1)
        self.assertEqual(result["evidence_file_counts"]["raw_with_annotation_jpg"], 1)
        self.assertEqual(result["evidence_file_counts"]["raw_without_annotation_jpg"], 1)
        self.assertEqual(result["evidence_file_counts"]["annotation_jpg_without_raw"], 0)
        self.assertEqual(result["evidence_file_counts"]["prediction_json_without_raw"], 1)
        self.assertEqual(result["evidence_file_counts"]["prediction_json_empty_list"], 1)
        self.assertEqual(result["evidence_file_counts"]["prediction_json_nonempty_list"], 1)
        self.assertEqual(result["evidence_file_counts"]["prediction_target_records"], 1)
        self.assertEqual(result["sample_field_coverage"], {
            "raw_sha256": 2, "annotation_frame": 1,
            "model_output_file": 2, "model_output_sha256": 2,
        })
        paired = next(s for s in result["samples"] if s["raw_frame"] == "raw/capture_001.jpg")
        missing_overlay = next(s for s in result["samples"] if s["raw_frame"] == "raw/capture_002.jpg")
        self.assertIs(paired["evidence_status"]["annotation_image_present_at_generation"], True)
        self.assertIs(paired["evidence_status"]["model_output_present_at_generation"], True)
        self.assertEqual(paired["prediction_output_status"], "nonempty_list")
        self.assertEqual(missing_overlay["evidence_status"]["annotation_image_present_at_generation"], False)
        self.assertIs(missing_overlay["evidence_status"]["model_output_present_at_generation"], False)
        self.assertEqual(missing_overlay["prediction_output_status"], "missing_output")
        self.assertEqual(result["configuration_at_manifest_generation"]["vision_config_sha256"], "unknown")
        self.assertEqual(paired["provenance"]["session_id"], "unknown")
        self.assertEqual(paired["manual_ground_truth"]["manual_shape"], "unknown")
        self.assertEqual(paired["manual_ground_truth"]["object_height_mm"], "unknown")
        self.assertEqual(paired["manual_ground_truth"]["independent_xy_mm"], "unknown")
        self.assertEqual(result["height_range_reported_by_operator_mm"], [0, 40])
        self.assertIn("individual sample heights", result["height_range_basis"])
        self.assertIn("measurement method", result["height_range_basis"])
        self.assertIn("User statement", result["height_range_supporting_document"])
        self.assertEqual(paired["review"]["review_status"], "unreviewed")
        self.assertEqual(paired["timestamp_from_filename"], "capture_001")
        self.assertEqual(paired["current_configuration_identity"]["vision_config_sha256"], "unknown")
        self.assertEqual(paired["capture_time_identity"]["backend_at_capture"], "unknown")
        self.assertIn("predicted-shape", paired["model_predictions"][0]["label"])

    def test_deterministic_ids_and_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "scans"
            root.mkdir()
            self._fixture(root)
            first = scan_audit.audit_scans(root)
            second = scan_audit.audit_scans(root)
        self.assertEqual([s["sample_id"] for s in first["samples"]], [s["sample_id"] for s in second["samples"]])
        self.assertEqual([s["raw_frame"] for s in first["samples"]], [s["raw_frame"] for s in second["samples"]])

    def test_invalid_prediction_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "scans"
            root.mkdir()
            self._fixture(root)
            (root / "ann" / "capture_001.json").write_text("{bad", encoding="utf-8")
            with self.assertRaises(ValueError):
                scan_audit.audit_scans(root)

    def test_wrong_directory_shape_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(FileNotFoundError):
                scan_audit.audit_scans(Path(td))

    def test_manifest_write_refuses_implicit_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "manifest.json"
            path.write_text("existing", encoding="utf-8")
            with self.assertRaises(FileExistsError):
                scan_audit.write_manifest({"schema": "test"}, path)
            scan_audit.write_manifest({"schema": "updated"}, path, overwrite=True)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["schema"], "updated")


if __name__ == "__main__":
    unittest.main()
