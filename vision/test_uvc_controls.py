"""UVC V4L2 ioctl 控制层、apply_controls 与 VisionService 能力豁免单测（无需真硬件）。"""
from __future__ import annotations

import errno
import json
import os
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from vision.cameras import apply_controls
from vision.cameras import uvc
from vision.cameras.uvc import (
    PhysicalCamera,
    V4L2_CTRL_FLAG_DISABLED,
    V4L2_CTRL_IDS,
    VIDIOC_G_CTRL,
    VIDIOC_QUERYCTRL,
    VIDIOC_S_CTRL,
    _CTRL_FMT,
    _QUERYCTRL_FMT,
    _clamp_control_value,
)
from vision.config import load_vision_config
from vision.service import VisionService


class FakeV4L2Device:
    """模拟 V4L2 ioctl 后端: 记录每次写入并支持注入回读异常/拒绝行为。"""

    def __init__(self, ctrls: dict):
        self.ctrls = {name: (dict(spec) if spec is not None else None) for name, spec in ctrls.items()}
        self.cid_to_name = {cid: name for name, cid in V4L2_CTRL_IDS.items()}
        self.writes: list[tuple[str, int]] = []
        self.on_set = None  # optional callable(name, value, dev) -> None | bool (False skips store)

    def ioctl(self, fd, req, buf, mutate=True):
        if req == VIDIOC_QUERYCTRL:
            cid = struct.unpack_from("<I", buf, 0)[0]
            name = self.cid_to_name.get(cid)
            if name is None or name not in self.ctrls or self.ctrls[name] is None:
                raise OSError(errno.EINVAL, "Unsupported control")
            spec = self.ctrls[name]
            packed = struct.pack(
                _QUERYCTRL_FMT,
                cid,
                spec.get("type", 1),
                name.encode("ascii")[:31],
                int(spec["min"]),
                int(spec["max"]),
                int(spec["step"]),
                int(spec["default"]),
                int(spec.get("flags", 0)),
                0,
                0,
            )
            buf[:] = packed
            return 0
        if req == VIDIOC_G_CTRL:
            cid = struct.unpack_from("<I", buf, 0)[0]
            name = self.cid_to_name.get(cid)
            if name is None or name not in self.ctrls or self.ctrls[name] is None:
                raise OSError(errno.EINVAL, "Unsupported control")
            packed = struct.pack(_CTRL_FMT, cid, int(self.ctrls[name]["value"]))
            buf[:] = packed
            return 0
        if req == VIDIOC_S_CTRL:
            cid, val = struct.unpack(_CTRL_FMT, buf)
            name = self.cid_to_name.get(cid)
            if name is None or name not in self.ctrls or self.ctrls[name] is None:
                raise OSError(errno.EINVAL, "Unsupported control")
            self.writes.append((name, int(val)))
            if self.on_set is not None:
                keep = self.on_set(name, int(val), self)
                if keep is False:
                    return 0
            self.ctrls[name]["value"] = int(val)
            return 0
        raise OSError(errno.ENOTTY, "Unexpected ioctl")


def _base_ctrls():
    return {
        "brightness": {"min": 0, "max": 100, "step": 1, "default": 50, "value": 40},
        "contrast": {"min": 0, "max": 100, "step": 1, "default": 32, "value": 10},
        "saturation": {"min": 0, "max": 100, "step": 1, "default": 64, "value": 20},
        "hue": {"min": -40, "max": 40, "step": 1, "default": 0, "value": 5},
        "gamma": {"min": 100, "max": 500, "step": 1, "default": 300, "value": 200},
        "sharpness": {"min": 0, "max": 10, "step": 1, "default": 2, "value": 9},
        "backlight_compensation": {"min": 0, "max": 2, "step": 1, "default": 1, "value": 2},
        "power_line_frequency": {"min": 0, "max": 2, "step": 1, "default": 0, "value": 0},
        "auto_wb": {"min": 0, "max": 1, "step": 1, "default": 1, "value": 1},
        "wb_temperature": {"min": 2800, "max": 6500, "step": 10, "default": 4600, "value": 4600},
        "exposure_auto": {"min": 0, "max": 3, "step": 1, "default": 3, "value": 1},
        "exposure_absolute": {"min": 1, "max": 5000, "step": 1, "default": 156, "value": 78},
        "gain": None,
    }


def _make_cam(dev: FakeV4L2Device):
    cam = PhysicalCamera(device_id=0)
    cam._ctrl_fd = 99
    fake_fcntl = Mock(ioctl=dev.ioctl)
    return cam, fake_fcntl


class UvcIoctlControlsTest(unittest.TestCase):
    def test_clamp_and_step_alignment(self):
        meta = {"min": 2800, "max": 6500, "step": 10}
        self.assertEqual(_clamp_control_value(meta, 2000), 2800)
        self.assertEqual(_clamp_control_value(meta, 9000), 6500)
        self.assertEqual(_clamp_control_value(meta, 3804), 3800)
        self.assertEqual(_clamp_control_value(meta, 3807), 3810)
        self.assertEqual(_clamp_control_value({"min": 100, "max": 105, "step": 2}, 105), 104)

    def test_probe_disabled_and_gain_unsupported(self):
        ctrls = _base_ctrls()
        ctrls["hue"]["flags"] = V4L2_CTRL_FLAG_DISABLED
        dev = FakeV4L2Device(ctrls)
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl):
            caps = cam.probe_controls()
            self.assertIsNone(caps["gain"])
            self.assertIsNone(caps["hue"])
            self.assertEqual(caps["wb_temperature"]["min"], 2800)
            self.assertEqual(caps["wb_temperature"]["max"], 6500)
            self.assertEqual(caps["exposure_absolute"]["step"], 1)
            self.assertIsNone(cam.set_gain(12))
            res = apply_controls(cam, {"exposure_us": 7800, "gain_db": 12, "wb_kelvin": 3800})
        self.assertEqual(res["gain_db"], "unsupported")
        self.assertEqual(res["unsupported"], ["gain_db"])
        self.assertIsInstance(res["baseline"], dict)

    def test_set_wb_retry_succeeds_and_fails_twice(self):
        dev = FakeV4L2Device(_base_ctrls())
        attempts = {"wb": 0}

        def on_set(name, val, d):
            if name == "wb_temperature":
                attempts["wb"] += 1
                if attempts["wb"] == 1:
                    d.ctrls["wb_temperature"]["value"] = 4600
                    return False
            return True

        dev.on_set = on_set
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl), patch.object(uvc.time, "sleep"):
            cam.probe_controls()
            self.assertTrue(cam.set_white_balance(3800))
        self.assertEqual(attempts["wb"], 2)

        dev2 = FakeV4L2Device(_base_ctrls())
        dev2.on_set = lambda name, val, d: False if name == "wb_temperature" else True
        cam2, fake_fcntl2 = _make_cam(dev2)
        with patch.object(uvc, "fcntl", fake_fcntl2), patch.object(uvc.time, "sleep"):
            cam2.probe_controls()
            self.assertFalse(cam2.set_white_balance(3800))

    def test_set_wb_auto_disable_failure_never_writes_temperature(self):
        dev = FakeV4L2Device(_base_ctrls())
        dev.on_set = lambda name, val, d: False if name == "auto_wb" else True
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl), patch.object(uvc.time, "sleep"):
            cam.probe_controls()
            self.assertFalse(cam.set_white_balance(3800))
        self.assertFalse(any(name == "wb_temperature" for name, _ in dev.writes))

    def test_set_wb_same_target_nudges_by_step_first(self):
        ctrls = _base_ctrls()
        ctrls["wb_temperature"]["value"] = 3800
        dev = FakeV4L2Device(ctrls)
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl), patch.object(uvc.time, "sleep"):
            cam.probe_controls()
            self.assertTrue(cam.set_white_balance(3800))
        wb_writes = [val for name, val in dev.writes if name == "wb_temperature"]
        self.assertEqual(wb_writes, [3810, 3800])

        # At max boundary, nudge downward instead
        ctrls_hi = _base_ctrls()
        ctrls_hi["wb_temperature"]["value"] = 6500
        dev_hi = FakeV4L2Device(ctrls_hi)
        cam_hi, fake_fcntl_hi = _make_cam(dev_hi)
        with patch.object(uvc, "fcntl", fake_fcntl_hi), patch.object(uvc.time, "sleep"):
            cam_hi.probe_controls()
            self.assertTrue(cam_hi.set_white_balance(6500))
        wb_writes_hi = [val for name, val in dev_hi.writes if name == "wb_temperature"]
        self.assertEqual(wb_writes_hi, [6490, 6500])

    def test_set_wb_none_enables_auto_and_get_wb_returns_none(self):
        ctrls = _base_ctrls()
        ctrls["auto_wb"]["value"] = 0
        ctrls["wb_temperature"]["value"] = 3800
        dev = FakeV4L2Device(ctrls)
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl):
            cam.probe_controls()
            self.assertEqual(cam.get_white_balance_kelvin(), 3800)
            self.assertTrue(cam.set_white_balance(None))
            self.assertIsNone(cam.get_white_balance_kelvin())

    def test_apply_baseline_and_reset_defaults(self):
        dev = FakeV4L2Device(_base_ctrls())
        cam, fake_fcntl = _make_cam(dev)
        with patch.object(uvc, "fcntl", fake_fcntl):
            cam.probe_controls()
            res = cam.apply_baseline({"brightness": 55}, power_line_hz=50)
            self.assertEqual(res["brightness"], {"requested": 55, "readback": 55, "ok": True})
            self.assertEqual(res["contrast"], {"requested": 32, "readback": 32, "ok": True})
            self.assertEqual(res["backlight_compensation"], {"requested": 0, "readback": 0, "ok": True})
            self.assertEqual(res["power_line_frequency"], {"requested": 1, "readback": 1, "ok": True})

            with patch("builtins.open", side_effect=AssertionError("must not write files")):
                rst = cam.reset_to_driver_defaults()
            self.assertEqual(rst["backlight_compensation"]["readback"], 1)
            self.assertEqual(rst["power_line_frequency"]["readback"], 0)
            self.assertEqual(rst["auto_wb"]["readback"], 1)
            self.assertEqual(rst["wb_temperature"]["readback"], 4600)
            self.assertEqual(rst["exposure_auto"]["readback"], 3)
            self.assertEqual(rst["exposure_absolute"]["readback"], 156)
            self.assertNotIn("gain", rst)

    def test_opencv_wb_fallback_checks_auto_and_readback(self):
        import cv2

        cam = PhysicalCamera.__new__(PhysicalCamera)
        cap = Mock()
        cap.set.return_value = True
        cap.get.side_effect = lambda prop: 0 if prop == cv2.CAP_PROP_AUTO_WB else 3800
        cam._cap = cap
        self.assertTrue(cam.set_white_balance(3800))
        self.assertFalse(cam.set_white_balance(4600))
        cap.get.side_effect = lambda prop: 1 if prop == cv2.CAP_PROP_AUTO_WB else 3800
        self.assertFalse(cam.set_white_balance(3800))

    def test_freeze_white_balance_never_writes_temperature_and_updates_inactive(self):
        ctrls = _base_ctrls()
        ctrls["auto_wb"]["value"] = 0
        ctrls["wb_temperature"]["flags"] = 0
        dev = FakeV4L2Device(ctrls)
        cam, fake_fcntl = _make_cam(dev)
        cam._cap = Mock(read=Mock(return_value=(True, np.zeros((4, 4, 3), np.uint8))))
        with patch.object(uvc, "fcntl", fake_fcntl):
            cam.probe_controls()
            self.assertTrue(cam.freeze_white_balance(settle_s=0.0))
        self.assertEqual([w for w in dev.writes if w[0] == "auto_wb"], [("auto_wb", 1), ("auto_wb", 0)])
        self.assertFalse(any(name == "wb_temperature" for name, _ in dev.writes))
        self.assertFalse(cam.capabilities["wb_temperature"]["inactive"])

        with patch.object(uvc, "fcntl", fake_fcntl):
            res = apply_controls(cam, {"exposure_us": 7800, "gain_db": 12, "wb_kelvin": 3800, "wb_mode": "auto_freeze", "wb_freeze_s": 0.0})
        self.assertTrue(res["wb_kelvin"])
        self.assertFalse(any(name == "wb_temperature" for name, _ in dev.writes))


class ServiceCapabilityExemptionTest(unittest.TestCase):
    def _make_service(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg_path = os.path.join(tmp.name, "vision_config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "camera": {
                        "type": "uvc",
                        "exposure_us": 7800,
                        "gain_db": 12,
                        "wb_kelvin": 3800,
                        "power_line_hz": 50,
                        "baseline": {},
                    },
                    "color": {"wb_spatial": {"enabled": True, "path": "map.json"}},
                },
                fh,
            )
        cfg = load_vision_config(cfg_path)
        cal = Mock()
        cal._lock = threading.RLock()
        cal.tray_authorization_lock = threading.RLock()
        cal.is_calibrated = True
        cal.tray_mode = True
        cal.tray_H = np.eye(3)
        cal.tray_cfg = {"width_mm": 80.0, "height_mm": 80.0}
        cal.camera_matrix = None
        cal.dist_coeffs = None
        cal.image_size = (200, 200)
        cal.tray_pose = None
        cal.check_frame_size.return_value = None
        cal.tray_to_pixel.return_value = np.array([[0, 0], [100, 0], [100, 100], [0, 100]], dtype=np.float32)
        det = Mock()
        with patch("vision.service.CoordinateCalibrator", return_value=cal):
            svc = VisionService(detector_factory=lambda c: det, continuous_detect=False, config=cfg)
        return svc

    def test_white_camera_opened_keeps_only_three_core_applied_keys(self):
        svc = self._make_service()
        cam = Mock()
        cam.capabilities = {
            "gain": None,
            "wb_temperature": {"min": 2800, "max": 6500, "step": 10, "default": 4600},
            "exposure_absolute": {"min": 1, "max": 5000, "step": 1, "default": 156},
        }
        cam.apply_baseline.return_value = {"brightness": {"requested": 50, "readback": 50, "ok": True}}
        cam.set_exposure.return_value = True
        cam.set_gain.return_value = None
        cam.set_white_balance.return_value = True

        svc._white_camera_opened(cam, dict(svc._cam_cfg))
        self.assertEqual(set(svc._white_controls["applied"].keys()), {"exposure_us", "gain_db", "wb_kelvin"})
        self.assertEqual(svc._white_controls["applied"]["gain_db"], "unsupported")
        self.assertEqual(svc.camera_baseline, {"brightness": {"requested": 50, "readback": 50, "ok": True}})

        grabber = Mock(connected=True, camera=cam, observation_generation=1)
        svc._grabber = grabber
        corners, ctx = svc._white_snapshot((200, 200, 3))
        self.assertEqual(corners.shape, (4, 2))
        self.assertNotIn("baseline", ctx["controls"]["applied"])

        svc.white_map_camera_controls_applied({"gain_db": 0}, {"gain_db": False})
        self.assertEqual(svc._white_controls["applied"]["gain_db"], "unsupported")

    def test_white_snapshot_still_fails_when_capabilities_unknown(self):
        svc = self._make_service()
        cam = Mock(capabilities=None)
        svc._grabber = Mock(connected=True, camera=cam, observation_generation=1)
        svc.camera_capabilities = None
        svc._white_controls = {
            "requested": {"exposure_us": 7800, "gain_db": 12, "wb_kelvin": 3800},
            "applied": {"exposure_us": True, "gain_db": False, "wb_kelvin": True},
        }
        with self.assertRaisesRegex(RuntimeError, "camera_control_not_applied: gain_db"):
            svc._white_snapshot((200, 200, 3))


if __name__ == "__main__":
    unittest.main()
