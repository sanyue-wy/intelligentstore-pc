"""White-reference UI/HTTP regressions, entirely fake service/camera (no --arm)."""
from __future__ import annotations

import json
import threading
import tempfile
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import numpy as np

from webui.white_map import WhiteMapHTTP, correction_frame, sample_color, validate_samples, validate_base_domain
from tools import vision_tool as tool


class FakeCamera:
    def __getattr__(self, name):
        raise AssertionError("HTTP map adapter must not touch the camera: " + name)


class FakeService:
    def __init__(self):
        self.settings = dict(enabled=True, rows=8, cols=8, frames=25, strength=0.5,
                             s_max=70, v_min=150, v_max=245, min_pixels=40,
                             min_fraction=0.2, min_valid_fraction=0.75,
                             gain_min=0.85, gain_max=1.15, min_frame_fraction=0.6, max_temporal_cv=0.1)
        self._cam_cfg = dict(exposure_us=5000, gain_db=1, wb_kelvin=5000,
                              preview_wb={"red_gain": 1.0, "green_gain": 1.0, "blue_gain": 1.0})
        self.calibrator = SimpleNamespace(config_path="/tmp/fake-calibration.json")
        self.detector = SimpleNamespace()
        self.camera = FakeCamera()
        self.active = True
        self.map_id = "map-1"
        self.calls = []
        self.control_results = []
        self._detect_lock = threading.RLock()
        self.frame = np.full((20, 20, 3), (30, 40, 80), dtype=np.uint8)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.block_build = False
        self.closed = False

    def white_map_status(self):
        return dict(ok=True, settings=dict(self.settings), active=self.active,
                    path="/trusted/white_reference_map.json",
                    reason="ok" if self.active else "camera_mismatch",
                    map=dict(id=self.map_id, version=1, algorithm="bgr-grid-v1", rows=8, cols=8, valid_cells=60,
                             total_cells=64, valid_fraction=60 / 64, image_shape=[20, 20, 3]))

    def white_map_config(self, payload):
        self.calls.append(("config", payload))
        if "rows" in payload and (isinstance(payload["rows"], bool) or payload["rows"] < 1):
            raise ValueError("rows 无效")
        self.settings.update({k: v for k, v in payload.items() if k != "save"})
        return self.white_map_status()

    def white_map_build(self, payload):
        self.calls.append(("build", payload))
        self.entered.set()
        if self.block_build:
            if not self.release.wait(5):
                raise RuntimeError("测试构建超时")
        self.map_id = "map-2"
        return self.white_map_status()

    def white_map_load(self):
        self.calls.append(("load", {}))
        return self.white_map_status()

    def white_map_camera_controls_applied(self, values, results):
        self.control_results.append((dict(values), dict(results)))

    def color_correct_frame(self, frame):
        if not self.active and self.settings["enabled"]:
            return frame.copy(), dict(mode="spatial_invalid", map_id=self.map_id, reason="camera_mismatch")
        out = frame.copy()
        out[:, :, 0] = 150
        return out, dict(mode="spatial" if self.settings["enabled"] else "raw", map_id=self.map_id)

    def get_latest_raw_frame(self):
        return self.frame.copy()

    def scan(self):
        raise AssertionError("Map build must never call scan or publish targets")

    def stop(self):
        self.closed = True


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.svc = FakeService()
        self.api = WhiteMapHTTP(self.svc)

    def test_status_and_delegated_config(self):
        result, code = self.api.status()
        self.assertEqual(code, 200)
        self.assertEqual(result["map"]["valid_cells"], 60)
        self.assertEqual(self.api.post("config", {"strength": 0.6, "save": True})[1], 200)
        self.assertEqual(self.svc.calls[-1], ("config", {"strength": 0.6, "save": True}))

    def test_paths_unknown_fields_and_save_type_rejected(self):
        for action, body in (("config", {"path": "/etc/passwd"}), ("load", {"path": "x"}),
                             ("build", {"empty_confirmed": True, "rows": 8}),
                             ("config", {"save": "false"}), ("config", {"unexpected": 1})):
            self.assertEqual(self.api.post(action, body)[1], 400)
        self.assertFalse(self.svc.calls)

    def test_empty_confirmation_is_exact_boolean(self):
        for value in (None, False, 1, "true", "false"):
            self.assertEqual(self.api.post("build", {"empty_confirmed": value})[1], 400)
        self.assertFalse(self.svc.calls)
        self.assertEqual(self.api.post("build", {"empty_confirmed": True})[1], 200)

    def test_validation_unavailable_and_io_errors(self):
        self.assertEqual(self.api.post("config", {"rows": 0})[1], 400)
        with patch.object(self.svc, "white_map_build", side_effect=RuntimeError("未锁定成像")):
            result, code = self.api.post("build", {"empty_confirmed": True})
            self.assertEqual(code, 409)
            self.assertIn("未锁定", result["reason"])
        with patch.object(self.svc, "white_map_load", side_effect=OSError("denied")):
            self.assertEqual(self.api.post("load", {})[1], 503)
        self.assertEqual(self.svc.map_id, "map-1")
        self.assertEqual(WhiteMapHTTP(object()).status()[1], 503)

    def test_concurrent_build_load_and_config_are_busy(self):
        self.svc.block_build = True
        worker = threading.Thread(target=lambda: self.api.post("build", {"empty_confirmed": True}))
        worker.start()
        self.assertTrue(self.svc.entered.wait(2))
        try:
            for action, body in (("build", {"empty_confirmed": True}), ("load", {}), ("config", {"strength": 0.3})):
                self.assertEqual(self.api.post(action, body)[1], 409)
            self.assertEqual(self.api.status()[0]["busy"], "build")
        finally:
            self.svc.release.set()
            worker.join(3)
        self.assertEqual([x[0] for x in self.svc.calls], ["build"])
        self.assertEqual(self.svc.map_id, "map-2")

    def test_domain_switch_requires_resampling_old_thresholds(self):
        base = {"hue_bins": [["red", 0, 15], ["blue", 90, 130]], "white_s_max": 60, "black_v_max": 50}
        domain = {"color_domain": {"mode": "spatial", "map_id": "new-map"}}
        with self.assertRaisesRegex(RuntimeError, "不能沿用旧颜色阈值"):
            validate_base_domain(base, [{"color": "blue"}], domain)
        validate_base_domain(base, [{"color": c} for c in ("red", "blue", "white", "black")], domain)
        validate_base_domain(base, [{"color": "blue"}], {"color_domain": None})
        base["color_domain"] = domain["color_domain"]
        validate_base_domain(base, [{"color": "blue"}], domain)

    def test_hsv_is_corrected_and_raw_is_visible(self):
        s = sample_color(self.svc, self.svc.frame, 10, 10)
        self.assertEqual(s["domain"], "spatial")
        self.assertEqual(s["map_id"], "map-1")
        self.assertNotEqual(s["raw_hsv"], s["corrected_hsv"])
        self.assertEqual(s["h"], s["corrected_hsv"]["h"])
        s["color"] = "blue"
        self.assertEqual(validate_samples(self.svc, [s])["map_id"], "map-1")
        self.svc.settings["strength"] = 0.9
        with self.assertRaisesRegex(RuntimeError, "清空旧采样"):
            validate_samples(self.svc, [s])

    def test_invalid_spatial_and_missing_correction_fail_closed(self):
        self.svc.active = False
        with self.assertRaisesRegex(RuntimeError, "camera_mismatch"):
            sample_color(self.svc, self.svc.frame, 10, 10)
        with self.assertRaises(RuntimeError):
            correction_frame(object(), self.svc.frame)
        with self.assertRaises(RuntimeError):
            correction_frame(self.svc, None)


class PreviewWhiteBalanceTests(unittest.TestCase):
    def test_channel_gains_use_bgr_order_and_clip_without_mutating_source(self):
        frame = np.array([[[20, 100, 200]]], dtype=np.uint8)
        corrected = tool.apply_preview_white_balance(
            frame, {"red_gain": 1.5, "green_gain": 1.0, "blue_gain": 0.5}
        )
        self.assertEqual(corrected[0, 0].tolist(), [10, 100, 255])
        self.assertEqual(frame[0, 0].tolist(), [20, 100, 200])


class HTTPTests(unittest.TestCase):
    """Run the actual inline-tool handler with injected service and loopback-only server."""
    def setUp(self):
        self.svc = FakeService()
        self.server = None
        self.started = threading.Event()
        self.errors = []
        def server_factory(address, handler):
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.started.set()
            return self.server
        self.patches = [patch.object(tool, "_competition_running", return_value=False),
                        patch.object(tool, "build_service", return_value=self.svc),
                        patch.object(tool, "ThreadingHTTPServer", side_effect=server_factory),
                        patch("communication.create_comm_client", return_value=SimpleNamespace())]
        for p in self.patches:
            p.start()
        args = SimpleNamespace(force=True, no_auth=False, host="127.0.0.1", port=0, arm=False)
        def start():
            try:
                tool.cmd_web(args)
            except Exception as e:
                self.errors.append(e)
                self.started.set()
        self.worker = threading.Thread(target=start, daemon=True)
        self.worker.start()
        self.assertTrue(self.started.wait(8))
        if self.errors:
            raise self.errors[0]
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.svc.release.set()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.worker.join(4)
        for p in reversed(self.patches):
            p.stop()
        self.assertFalse(self.errors)

    def req(self, path, body=None, headers=None, data=None):
        h = dict(headers or {})
        if data is None and body is not None:
            data = json.dumps(body).encode()
        req = Request(self.url + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def test_camera_controls_report_real_results_not_requested_success(self):
        with patch("vision.cameras.apply_controls", return_value={"gain_db": False}) as apply:
            code, result = self.req("/api/camera", {"gain_db": 2})
            self.assertEqual(code, 200)
            self.assertEqual(result["applied"], {"gain_db": False})
            self.assertEqual(self.svc.control_results, [({"gain_db": 2}, {"gain_db": False})])
            self.assertEqual(self.svc._cam_cfg["gain_db"], 2)
            self.req("/api/camera", {"gain_db": 2})
            self.assertEqual(apply.call_count, 1)
            self.assertEqual(len(self.svc.control_results), 1)

    def test_preview_white_balance_applies_validates_and_saves(self):
        with tempfile.TemporaryDirectory() as folder:
            config_path = os.path.join(folder, "vision_config.json")
            with open(config_path, "w", encoding="utf-8") as stream:
                json.dump({"camera": {"type": "uvc"}, "preserve_me": True}, stream)

            code, initial = self.req("/api/preview-wb")
            self.assertEqual(code, 200)
            self.assertEqual(initial["red_gain"], 1.0)

            gains = {"red_gain": 1.2, "green_gain": 0.95, "blue_gain": 1.1, "save": True}
            with patch.dict(os.environ, {"IS_VISION_CONFIG": config_path}):
                code, result = self.req("/api/preview-wb", gains)
            self.assertEqual(code, 200)
            self.assertEqual(result["red_gain"], 1.2)
            self.assertTrue(result["saved"])
            expected = {k: gains[k] for k in ("red_gain", "green_gain", "blue_gain")}
            self.assertEqual(self.svc._cam_cfg["preview_wb"], expected)
            with open(config_path, encoding="utf-8") as stream:
                saved = json.load(stream)
            self.assertEqual(saved["camera"]["preview_wb"], expected)
            self.assertTrue(saved["preserve_me"])

            code, _ = self.req("/api/preview-wb", {"red_gain": 2.1, "green_gain": 1.0, "blue_gain": 1.0})
            self.assertEqual(code, 400)

    def test_cross_site_guard(self):
        self.assertEqual(self.req("/api/wb/map/config", {}, headers={"Origin": "https://evil.invalid"})[0], 403)
        self.assertEqual(self.req("/api/wb/map/config", {}, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertFalse(self.svc.calls)

    def test_status_config_build_load_and_path_rejection(self):
        code, out = self.req("/api/wb/map")
        self.assertEqual(code, 200)
        self.assertEqual(out["map"]["valid_cells"], 60)
        for path, body, code in (("config", {"rows": 0}, 400), ("config", {"path": "/etc/passwd"}, 400),
                                 ("build", {}, 400), ("config", {"strength": 0.7, "save": True}, 200),
                                 ("build", {"empty_confirmed": True}, 200), ("load", {}, 200)):
            self.assertEqual(self.req("/api/wb/map/" + path, body)[0], code)

    def test_body_limits_and_shape(self):
        self.assertEqual(self.req("/api/wb/map/config", data=b"[]")[0], 400)
        self.assertEqual(self.req("/api/wb/map/config", data=b"{broken")[0], 400)
        self.assertEqual(self.req("/api/wb/map/config", data=b" " * (tool.MAX_JSON_BODY + 1))[0], 413)
        self.assertFalse(self.svc.calls)

    def test_actual_handler_build_is_serialized(self):
        self.svc.block_build = True
        results = []
        worker = threading.Thread(target=lambda: results.append(self.req("/api/wb/map/build", {"empty_confirmed": True})))
        worker.start()
        self.assertTrue(self.svc.entered.wait(2))
        try:
            self.assertEqual(self.req("/api/wb/map/build", {"empty_confirmed": True})[0], 409)
            self.assertEqual(self.req("/api/wb/map/load", {})[0], 409)
            self.assertEqual(self.req("/api/wb/map")[1]["busy"], "build")
        finally:
            self.svc.release.set()
            worker.join(4)
        self.assertEqual(results[0][0], 200)

    def test_saved_thresholds_include_canonical_spatial_fingerprint(self):
        from vision.gates import imaging_fp, color_domain_from_white_map_status
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "classes.json")
            self.svc.detector.meta_path = path
            with open(path, "w", encoding="utf-8") as stream:
                json.dump({"hsv": {}, "classes": [], "preserve_me": {"x": 1}}, stream)
            self.req("/api/color/add", {"u": 10, "v": 10, "color": "blue"})
            code, result = self.req("/api/color/solve", {})
            self.assertEqual(code, 200)
            self.assertTrue(result["ok"])
            with open(path, encoding="utf-8") as stream:
                saved = json.load(stream)
            domain = color_domain_from_white_map_status(self.svc.white_map_status())
            self.assertEqual(saved["hsv"]["color_domain"], domain)
            self.assertEqual(saved["hsv"]["imaging_fp"], imaging_fp(self.svc._cam_cfg, color_domain=domain))
            self.assertEqual(saved["preserve_me"], {"x": 1})
            self.assertEqual(self.req("/api/color/list")[1]["samples"], [])

    def test_hsv_add_preview_use_same_domain_and_stale_is_rejected(self):
        self.svc.detector.meta_path = "/tmp/white-map-http-classes.json"
        with open(self.svc.detector.meta_path, "w", encoding="utf-8") as stream:
            json.dump({"hsv": {}, "classes": []}, stream)
        code, pixel = self.req("/api/hsv?u=10&v=10")
        self.assertEqual(code, 200)
        code, sample = self.req("/api/color/add", {"u": 10, "v": 10, "color": "blue"})
        self.assertEqual(code, 200)
        self.assertEqual(pixel["domain_key"], sample["domain_key"])
        self.assertNotEqual(sample["raw_hsv"], sample["corrected_hsv"])
        code, preview = self.req("/api/color/preview", {})
        self.assertEqual(code, 200)
        self.assertTrue(preview["ok"])
        self.assertEqual(preview["hsv"]["correction_domain"]["domain"], "spatial")
        self.svc.map_id = "map-new"
        self.assertFalse(self.req("/api/color/preview", {})[1]["ok"])
        self.assertFalse(self.req("/api/color/solve", {})[1]["ok"])
        self.svc.active = False
        self.assertEqual(self.req("/api/hsv?u=10&v=10")[0], 409)
        self.assertEqual(self.req("/api/color/add", {"u": 10, "v": 10, "color": "red"})[0], 409)


class InlineJSContractTests(unittest.TestCase):
    def test_controls_confirmation_and_no_path_input_or_delete(self):
        html = tool.HTML
        for key in ("enabled", "rows", "cols", "frames", "strength", "s_max", "v_min", "v_max",
                    "min_pixels", "min_fraction", "min_valid_fraction", "min_frame_fraction", "max_temporal_cv", "gain_min", "gain_max"):
            self.assertIn('id="wm_' + key + '"', html)
        self.assertIn("empty_confirmed:true", html)
        self.assertIn("if(WM_BUSY)return", html)
        self.assertIn("finally{wbmapbusy(false)}", html)
        self.assertIn("el.disabled=on", html)
        self.assertIn("/api/wb/map/", html)
        self.assertNotIn('id="wm_path"', html)
        self.assertNotIn("/api/wb/map/delete", html)
        self.assertIn("空间地图关闭时生效", html)
        self.assertIn("保存参数不采集地图", html)
        self.assertIn("domain", html)


class CameraControlHTTPTests(unittest.TestCase):
    """新增 /api/camera、reset_defaults、power_line 回归测试（只增不改既有测试）。"""

    def setUp(self):
        self.svc = FakeService()
        self.svc._cam_cfg.update(exposure_us=7800, gain_db=12, wb_kelvin=3800, power_line_hz=50)
        self.svc.camera_capabilities = None
        self.svc.camera_baseline = None
        self.server = None
        self.started = threading.Event()
        self.errors = []

        def server_factory(address, handler):
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            self.started.set()
            return self.server

        self.patches = [
            patch.object(tool, "_competition_running", return_value=False),
            patch.object(tool, "build_service", return_value=self.svc),
            patch.object(tool, "ThreadingHTTPServer", side_effect=server_factory),
            patch("communication.create_comm_client", return_value=SimpleNamespace()),
        ]
        for p in self.patches:
            p.start()
        args = SimpleNamespace(force=True, no_auth=False, host="127.0.0.1", port=0, arm=False)

        def start():
            try:
                tool.cmd_web(args)
            except Exception as e:
                self.errors.append(e)
                self.started.set()

        self.worker = threading.Thread(target=start, daemon=True)
        self.worker.start()
        self.assertTrue(self.started.wait(8))
        if self.errors:
            raise self.errors[0]
        self.url = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.worker.join(4)
        for p in reversed(self.patches):
            p.stop()
        self.assertFalse(self.errors)

    def req(self, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.url + path, data=data, method="POST" if data is not None else "GET")
        try:
            with urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except HTTPError as e:
            return e.code, json.loads(e.read())

    def test_camera_set_resends_when_readback_differs_from_cached_cfg(self):
        cam = SimpleNamespace(
            get_white_balance_kelvin=lambda: 3700,
            get_exposure_us=lambda: 7800,
            get_control=lambda name: None,
            describe=lambda: "mock-uvc",
        )
        self.svc.camera = cam
        with patch("vision.cameras.apply_controls", return_value={"wb_kelvin": True}) as apply:
            code, out = self.req("/api/camera", {"wb_kelvin": 3800})
        self.assertEqual(code, 200)
        self.assertEqual(apply.call_count, 1)
        self.assertEqual(apply.call_args[0][1], {"wb_kelvin": 3800})
        self.assertEqual(out["applied"]["wb_kelvin"], True)

    def test_camera_get_scales_exposure_range_by_100(self):
        self.svc.camera_capabilities = {
            "exposure_absolute": {"min": 1, "max": 5000, "step": 1, "default": 78},
            "wb_temperature": {"min": 2800, "max": 6500, "step": 10, "default": 4600},
            "gain": None,
            "power_line_frequency": {"min": 0, "max": 2, "step": 1, "default": 0},
        }
        self.svc.camera = SimpleNamespace(
            get_exposure_us=lambda: 7800,
            get_white_balance_kelvin=lambda: 3800,
            get_control=lambda name: 1 if name == "power_line_frequency" else None,
            describe=lambda: "mock-uvc",
        )
        code, out = self.req("/api/camera")
        self.assertEqual(code, 200)
        self.assertEqual(out["exposure_range"], {"min": 100, "max": 500000, "step": 100, "default": 7800})
        self.assertEqual(out["wb_range"], {"min": 2800, "max": 6500, "step": 10, "default": 4600})
        self.assertIs(out["gain_supported"], False)
        self.assertIs(out["wb_supported"], True)
        self.assertEqual(out["power_line"], {"supported": True, "value": 50})

    def test_unsupported_gain_not_sent_or_persisted(self):
        called = []
        self.svc.camera_capabilities = {"gain": None}
        self.svc._control_unsupported = lambda key: key == "gain_db"
        self.svc.camera = SimpleNamespace(
            set_gain=lambda v: called.append(v),
            describe=lambda: "mock-uvc",
        )
        with tempfile.TemporaryDirectory() as folder:
            cfg_path = os.path.join(folder, "vision_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"camera": {"exposure_us": 7800, "gain_db": 12, "wb_kelvin": 3800}}, fh)
            with patch.dict(os.environ, {"IS_VISION_CONFIG": cfg_path}):
                code, out = self.req("/api/camera", {"gain_db": 0, "save": True})
            with open(cfg_path, encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertEqual(code, 200)
        self.assertEqual(called, [])
        self.assertEqual(self.svc._cam_cfg["gain_db"], 12)
        self.assertEqual(saved["camera"]["gain_db"], 12)
        self.assertEqual(out["applied"]["gain_db"], "unsupported")

    def test_reset_defaults_respects_competition_lock_and_does_not_write_file(self):
        reset_calls = []
        self.svc.camera = SimpleNamespace(
            reset_to_driver_defaults=lambda: (reset_calls.append(1) or {"auto_wb": {"requested": 1, "readback": 1, "ok": True}}),
            describe=lambda: "mock-uvc",
        )
        with tempfile.TemporaryDirectory() as folder:
            lock = os.path.join(folder, "race.lock")
            with open(lock, "w", encoding="utf-8") as fh:
                fh.write("1")
            with patch.dict(os.environ, {"IS_COMPETITION_LOCK": lock}):
                code, out = self.req("/api/camera/reset_defaults", {})
            self.assertEqual(code, 409)
            self.assertFalse(out["ok"])
            self.assertEqual(reset_calls, [])

            os.remove(lock)
            with patch.dict(os.environ, {"IS_COMPETITION_LOCK": lock}):
                with patch("builtins.open", side_effect=AssertionError("reset must not open files")):
                    code, out = self.req("/api/camera/reset_defaults", {})
            self.assertEqual(code, 200)
            self.assertTrue(out["ok"])
            self.assertEqual(reset_calls, [1])

    def test_power_line_endpoint_validates_and_saves(self):
        writes = []
        self.svc.camera_capabilities = {"power_line_frequency": {"min": 0, "max": 2, "step": 1, "default": 0}}
        self.svc.camera = SimpleNamespace(
            set_control=lambda name, val: (writes.append((name, val)) or (True, val)),
            describe=lambda: "mock-uvc",
        )
        code, _ = self.req("/api/camera/power_line", {"hz": 55})
        self.assertEqual(code, 400)
        with tempfile.TemporaryDirectory() as folder:
            cfg_path = os.path.join(folder, "vision_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"camera": {"power_line_hz": 50}}, fh)
            with patch.dict(os.environ, {"IS_VISION_CONFIG": cfg_path}):
                code, out = self.req("/api/camera/power_line", {"hz": 60, "save": True})
            with open(cfg_path, encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(writes, [("power_line_frequency", 2)])
        self.assertEqual(saved["camera"]["power_line_hz"], 60)

    def test_wb_freeze_endpoint_and_auto_freeze_guards_wb_kelvin(self):
        freeze_calls = []
        self.svc._cam_cfg["wb_mode"] = "auto_freeze"
        self.svc.camera = SimpleNamespace(
            freeze_white_balance=lambda settle_s=1.5: (freeze_calls.append(settle_s) or True),
            get_control=lambda name: 0 if name == "auto_wb" else None,
            get_white_balance_kelvin=lambda: 4600,
            get_exposure_us=lambda: 7800,
            describe=lambda: "mock-uvc",
        )
        # Changing exposure or sending wb_kelvin in auto_freeze must not invoke apply_controls on wb_kelvin
        with patch("vision.cameras.apply_controls", return_value={}) as apply:
            code, out = self.req("/api/camera", {"wb_kelvin": 3800})
        self.assertEqual(code, 200)
        self.assertEqual(apply.call_count, 0)
        self.assertEqual(out["wb_mode"], "auto_freeze")

        with tempfile.TemporaryDirectory() as folder:
            cfg_path = os.path.join(folder, "vision_config.json")
            with open(cfg_path, "w", encoding="utf-8") as fh:
                json.dump({"camera": {"wb_kelvin": 3800}}, fh)
            with patch.dict(os.environ, {"IS_VISION_CONFIG": cfg_path}):
                code, out = self.req("/api/camera/wb_freeze", {"settle_s": 0.5, "save": True})
            with open(cfg_path, encoding="utf-8") as fh:
                saved = json.load(fh)
        self.assertEqual(code, 200)
        self.assertTrue(out["ok"])
        self.assertEqual(freeze_calls, [0.5])
        self.assertEqual(saved["camera"]["wb_mode"], "auto_freeze")
        self.assertEqual(saved["camera"]["wb_kelvin"], 3800)


if __name__ == "__main__":
    unittest.main()
