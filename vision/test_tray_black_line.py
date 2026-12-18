# -*- coding: utf-8 -*-
import json
import os
import tempfile
import unittest

import cv2
import numpy as np

from vision import tray
from vision.calibration import CoordinateCalibrator


def black_line_frame(*, missing_side=False, partial_occlusion=False):
    frame = np.full((480, 640, 3), 225, np.uint8)
    corners = np.int32([[150, 90], [475, 105], [495, 385], [120, 370]])
    sides = [
        (corners[0], corners[1]),
        (corners[1], corners[2]),
        (corners[2], corners[3]),
        (corners[3], corners[0]),
    ]
    for index, (a, b) in enumerate(sides):
        if missing_side and index == 0:
            continue
        cv2.line(frame, tuple(a), tuple(b), (8, 8, 8), 5, cv2.LINE_AA)
    if partial_occlusion:
        a, b = sides[0][0].astype(float), sides[0][1].astype(float)
        first = tuple(np.int32(a + (b - a) * 0.42))
        second = tuple(np.int32(a + (b - a) * 0.56))
        cv2.line(frame, first, second, (225, 225, 225), 9, cv2.LINE_AA)
    return frame, tray._order(corners.astype(np.float32))


class TestHsvBlackLineTray(unittest.TestCase):
    def config(self):
        return tray.merge_cfg({
            "enabled": True,
            "locator": "hsv_black_line",
            "inner_w_mm": 160.0,
            "inner_h_mm": 160.0,
            "min_area_ratio": 0.10,
            "aspect_tol": 0.12,
        })

    def test_detects_four_black_lines_and_intersections(self):
        frame, expected = black_line_frame()
        result = tray.detect_tray(frame, self.config())

        self.assertTrue(result.ok, result.msg)
        self.assertEqual(result.method, "hsv_black_line")
        self.assertTrue(tray.observation_reliable(result))
        self.assertGreaterEqual(result.quality["contrast"], 20.0)
        self.assertGreaterEqual(result.quality["coverage"], 0.25)
        self.assertLess(float(np.linalg.norm(result.corners - expected, axis=1).max()), 5.0)

    def test_partial_line_occlusion_still_has_sufficient_coverage(self):
        frame, _ = black_line_frame(partial_occlusion=True)
        result = tray.detect_tray(frame, self.config())

        self.assertTrue(result.ok, result.msg)
        self.assertTrue(tray.observation_reliable(result))
        self.assertGreater(result.quality["mean_coverage"], 0.60)

    def test_adaptive_hsv_threshold_handles_darker_exposure(self):
        frame, _ = black_line_frame()
        darker = np.clip(frame.astype(np.float32) * 0.65, 0, 255).astype(np.uint8)

        result = tray.detect_tray(darker, self.config())

        self.assertTrue(result.ok, result.msg)
        self.assertTrue(tray.observation_reliable(result))
        self.assertLess(result.quality["v_max"], 100.0)

    def test_missing_black_line_does_not_fabricate_a_quad(self):
        frame, _ = black_line_frame(missing_side=True)
        result = tray.detect_tray(frame, self.config())

        self.assertFalse(result.ok)
        self.assertFalse(tray.observation_reliable(result))
        self.assertEqual(result.method, "hsv_black_line")

    def test_manual_corners_snap_to_black_lines(self):
        frame, expected = black_line_frame()
        coarse = expected + np.float32([[4.0, -3.0], [-3.0, 4.0],
                                        [3.0, 3.0], [-4.0, -2.0]])

        snapped = tray.snap_corners(
            frame, coarse, self.config(), max_move=0.08
        )

        self.assertTrue(snapped["ok"], snapped["msg"])
        self.assertIn("黑线", snapped["msg"])
        self.assertLess(
            float(np.linalg.norm(np.float32(snapped["corners"]) - expected,
                                 axis=1).max()),
            5.0,
        )

    def test_calibration_authorization_uses_black_line_observation(self):
        frame, expected = black_line_frame()
        tmp = tempfile.TemporaryDirectory(prefix="black_line_tray_")
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "calib.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({
                "tray": {
                    "enabled": True,
                    "locator": "hsv_black_line",
                    "inner_w_mm": 160.0,
                    "inner_h_mm": 160.0,
                    "fixed_px": {
                        "corners": expected.tolist(),
                        "image_size": [640, 480],
                    },
                    "origin_mm": [0.0, 0.0],
                },
                "image_size": [640, 480],
            }, handle)
        calibrator = CoordinateCalibrator(path)
        detected = tray.detect_tray(frame, calibrator.tray_cfg, check_aspect=False)
        self.assertTrue(detected.ok, detected.msg)

        status = calibrator.update_tray(frame)
        self.assertFalse(status["verified"])
        self.assertEqual(status["authorization_reason"],
                         "tray_observation_reference_missing")

        calibrator.configure_tray({"verify_px": detected.corners.tolist()})
        status = calibrator.update_tray(frame)
        self.assertTrue(status["verified"], status)
        self.assertTrue(status["detect_ok"])
        self.assertEqual(status["method"], "hsv_black_line")
        self.assertEqual(status["quality"]["reliable"], 1.0)

        moved = (detected.corners + np.float32([20.0, 0.0])).tolist()
        calibrator.configure_tray({"verify_px": moved})
        status = calibrator.update_tray(frame)
        self.assertFalse(status["verified"])
        self.assertEqual(status["authorization_reason"], "tray_position_mismatch")


if __name__ == "__main__":
    unittest.main(verbosity=2)
