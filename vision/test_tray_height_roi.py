"""高度补偿 ROI 回归：合成斜视相机高 132mm；不连接相机/机械臂、不改现场文件。

python -m unittest vision.test_tray_height_roi
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from MessegeCenter import MessageBus
from vision.calibration import CoordinateCalibrator
from vision.config import load_vision_config
from vision.interfaces import Detection
from vision.service import VisionService
from vision.yolo_detector import YoloWorkpieceDetector


class Engine:
    class_names = ["triangular_prism"]
    is_ready = True
    last_error = ""

    def __init__(self, boxes):
        self.boxes = boxes
        self.frames = []

    def describe(self):
        return "height-roi-stub"

    def infer(self, frame):
        self.frames.append(frame.copy())
        return [Detection(0, self.class_names[0], 0.9, *box) for box in self.boxes]


class TestHeightAwareROI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="height_roi_")
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.frame = np.full((480, 640, 3), (25, 65, 180), np.uint8)
        # 已知外参，光心在托盘前侧；直接注入真实投影，独立于位姿求解器。
        camera = np.array([80., -60., 132.])
        forward = np.array([80., 80., 0.]) - camera
        forward /= np.linalg.norm(forward)
        right = np.array([1., 0., 0.])
        rotation = np.stack([right, np.cross(forward, right), forward])
        intrinsic = np.array([[220., 0., 320.], [0., 220., 240.], [0., 0., 1.]])
        translation = -rotation @ camera
        self.projection = intrinsic @ np.column_stack([rotation, translation])
        self.cal = CoordinateCalibrator(self.write_json("cal.json", {
            "tray": {"enabled": True, "inner_w_mm": 160., "inner_h_mm": 160.,
                     "rim_mm": 0., "roi_margin_mm": 6.},
            "image_size": [640, 480], "cam_height_mm": 132.,
            "camera_matrix": intrinsic.tolist(), "dist_coeffs": [0., 0., 0., 0., 0.],
        }))
        ground = self.projection[:, [0, 1, 3]]
        self.cal.tray_H = np.linalg.inv(ground)
        self.cal.tray_rigid = {"R": np.eye(2), "t": np.zeros(2)}
        self.cal.tray_pose = {"G": ground, "col": self.projection[:, 2],
                              "z0": 0., "height_mm": 132.}

    def write_json(self, name, value):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as out:
            json.dump(value, out)
        return path

    def pixel(self, x, y, height=15.):
        p = self.projection @ [x, y, height, 1.]
        return p[:2] / p[2]

    def box(self, x, y, height=15.):
        u, v = self.pixel(x, y, height)
        return (u - 10, v - 10, u + 10, v + 10)

    def make(self, boxes=None, mode="tray_mm", height=30., **options):
        config = load_vision_config(self.write_json("vision.json", {
            "detect": {"roi_test": mode, "refine": False, "decode_qr": False,
                       "min_area_px": 0, "max_area_px": 0, "edge_margin_px": 0,
                       "hard_drop_roi_overlap": 0, "soft_roi_overlap": 0,
                       "qr_budget_ms": 0, **options},
            "color": {"tray_wb": {"enabled": False}},
            "record": {"enabled": False},
        }))
        meta = {"classes": [{"id": 0, "name": "triangular_prism",
                              "shape_cn": "triangular_prism"}]}
        if height is not None:
            meta["classes"][0]["height_mm"] = height
        engine = Engine(boxes if boxes is not None else [self.box(80, 158)])
        det = YoloWorkpieceDetector(
            self.cal, engine=engine, config=config,
            meta_path=self.write_json("classes.json", meta))
        svc = VisionService(bus=MessageBus(), config=config,
                            detector_factory=lambda _cal: det)
        svc.calibrator = self.cal
        det.set_roi(self.cal.tray_roi_px())
        det.set_infer_mask_poly(self.cal.infer_mask_poly_px(30.))
        return det, svc

    def test_far_wall_tall_piece_old_reject_new_keep(self):
        old, _ = self.make(mode="center_px")
        self.assertEqual(old.detect_fast(self.frame), [])
        self.assertEqual(old.det_rejects[0]["reason"], "outside_roi")
        det, _ = self.make()
        targets = det.detect_fast(self.frame)
        self.assertEqual(len(targets), 1)
        result = targets[0].diagnostics["roi_test"]
        self.assertEqual(result["mode"], "tray_mm")
        self.assertAlmostEqual(result["x_mm"], 80., places=3)
        self.assertAlmostEqual(result["y_mm"], 158., places=3)
        self.assertEqual(result["height_mm"], 15.)

    def test_outside_piece_projecting_inside_old_keep_new_reject(self):
        boxes = [self.box(80, -10)]
        old, _ = self.make(boxes, mode="center_px")
        self.assertEqual(len(old.detect_fast(self.frame)), 1)
        det, _ = self.make(boxes)
        self.assertEqual(det.detect_fast(self.frame), [])
        detail = det.det_rejects[0]
        self.assertEqual(detail["reason"], "outside_tray_mm")
        self.assertAlmostEqual(detail["roi_test"]["y_mm"], -10., places=3)

    def test_missing_pose_reverts_to_old_pixel_test_and_reports(self):
        det, svc = self.make()
        self.cal.tray_pose = None
        self.assertFalse(det.roi_test_status()["available"])
        self.assertIn("tray_pose_unavailable", det.roi_test_status()["fallback_reason"])
        self.assertEqual(det.detect_fast(self.frame), [])
        self.assertEqual(det.det_rejects[0]["reason"], "outside_roi")
        self.assertEqual(det.det_rejects[0]["roi_test"]["mode"], "center_px")
        self.assertIn("tray_pose_unavailable", svc.self_check(log=False)["roi_test"]["fallback_reason"])

    def test_pose_loss_and_restore_is_not_cached(self):
        det, _ = self.make()
        pose = self.cal.tray_pose
        self.assertEqual(len(det.detect_fast(self.frame)), 1)
        self.cal.tray_pose = None
        self.assertEqual(len(det.detect_fast(self.frame)), 0)
        self.cal.tray_pose = pose
        self.assertEqual(len(det.detect_fast(self.frame)), 1)

    def test_missing_height_reverts_and_warns(self):
        det, _ = self.make(height=None)
        self.assertIn("missing_height", det.roi_test_status()["fallback_reason"])
        self.assertEqual(det.detect_fast(self.frame), [])
        self.assertIn("missing_height", det.det_rejects[0]["roi_test"]["fallback_reason"])

    def test_unbound_callback_falls_back(self):
        det, _ = self.make()
        det.set_tray_test(None)
        self.assertEqual(det.roi_test_status()["fallback_reason"], "tray_test_not_bound")
        self.assertEqual(det.detect_fast(self.frame), [])

    def test_invalid_projection_falls_back_with_evidence(self):
        det, _ = self.make()
        def invalid(*args):
            return {"inside": True, "x_mm": float("nan"), "y_mm": 0.}
        det.set_tray_test(invalid)
        self.assertEqual(det.detect_fast(self.frame), [])
        self.assertIn("nonfinite_tray_point", det.det_rejects[0]["roi_test"]["fallback_reason"])

    def test_center_plane_above_camera_falls_back(self):
        det, _ = self.make(height=300.)
        self.assertEqual(det.detect_fast(self.frame), [])
        self.assertIn("height_not_below_camera", det.det_rejects[0]["roi_test"]["fallback_reason"])

    def test_center_ratio_zero_is_valid(self):
        det, _ = self.make(center_ratio=0.)
        self.assertEqual(det.detect_fast(self.frame), [])
        self.assertEqual(det.det_rejects[0]["reason"], "outside_tray_mm")
        self.assertEqual(det.det_rejects[0]["roi_test"]["height_mm"], 0.)

    def test_margin_boundary_and_outside(self):
        det, svc = self.make()
        for x, y in [(-4.999, 80), (164.999, 80), (80, -4.999), (80, 164.999)]:
            self.assertTrue(svc._test_tray_point(*self.pixel(x, y), 15.)["inside"])
        for x, y in [(-5.01, 80), (165.01, 80), (80, -5.01), (80, 165.01)]:
            self.assertFalse(svc._test_tray_point(*self.pixel(x, y), 15.)["inside"])

    def test_legacy_mode_ignores_callback_and_matches_default_fields(self):
        boxes = [self.box(80, 80)]
        det, _ = self.make(boxes, mode="center_px")
        with patch.object(det, "_tray_test", side_effect=AssertionError("must not call")):
            explicit = [asdict(t) for t in det.detect_fast(self.frame)]
        det2, _ = self.make(boxes, mode="center_px")
        comparison = [asdict(t) for t in det2.detect_fast(self.frame)]
        for target in explicit + comparison:
            target.pop("timestamp")  # 只排除两次独立采集的时间, 其他字段逐项一致
        self.assertEqual(explicit, comparison)
        self.assertNotIn("roi_test", explicit[0]["diagnostics"])
        defaults = load_vision_config(self.write_json("empty.json", {})).detect
        self.assertEqual(defaults["roi_test"], "conservative")
        self.assertFalse(defaults["mask_outside_roi"])

    def test_conservative_scan_keeps_candidates_but_only_publishes_interior(self):
        from MessegeCenter.topics import TOPIC_VISION_TARGET
        from UI.planner import SorterPlanner

        det, svc = self.make([self.box(80, 80), self.box(80, 158), self.box(80, -10)],
                             mode="conservative", height=None, hard_drop_roi_overlap=0.95)
        self.cal.tray_status.update(ok=True, live=True)
        svc.get_fresh_frames = lambda *args, **kwargs: [self.frame, self.frame]
        with patch.object(self.cal, "update_tray"), patch.object(svc.bus, "publish") as publish:
            targets, _ = svc.scan(n_frames=2)
        allowed = [t for t in targets if t.auto_pick_allowed]
        pending = [t for t in targets if not t.auto_pick_allowed]
        self.assertEqual(len(allowed), 1)
        self.assertEqual(len(pending), 2)
        publish.assert_called_once_with(TOPIC_VISION_TARGET, allowed, sender="vision")
        self.assertEqual(svc.last_scan["pending_targets"], 2)
        np.testing.assert_array_equal(det.engine.frames[-1], self.frame)
        planner = SorterPlanner()
        self.assertIsNone(planner.pick_next(pending))
        self.assertIs(planner.pick_next(pending + allowed), allowed[0])
        self.assertIsNone(planner.pick_next(pending + allowed,
                          blocked=[(allowed[0].u_pixel, allowed[0].v_pixel)]))

    def test_conservative_scan_clears_stale_roi(self):
        det, svc = self.make([self.box(80, 80)], mode="conservative")
        self.cal.tray_status.update(ok=True, live=True)
        with patch.object(self.cal, "update_tray"):
            self.assertTrue(svc.detect_now(self.frame)[0].auto_pick_allowed)
            self.cal.tray_status.update(ok=False)
            target = svc.detect_now(self.frame)[0]
        self.assertFalse(target.auto_pick_allowed)
        self.assertEqual(target.auto_pick_reason, "roi_unavailable")
        self.assertIsNotNone(det.roi)  # 旧框仍可用作参考，不能充当实时托盘内框

    def test_conservative_hsv_fallback_is_pending(self):
        from MessegeCenter.topics import VisionTarget
        from vision.detector import WorkpieceDetector

        det, svc = self.make(mode="conservative")
        det.engine.is_ready = False
        target = VisionTarget(color="red", confidence=0.95, u_pixel=320, v_pixel=240)
        with patch.object(self.cal, "update_tray"), patch.object(WorkpieceDetector, "detect", return_value=[target]):
            targets = svc.detect_now(self.frame)
        self.assertEqual(targets, [target])
        self.assertFalse(target.auto_pick_allowed)
        self.assertEqual(target.auto_pick_reason, "tray_membership_unverified_backend")

    def test_scan_multi_rechecks_fused_box(self):
        det, _ = self.make()
        calls = []
        def test(u, v, height):
            calls.append((u, v, height))
            return {"inside": len(calls) <= 2, "x_mm": 80., "y_mm": 180.}
        det.set_tray_test(test)
        targets, ref = det.detect_multi([self.frame, self.frame], min_hits=2)
        self.assertEqual(targets, [])
        self.assertIs(ref, self.frame)
        self.assertEqual(len(calls), 3)
        self.assertEqual(det.det_rejects[-1]["phase"], "fusion")
        self.assertEqual(det.det_rejects[-1]["reason"], "outside_tray_mm")

    def test_reject_overlay_uses_latest_frame_not_scan_accumulation(self):
        det, _ = self.make([self.box(80, -10)])
        det.detect_multi([self.frame] * 3, min_hits=2)
        self.assertEqual(len(det.det_rejects), 3)
        self.assertEqual(len(det.last_frame_rejects), 1)
        det.engine.boxes = []
        det.detect_fast(self.frame)
        self.assertEqual(det.last_frame_rejects, [])
        det.last_frame_rejects = [{"reason": "old"}]
        det.engine.is_ready = False
        det.detect_fast(self.frame)
        self.assertEqual(det.last_frame_rejects, [])

    def test_mask_debug_overlay_and_scan_do_not_modify_original(self):
        det, _ = self.make([self.box(80, -10), self.box(80, 158)], mask_outside_roi=True)
        original = hashlib.sha256(self.frame.tobytes()).hexdigest()
        det.show_rejected = True
        targets, ref = det.detect_multi([self.frame] * 2, min_hits=2)
        view = det.annotate(ref, targets)
        self.assertFalse(np.array_equal(view, self.frame))
        self.assertEqual(hashlib.sha256(self.frame.tobytes()).hexdigest(), original)
        self.assertFalse(np.array_equal(det.engine.frames[0], self.frame))
        det.mask_outside_roi = False
        det.detect_fast(self.frame)
        np.testing.assert_array_equal(det.engine.frames[-1], self.frame)
        self.assertEqual(hashlib.sha256(self.frame.tobytes()).hexdigest(), original)

    def test_no_frames_clear_debug_state(self):
        det, _ = self.make()
        for invoke in (lambda: det.detect(None), lambda: det.detect_multi([])):
            det.det_rejects = [{"reason": "old"}]
            det.last_frame_rejects = list(det.det_rejects)
            invoke()
            self.assertEqual(det.det_rejects, [])
            self.assertEqual(det.last_frame_rejects, [])

    def test_invalid_configuration_rejected(self):
        for options in ({"center_ratio": -0.1}, {"center_ratio": 1.1},
                        {"center_ratio": float("nan")}, {"keep_margin_mm": -1},
                        {"keep_margin_mm": float("inf")}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.make(**options)
        with self.assertRaises(ValueError):
            self.make(mode="other")

    def test_default_mask_includes_max_height_plus_five_and_ground_margin(self):
        det, _ = self.make()
        poly = np.float32(self.cal.infer_mask_poly_px(30.)).reshape(-1, 1, 2)
        for point in ((0, 0, 35), (160, 0, 35), (160, 160, 35), (0, 160, 35),
                      (-4, 0, 0), (164, 160, 0)):
            u, v = self.pixel(*point)
            self.assertGreaterEqual(cv2.pointPolygonTest(poly, (float(u), float(v)), False), -0.001)
        self.assertEqual(det.max_class_height_mm(), 30.)

    def test_invalid_mask_geometry_not_projected(self):
        for extra in ({"mask_height_mm": 132.}, {"mask_height_mm": float("nan")},
                      {"mask_margin_mm": -1}, {"mask_margin_mm": float("inf")}):
            with self.subTest(extra=extra):
                original = dict(self.cal.tray_cfg)
                self.cal.tray_cfg.update(extra)
                self.assertEqual(self.cal.infer_mask_poly_px(30.), [])
                self.cal.tray_cfg = original


if __name__ == "__main__":
    unittest.main()
