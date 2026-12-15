"""Regression-evaluation and promotion-gate checks."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from tools import model_candidates as store
from tools import model_dataset


class FixedEngine:
    def infer(self, frame):
        return [SimpleNamespace(name="cube", conf=0.99,
                                x1=30.0, y1=30.0, x2=70.0, y2=70.0)]


class RegressionEvaluationTest(unittest.TestCase):
    def test_box_metrics_include_precision_recall_and_localization(self):
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp) / "sample.jpg"
            self.assertTrue(cv2.imwrite(str(image), np.zeros((100, 100, 3), dtype=np.uint8)))
            image.with_suffix(".txt").write_text("0 0.5 0.5 0.4 0.4\n", encoding="utf-8")

            with patch.object(store, "require_write"):
                result = model_dataset.evaluate_regression(FixedEngine(), temp, ["cube"])

        self.assertEqual(result["status"], "evaluated")
        self.assertEqual(result["box_images"], 1)
        self.assertEqual(result["precision"], 1.0)
        self.assertEqual(result["recall"], 1.0)
        self.assertEqual(result["f1"], 1.0)
        self.assertEqual(result["mean_iou"], 1.0)
        gate = {"regression_min_images": 1,
                "regression_precision_min": 0.9,
                "regression_recall_min": 0.9,
                "regression_iou_min": 0.5}
        self.assertTrue(model_dataset.regression_passes(result, gate))

    def test_empty_dataset_cannot_pass(self):
        with tempfile.TemporaryDirectory() as temp:
            result = model_dataset.evaluate_regression(FixedEngine(), temp, ["cube"])
        gate = {"regression_min_images": 1,
                "regression_precision_min": 0.9,
                "regression_recall_min": 0.9,
                "regression_iou_min": 0.5}
        self.assertEqual(result["status"], "no_dataset")
        self.assertFalse(model_dataset.regression_passes(result, gate))

    def test_promotion_rejects_legacy_no_dataset_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            candidates = root / "candidates"
            candidate = candidates / "abcdef12"
            candidate.mkdir(parents=True)
            models = root / "models"
            models.mkdir()
            classes_path = root / "classes.json"
            proposed_path = candidate / "classes.proposed.json"
            meta_path = candidate / "meta.json"
            report_path = candidate / "report.json"
            state_path = candidate / "state.json"
            current_classes = {"classes": [{"id": 0, "name": "cube"}]}
            proposed_classes = {"classes": [{"id": 0, "name": "cube",
                                               "shape_cn": "cube", "height_mm": 30,
                                               "thin_wall": False}]}
            store.write(classes_path, current_classes)
            store.write(proposed_path, proposed_classes)
            store.write(meta_path, {"names": ["cube"]})
            store.write(report_path, {"board_validation": "passed", "regression": "no_dataset"})
            (candidate / "model.bin").write_bytes(b"candidate-bin")
            (candidate / "model.onnx").write_bytes(b"candidate-onnx")
            (models / "model.bin").write_bytes(b"active-bin")
            state = {
                "stage": "validated",
                "approved_at": "2026-01-01T00:00:00+08:00",
                "approved_by": "test",
                "approved_live_sha": store.digest(classes_path),
                "approved_sha": store.digest(proposed_path),
                "validated_files": store.fingerprint(candidate),
                "validated_report_sha": store.digest(report_path),
            }
            store.write(state_path, state)

            with patch.multiple(store, CANDIDATES=candidates, MODELS=models,
                                CLASSES_JSON=classes_path):
                with self.assertRaisesRegex(store.CandidateError, "缺少回归数据集"):
                    store.promote_candidate(candidate, models_dir=models,
                                            classes_json=classes_path)

            self.assertEqual((models / "model.bin").read_bytes(), b"active-bin")
            self.assertFalse((models / "old").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)