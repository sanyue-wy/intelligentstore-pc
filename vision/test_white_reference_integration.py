"""白参考空间地图接入验收；全部为合成图/fake相机，绝不启动相机或服务。"""
import copy
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np

from vision.config import DEFAULTS, load_vision_config
from vision.service import VisionService, _yolo_detector
from vision.white_reference import WhiteReferenceMap
from vision.yolo_detector import YoloWorkpieceDetector


class FakeCalibrator:
    def __init__(self):
        self._lock = threading.RLock()
        self.tray_authorization_lock = threading.RLock()
        self.is_calibrated = True
        self.tray_mode = True
        self.tray_H = np.eye(3)
        self.tray_cfg = {"width_mm": 80.0, "height_mm": 80.0, "fixed_z_mm": 5.0}
        self.camera_matrix = None
        self.dist_coeffs = None
        self.image_size = (200, 200)
        self.tray_pose = None
        # 壁顶与底面故意不同，不能用tracker角建图。
        self.tray_tracker = Mock(stable=np.float32([[5, 5], [195, 5], [195, 195], [5, 195]]))
        self.projected = None

    def tray_to_pixel(self, points):
        self.projected = np.asarray(points)
        return np.asarray(points, dtype=np.float32) * 2 + 20

    def check_frame_size(self, w, h):
        return None if (w, h) == self.image_size else "size_changed"


class FakeCamera:
    serial = "fake-unit-a"

    def set_exposure(self, value):
        return True

    def set_gain(self, value):
        return True

    def set_white_balance(self, value):
        return True


class FakeGrabber:
    def __init__(self, frame, service):
        self.frame = frame
        self.service = service
        self.camera = FakeCamera()
        self.connected = True
        self.observation_generation = 7
        self.seq = 20
        self.mode = "normal"
        self.call = None

    def latest(self):
        return self.frame, self.seq, time.time()

    def fresh_observations(self, count, timeout, skip):
        assert self.service._detect_lock.locked(), "capture must exclude scan/preview inference"
        self.call = (count, timeout, skip)
        if self.mode == "short":
            count -= 1
        result = []
        for index in range(count):
            self.seq += 1
            stamp = time.monotonic() if self.mode != "stale" else 0.0
            seq = self.seq if self.mode != "duplicate" else 20
            generation = self.observation_generation + (self.mode == "generation")
            result.append((self.frame.copy(), seq, stamp, generation))
        if self.mode == "camera_changed":
            self.service._cam_cfg["gain_db"] += 1
        return result


class TestWhiteReferenceIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = os.path.join(self.tmp.name, "vision_config.json")
        self.document = {"other_module": {"keep": [1, 2, 3]}, "color": {"extra_color": "keep",
                         "wb_spatial": {"enabled": True, "path": "maps/white.json", "rows": 2,
                                        "cols": 2, "frames": 3, "strength": 1.0}},
                         "camera": {"type": "synthetic", "exposure_us": 5000,
                                    "gain_db": 0, "wb_kelvin": 5000, "fps": 30}}
        with open(self.source, "w", encoding="utf-8") as stream:
            json.dump(self.document, stream)
        self.cfg = load_vision_config(self.source)
        self.cal = FakeCalibrator()
        detector = YoloWorkpieceDetector.__new__(YoloWorkpieceDetector)
        detector.cfg = self.cfg
        detector._engine_ready = lambda: True
        detector.color_source = "hsv"
        detector.wb_enabled = True
        detector._wb_gain = np.float32([0.7, 1.3, 1.1])
        detector._wb_info = {"reason": "test", "pixels": 1000}
        self.detector = detector
        with patch("vision.service.CoordinateCalibrator", return_value=self.cal):
            self.service = VisionService(bus=Mock(), detector_factory=lambda cal: detector,
                                         continuous_detect=False, config=self.cfg)
        ramp = np.linspace(170, 225, 200).astype(np.uint8)
        self.frame = np.repeat(np.tile(ramp, (200, 1))[:, :, None], 3, axis=2)
        self.service._grabber = FakeGrabber(self.frame, self.service)
        self.service._white_camera_opened(self.service.camera, self.service._cam_cfg)
        self.service.scan = Mock(side_effect=AssertionError("building must not call scan"))
        self.service.bus.publish = Mock()

    def build(self):
        return self.service.white_map_build({"empty_confirmed": True})

    def test_defaults_keep_old_global_parameters(self):
        self.assertFalse(DEFAULTS["color"]["wb_spatial"]["enabled"])
        self.assertEqual(DEFAULTS["color"]["wb_gain_min"], 0.7)
        self.assertEqual(DEFAULTS["color"]["wb_gain_max"], 1.4)
        self.assertEqual(DEFAULTS["color"]["wb_min_pixels"], 200)
        self.assertEqual(self.detector.wb_info()["saturation_max"], 70)
        self.assertEqual(self.detector.wb_info()["brightness_min"], 150)

    def test_camera_control_success_invalidates_until_explicit_reload(self):
        self.build()
        self.service.white_map_camera_controls_applied({"exposure_us": 5000}, {"exposure_us": True})
        state = self.service.white_map_status()
        self.assertFalse(state["active"])
        self.assertIn("generation_changed", state["reason"])
        self.assertTrue(self.service.white_map_load()["active"])

    def test_camera_control_failure_is_not_a_lock_proof(self):
        self.build()
        self.service.white_map_camera_controls_applied({"gain_db": 2.0}, {"gain_db": False})
        state = self.service.white_map_status()
        self.assertFalse(state["active"])
        self.assertIn("not_applied", state["reason"])
        with self.assertRaises(RuntimeError):
            self.build()

    def test_unsupported_or_fallback_backend_is_inactive(self):
        self.build()
        self.detector._engine_ready = lambda: False
        self.assertFalse(self.service.white_map_status()["active"])
        self.assertIn("backend_unavailable", self.service.white_map_status()["reason"])
        with self.assertRaises(RuntimeError):
            self.build()
        self.detector._engine_ready = lambda: True
        self.detector.color_source = "model"
        self.assertIn("source_unsupported", self.service.white_map_status()["reason"])

    def test_selected_config_path_is_anchor(self):
        self.assertEqual(self.service._white_path(), os.path.join(self.tmp.name, "maps", "white.json"))
        self.assertEqual(self.cfg.source, self.source)

    def test_empty_tray_confirmation_and_busy_are_required(self):
        for payload in ({}, {"empty_confirmed": False}, {"empty_confirmed": 1}):
            with self.assertRaises(ValueError):
                self.service.white_map_build(payload)
        self.service._detect_lock.acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.build()
        finally:
            self.service._detect_lock.release()
        self.assertIsNone(self.service._grabber.call)

    def test_build_is_locked_fresh_floor_based_and_persisted(self):
        result = self.build()
        self.assertTrue(result["ok"] and result["built"] and result["saved"] and result["active"])
        self.assertEqual(result["map"]["frames"], 3)
        self.assertEqual(self.service._grabber.call[0], 3)
        self.assertGreaterEqual(self.service._grabber.call[1], 10)
        np.testing.assert_array_equal(self.cal.projected, [[0, 0], [80, 0], [80, 80], [0, 80]])
        self.assertTrue(os.path.isfile(self.service._white_path()))
        self.assertFalse(self.service._detect_lock.locked())
        self.service.scan.assert_not_called()
        self.service.bus.publish.assert_not_called()
        saved_id = self.service._white_map.summary()["id"]
        self.service._white_map = None
        loaded = self.service.white_map_load()
        self.assertTrue(loaded["loaded"] and loaded["active"])
        self.assertEqual(loaded["map"]["id"], saved_id)

    def test_short_stale_duplicate_and_generation_capture_fail_transactionally(self):
        self.build()
        old = self.service._white_map
        for mode in ("short", "stale", "duplicate", "generation"):
            with self.subTest(mode=mode):
                self.service._grabber.mode = mode
                with self.assertRaises(RuntimeError):
                    self.build()
                self.assertIs(self.service._white_map, old)
                self.assertFalse(self.service._detect_lock.locked())

    def test_camera_changes_during_capture_refuse_commit(self):
        self.build()
        old = self.service._white_map
        self.service._grabber.mode = "camera_changed"
        with self.assertRaises(RuntimeError):
            self.build()
        self.assertIs(self.service._white_map, old)
        self.assertFalse(self.service.white_map_status()["active"])

    def test_controls_must_be_finite_configured_and_actually_applied(self):
        for key in ("exposure_us", "gain_db", "wb_kelvin"):
            original = self.service._cam_cfg[key]
            for invalid in (None, float("nan"), True):
                self.service._cam_cfg[key] = invalid
                with self.assertRaises(RuntimeError):
                    self.build()
            self.service._cam_cfg[key] = original
            self.service._white_controls["applied"][key] = False
            with self.assertRaisesRegex(RuntimeError, "not_applied"):
                self.build()
            self.service._white_controls["applied"][key] = True

    def test_no_calibration_no_build(self):
        self.cal.is_calibrated = False
        with self.assertRaisesRegex(RuntimeError, "calibration_required"):
            self.build()

    def test_failed_save_and_load_preserve_old_map(self):
        self.build()
        old = self.service._white_map
        with patch.object(WhiteReferenceMap, "save", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "disk full"):
                self.build()
        self.assertIs(self.service._white_map, old)
        with patch.object(WhiteReferenceMap, "load", side_effect=ValueError("corrupt")):
            with self.assertRaisesRegex(RuntimeError, "corrupt"):
                self.service.white_map_load()
        self.assertIs(self.service._white_map, old)
        self.assertTrue(self.service.white_map_status()["active"])

    def test_missing_and_incompatible_maps_are_identity_not_global(self):
        raw = self.frame.copy()
        corrected, metadata = self.service.color_correct_frame(raw)
        np.testing.assert_array_equal(corrected, raw)
        self.assertEqual(metadata["mode"], "identity")
        np.testing.assert_array_equal(self.detector._apply_wb(raw), raw)
        self.build()
        for change in ("identity", "geometry", "generation"):
            with self.subTest(change=change):
                if change == "identity":
                    self.service._grabber.camera.serial = "changed"
                elif change == "geometry":
                    self.cal.dist_coeffs = np.ones(5)
                else:
                    self.service._grabber.observation_generation += 1
                corrected, metadata = self.service.color_correct_frame(raw)
                self.assertEqual(metadata["mode"], "identity")
                self.assertFalse(self.service.white_map_status()["active"])
                np.testing.assert_array_equal(corrected, raw)
                self.service._grabber.camera.serial = "fake-unit-a"
                self.cal.dist_coeffs = None
                self.service._grabber.observation_generation = 7

    def test_strength_zero_and_sampling_changes(self):
        self.build()
        map_id = self.service._white_map.summary()["id"]
        self.service.white_map_config({"strength": 0.0})
        corrected, metadata = self.service.color_correct_frame(self.frame)
        np.testing.assert_array_equal(corrected, self.frame)
        self.assertEqual(metadata["map_id"], map_id)
        self.assertTrue(self.service.white_map_status()["active"])
        self.service.white_map_config({"rows": 3})
        self.assertFalse(self.service.white_map_status()["active"])

    def test_color_crop_origin_shares_full_frame_sampling_domain(self):
        self.build()
        raw = self.frame.copy()
        corrected, metadata = self.service.color_correct_frame(raw)
        self.assertEqual(metadata["mode"], "spatial")
        self.assertFalse(np.array_equal(corrected, raw))
        np.testing.assert_array_equal(raw, self.frame)
        roi = raw[40:100, 100:160]
        actual = self.detector._apply_wb(roi, origin=(100, 40), image_shape=raw.shape)
        np.testing.assert_array_equal(actual, corrected[40:100, 100:160])
        # 空间模式不得再估计/使用旧全局增益。
        with patch.object(self.detector, "_tray_region", side_effect=AssertionError("global estimator used")):
            self.detector._update_tray_wb(raw, [])
        np.testing.assert_array_equal(self.detector._wb_gain, np.float32([0.7, 1.3, 1.1]))

    def test_vote_color_passes_origin_and_original_shape(self):
        detector = self.detector
        detector.hsv_cfg = {}
        detector._apply_wb = Mock(side_effect=lambda image, **kwargs: image)
        detector._vote_color(self.frame, 30, 40, 80, 100, None)
        self.assertEqual(detector._apply_wb.call_args.kwargs["origin"], (30, 40))
        self.assertEqual(detector._apply_wb.call_args.kwargs["image_shape"], self.frame.shape)

    def test_disabled_spatial_preserves_legacy_global_and_single_arg(self):
        self.service.white_map_config({"enabled": False})
        sample = np.full((4, 5, 3), 100, np.uint8)
        expected = np.clip(sample.astype(np.float32) * self.detector._wb_gain, 0, 255).astype(np.uint8)
        np.testing.assert_array_equal(self.detector._apply_wb(sample), expected)
        actual, metadata = self.service.color_correct_frame(sample)
        np.testing.assert_array_equal(actual, expected)
        self.assertEqual(metadata["mode"], "global")

    def test_config_validation_and_save_failure_are_transactional(self):
        before = copy.deepcopy(self.cfg.color)
        for payload in ({"path": "/tmp/anything"}, {"settings": {"path": "x"}}, {"rows": 0},
                        {"strength": float("nan")}, {"save": "false"}, {"gain_min": 2.0}):
            with self.assertRaises(ValueError):
                self.service.white_map_config(payload)
            self.assertEqual(self.cfg.color, before)
        with patch("vision.service.os.replace", side_effect=OSError("readonly")):
            with self.assertRaisesRegex(RuntimeError, "save_failed"):
                self.service.white_map_config({"strength": 0.25, "save": True})
        self.assertEqual(self.cfg.color, before)
        with open(self.source, encoding="utf-8") as stream:
            self.assertEqual(json.load(stream), self.document)

    def test_save_merges_disk_document_and_does_not_claim_saved_for_runtime_only(self):
        result = self.service.white_map_config({"strength": 0.25})
        self.assertFalse(result["saved"])
        with open(self.source, encoding="utf-8") as stream:
            self.assertEqual(json.load(stream), self.document)
        result = self.service.white_map_config({"settings": {"strength": 0.5}, "save": True})
        self.assertTrue(result["saved"])
        with open(self.source, encoding="utf-8") as stream:
            document = json.load(stream)
        self.assertEqual(document["other_module"], self.document["other_module"])
        self.assertEqual(document["color"]["extra_color"], "keep")
        self.assertEqual(document["color"]["wb_spatial"]["path"], "maps/white.json")
        self.assertEqual(document["color"]["wb_spatial"]["strength"], 0.5)

    def test_detect_lifecycles_keep_model_and_refinement_on_raw_input(self):
        detector = self.detector
        detector._engine_ready = Mock(return_value=True)
        detector._reset_qr_budget = Mock()
        detector._infer = Mock(return_value=[])
        detector._qr_plan = Mock(return_value=[])
        detector._build_target = Mock()
        detector._update_tray_wb = Mock()
        for name in ("detect", "detect_fast", "detect_multi"):
            with self.subTest(path=name):
                detector._infer.reset_mock()
                detector._update_tray_wb.reset_mock()
                source = self.frame.copy()
                getattr(detector, name)([source] if name == "detect_multi" else source)
                self.assertIs(detector._infer.call_args.args[0], source)
                np.testing.assert_array_equal(source, self.frame)
                self.assertEqual(detector._update_tray_wb.call_count, 0 if name == "detect_fast" else 1)
        self.assertEqual(detector.detect_fast(None), [])

    def test_explicit_reload_rebinds_generation_but_not_changed_camera_identity(self):
        self.build()
        map_id = self.service._white_map.summary()["id"]
        self.service._grabber.observation_generation += 10
        self.assertFalse(self.service.white_map_status()["active"])
        loaded = self.service.white_map_load()
        self.assertTrue(loaded["active"])
        self.assertEqual(loaded["map"]["id"], map_id)
        self.service._grabber.camera.serial = "different-camera"
        with self.assertRaisesRegex(RuntimeError, "incompatible"):
            self.service.white_map_load()
        self.assertFalse(self.service.white_map_status()["active"])

    def test_yolo_factory_receives_exact_selected_config(self):
        with patch("vision.yolo_detector.YoloWorkpieceDetector") as constructor:
            _yolo_detector(self.cal, config=self.cfg, meta_path="selected-classes.json")
        constructor.assert_called_once_with(self.cal, config=self.cfg, meta_path="selected-classes.json")
        def factory(cal, config=None):
            self.assertIs(config, self.cfg)
            return Mock()
        self.service._make_detector(factory)


if __name__ == "__main__":
    unittest.main()
