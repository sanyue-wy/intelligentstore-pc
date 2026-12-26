# -*- coding: utf-8 -*-
"""vision.service.VisionService.scan() 只读定格快照单元测试。"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from types import SimpleNamespace

import numpy as np

from vision.config import VisionConfig
from vision.interfaces import VisionTarget
from vision.service import VisionService


class _StubCalibrator:
    def __init__(self):
        self.tray_mode = False
        self.tray_authorization_lock = threading.RLock()
        self.tray_authorization_revision = 0
        self.tray_status = {}
        self.config_path = ""
        self.robot_limits_mm = None

    def invalidate_tray_authorization(self, _reason):
        pass

    def check_target(self, _target):
        return SimpleNamespace(ok=True, warnings=[], detail={"robot_limits_configured": False})


class _StubDetector:
    def __init__(self, ref_frame, infer_frame=None, fail=False):
        self.ref_frame = ref_frame
        self.infer_frame = infer_frame
        self.fail = fail
        self.last_infer_frame = None
        self.det_rejects = []
        self.rejected = {}
        self.roi_test = "conservative"
        self.roi = None
        self._live_tray_roi = None

    def detect_multi(self, frames, match_px=25, min_hit_ratio=0.5):
        if self.fail:
            raise RuntimeError("boom")
        self.last_infer_frame = self.infer_frame
        target = VisionTarget(
            target_id=0, color="red", shape="cube", confidence=0.9,
            u_pixel=10.0, v_pixel=20.0, x_mm=100.0, y_mm=50.0,
            class_name="red_cube", label="红色正方体", bbox=(5, 10, 25, 30),
        )
        return [target], self.ref_frame

    def annotate(self, bgr_frame, targets):
        out = bgr_frame.copy()
        out[0, 0] = (1, 2, 3)
        return out


class _StubGrabber:
    def __init__(self, frames):
        self._frames = frames
        self.last_error = "no_cam_frame"

    def fresh_observations(self, n, timeout_s=3.0, skip=1):
        return [(f, i + 1, 1.0, 0) for i, f in enumerate(self._frames)]


class ScanSnapshotTest(unittest.TestCase):
    def _make_service(self, det, frames):
        cfg = VisionConfig()
        cfg.record["enabled"] = False
        svc = VisionService(
            detector_factory=lambda _cal, config=None: det,
            continuous_detect=False,
            config=cfg,
        )
        svc.calibrator = _StubCalibrator()
        svc._grabber = _StubGrabber(frames)
        return svc

    def test_scan_snapshots_ref_ann_infer_isolated_from_preview_overwrite(self):
        ref = np.full((24, 32, 3), 10, dtype=np.uint8)
        infer = np.full((24, 32, 3), 77, dtype=np.uint8)
        det = _StubDetector(ref, infer_frame=infer)
        svc = self._make_service(det, [ref])

        with tempfile.TemporaryDirectory() as tmp:
            old_lock = os.environ.get("IS_COMPETITION_LOCK")
            os.environ["IS_COMPETITION_LOCK"] = os.path.join(tmp, "no_lock")
            try:
                svc._infer_preview_enabled = True
                ts, got_ref = svc.scan(n_frames=1, skip_frames=0)
                self.assertEqual(len(ts), 1)
                self.assertIs(got_ref, ref)

                snap = svc.get_last_scan_frames()
                self.assertIsNotNone(snap)
                self.assertIs(snap["ref"], ref)
                self.assertIsInstance(snap["time"], float)
                self.assertIsNotNone(snap["ann"])
                self.assertIsNotNone(snap["infer"])
                self.assertIsNot(snap["infer"], infer)
                ann_before = snap["ann"].copy()
                infer_before = snap["infer"].copy()

                # 模拟预览线程覆写 _latest_annotated 与 detector.last_infer_frame
                with svc._lock:
                    svc._latest_annotated = np.full((24, 32, 3), 255, dtype=np.uint8)
                det.last_infer_frame = np.full((24, 32, 3), 200, dtype=np.uint8)
                infer[:] = 99

                snap2 = svc.get_last_scan_frames()
                self.assertTrue(np.array_equal(snap2["ann"], ann_before))
                self.assertTrue(np.array_equal(snap2["infer"], infer_before))

                # 浅拷贝 dict: 改动返回 dict 不影响内部缓存
                snap2["ref"] = None
                self.assertIs(svc.get_last_scan_frames()["ref"], ref)

                # 比赛模式下不留存 infer
                with open(os.environ["IS_COMPETITION_LOCK"], "w", encoding="utf-8") as fh:
                    fh.write("1")
                svc.scan(n_frames=1, skip_frames=0)
                self.assertIsNone(svc.get_last_scan_frames()["infer"])
            finally:
                if old_lock is None:
                    os.environ.pop("IS_COMPETITION_LOCK", None)
                else:
                    os.environ["IS_COMPETITION_LOCK"] = old_lock

    def test_no_frame_and_exception_clear_last_scan_frames(self):
        ref = np.zeros((16, 16, 3), dtype=np.uint8)
        det = _StubDetector(ref)
        svc = self._make_service(det, [ref])

        svc.scan(n_frames=1, skip_frames=0)
        self.assertIsNotNone(svc.get_last_scan_frames())

        # 无图分支
        svc._grabber = _StubGrabber([])
        ts, got_ref = svc.scan(n_frames=1, skip_frames=0)
        self.assertEqual(ts, [])
        self.assertIsNone(got_ref)
        self.assertIsNone(svc.get_last_scan_frames())

        # 恢复后再触发异常分支
        det.fail = False
        svc._grabber = _StubGrabber([ref])
        svc.scan(n_frames=1, skip_frames=0)
        self.assertIsNotNone(svc.get_last_scan_frames())

        det.fail = True
        ts, _ = svc.scan(n_frames=1, skip_frames=0)
        self.assertEqual(ts, [])
        self.assertIsNone(svc.get_last_scan_frames())


if __name__ == "__main__":
    unittest.main(verbosity=2)
