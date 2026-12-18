# -*- coding: utf-8 -*-
"""Spatial white-reference fingerprints/gates; pure snapshots, no hardware."""
from __future__ import annotations

import copy
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from vision import gates as G


CAM = {"exposure_us": 12000, "gain_db": 0, "wb_kelvin": 4500,
       "width": 640, "height": 480, "device": "/dev/video0",
       "fourcc": "MJPG", "swap_rb": False}
HSV = {"red": [[0, 100, 100], [10, 255, 255]]}


def status(enabled=True, active=True, map_id="a" * 64):
    return {"settings": {"enabled": enabled, "strength": 0.8,
                         "gain_min": 0.8, "gain_max": 1.25, "path": "white_map.json"},
            "active": active, "reason": "ready" if active else "map_missing",
            "map": {"id": map_id, "version": 1, "algorithm": "bgr-grid-v1"},
            "path": "/unused/white_map.json"}


def old_fp(cam):
    # Frozen legacy payload: adding even a disabled flag would break this contract.
    cam = cam or {}
    payload = {"exposure_us": cam.get("exposure_us"), "gain_db": cam.get("gain_db"),
               "wb_kelvin": cam.get("wb_kelvin"),
               "size": [cam.get("width"), cam.get("height")],
               "device": str(cam.get("device", "")),
               "fourcc": str(cam.get("fourcc", "")),
               "swap_rb": bool(cam.get("swap_rb", False))}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:12]


def context(snapshot=None, enabled=True, saved=None, source="hsv"):
    return G.Ctx(vcfg_camera=copy.deepcopy(CAM),
                 vcfg_color={"source": source, "wb_spatial": {"enabled": enabled}},
                 classes={"hsv": copy.deepcopy(HSV),
                          "imaging_fp": old_fp(CAM) if saved is None else saved},
                 white_map_status=copy.deepcopy(snapshot))


def check(ctx):
    return G._g_color_imaging(ctx, G.THRESHOLD_DEFAULTS)


class SpatialFingerprintTests(unittest.TestCase):
    def test_legacy_payload_and_none_are_identical(self):
        for cam in (None, {}, CAM, {"device": 1, "swap_rb": True},
                    dict(CAM, device="相机甲", fps=30)):
            with self.subTest(cam=cam):
                self.assertEqual(G.imaging_fp(cam), old_fp(cam))
                self.assertEqual(G.imaging_fp(cam, None), old_fp(cam))

    def test_disabled_ignores_any_map_strength_gains_and_diagnostics(self):
        snapshot = status(enabled=False)
        for name, value in (("strength", 0), ("gain_min", 0.5), ("gain_max", 2),
                            ("path", "changed.json")):
            snapshot["settings"][name] = value
            snapshot["map"] = {"id": "other"}
            snapshot["active"] = True
            self.assertIsNone(G.color_domain_from_white_map_status(snapshot))
            self.assertEqual(G.imaging_fp(CAM, G.color_domain_from_white_map_status(snapshot)),
                             old_fp(CAM))

    def test_spatial_has_explicit_whitelisted_schema(self):
        self.assertEqual(G.color_domain_from_white_map_status(status()), {
            "mode": "spatial", "map_id": "a" * 64, "strength": 0.8,
            "gain_min": 0.8, "gain_max": 1.25, "version": 1,
            "algorithm": "bgr-grid-v1"})

    def test_map_a_b_and_effective_knobs_change_fingerprint(self):
        original = status()
        fingerprint = G.imaging_fp(CAM, G.color_domain_from_white_map_status(original))
        self.assertNotEqual(fingerprint, old_fp(CAM))
        changed = copy.deepcopy(original)
        changed["map"]["id"] = "b" * 64
        self.assertNotEqual(fingerprint, G.imaging_fp(CAM, G.color_domain_from_white_map_status(changed)))
        for name, value in (("strength", 0.4), ("gain_min", 0.75), ("gain_max", 1.5)):
            changed = copy.deepcopy(original)
            changed["settings"][name] = value
            with self.subTest(name=name):
                self.assertNotEqual(fingerprint,
                                    G.imaging_fp(CAM, G.color_domain_from_white_map_status(changed)))

    def test_deterministic_numeric_and_key_order_normalization(self):
        domain = G.color_domain_from_white_map_status(status())
        domain.update(strength=1, gain_min=1, gain_max=2)
        other = dict(reversed(list(domain.items())))
        other.update(strength=1.0, gain_min=1.0, gain_max=2.0)
        self.assertEqual(G.imaging_fp(CAM, domain), G.imaging_fp(CAM, other))
        domain["strength"], other["strength"] = -0.0, 0
        self.assertEqual(G.imaging_fp(CAM, domain), G.imaging_fp(CAM, other))

    def test_no_effect_from_unknown_metadata_or_paths(self):
        original = status()
        changed = copy.deepcopy(original)
        changed.update(path="other.json", reason="fresh", timestamp=999)
        changed["settings"].update(path="renamed.json", rows=8)
        changed["map"].update(created_at="tomorrow", valid_cells=12)
        domain = G.color_domain_from_white_map_status(original)
        self.assertEqual(domain, G.color_domain_from_white_map_status(changed))
        self.assertEqual(G.imaging_fp(CAM, domain),
                         G.imaging_fp(CAM, dict(domain, timestamp=123, path="ignored")))

    def test_normalization_does_not_mutate_input(self):
        snapshot = status()
        before = copy.deepcopy(snapshot)
        domain = G.color_domain_from_white_map_status(snapshot)
        G.imaging_fp(CAM, domain)
        domain["strength"] = 0.1
        self.assertEqual(snapshot, before)

    def test_invalid_or_unknown_runtime_is_not_a_spatial_domain(self):
        bad = [None, {}, {"settings": {}},
               dict(status(), active=False), dict(status(), active=1),
               dict(status(), map=None)]
        for key, value in (("id", ""), ("version", 2), ("version", True),
                           ("algorithm", "future")):
            snapshot = status()
            snapshot["map"][key] = value
            bad.append(snapshot)
        for name, value in (("enabled", "true"), ("strength", float("nan")),
                            ("strength", float("inf")), ("strength", True),
                            ("strength", "0.8"), ("strength", -0.1), ("strength", 10 ** 500),
                            ("gain_min", 0.4), ("gain_max", 2.1)):
            snapshot = status()
            snapshot["settings"][name] = value
            bad.append(snapshot)
        for snapshot in bad:
            with self.subTest(snapshot=snapshot), self.assertRaises(ValueError):
                G.color_domain_from_white_map_status(snapshot)

    def test_explicit_invalid_domain_never_silently_falls_back(self):
        for domain in ({}, {"mode": "disabled"}, {"mode": "spatial"}):
            with self.subTest(domain=domain), self.assertRaises(ValueError):
                G.imaging_fp(CAM, domain)


class SpatialColorGateTests(unittest.TestCase):
    def test_disabled_keeps_legacy_success_details_and_text(self):
        ctx = context(status(), enabled=False)
        ok, text, details = check(ctx)
        self.assertTrue(ok)
        self.assertEqual(text, "颜色标定与当前成像一致 (imaging_fp %s)" % old_fp(CAM))
        self.assertEqual(details, {"source": "hsv", "imaging_fp_saved": old_fp(CAM),
                                  "imaging_fp_now": old_fp(CAM), "hsv_keys": ["red"],
                                  "camera": {k: CAM[k] for k in ("exposure_us", "gain_db", "wb_kelvin")}})

    def test_enabled_valid_snapshot_requires_spatial_fingerprint(self):
        snapshot = status()
        domain = G.color_domain_from_white_map_status(snapshot)
        ctx = context(snapshot, saved=G.imaging_fp(CAM, domain))
        self.assertTrue(check(ctx)[0])
        ctx.classes["imaging_fp"] = old_fp(CAM)
        self.assertFalse(check(ctx)[0])

    def test_changed_map_and_gains_invalidate_saved_hsv(self):
        snapshot = status()
        saved = G.imaging_fp(CAM, G.color_domain_from_white_map_status(snapshot))
        changed = copy.deepcopy(snapshot)
        changed["map"]["id"] = "b" * 64
        self.assertFalse(check(context(changed, saved=saved))[0])
        for name, value in (("strength", 0.7), ("gain_min", 0.7), ("gain_max", 1.6)):
            changed = copy.deepcopy(snapshot)
            changed["settings"][name] = value
            with self.subTest(name=name):
                self.assertFalse(check(context(changed, saved=saved))[0])

    def test_disabled_does_not_accept_spatial_thresholds(self):
        saved = G.imaging_fp(CAM, G.color_domain_from_white_map_status(status()))
        ctx = context(status(), enabled=False, saved=saved)
        self.assertFalse(check(ctx)[0])
        self.assertEqual(check(ctx)[2]["imaging_fp_now"], old_fp(CAM))

    def test_unverified_map_cannot_pass_with_old_fingerprint(self):
        for snapshot in (None, status(active=False), status(enabled=False),
                         dict(status(), map=None), dict(status(), active="true")):
            with self.subTest(snapshot=snapshot):
                ok, text, details = check(context(snapshot))
                self.assertFalse(ok)
                self.assertIn("白基准空间地图未就绪", text)
                self.assertIsNone(details["imaging_fp_now"])

    def test_missing_damaged_incompatible_or_unknown_support_all_block(self):
        for reason in ("map_missing", "invalid_json", "map_incompatible", "detector_support_unknown"):
            snapshot = status(active=False)
            snapshot["reason"] = reason
            ok, text, _ = check(context(snapshot))
            self.assertFalse(ok)
            self.assertIn(reason, text)

    def test_spatial_readiness_cannot_be_bypassed_with_non_hsv_source(self):
        self.assertFalse(check(context(status(active=False), source="model"))[0])

    def test_legacy_non_hsv_branch_remains_unchanged_when_disabled(self):
        ok, text, details = check(context(None, enabled=False, source="model"))
        self.assertTrue(ok)
        self.assertEqual(text, "颜色来源 source=model (不是 hsv), 成像一致性不适用")
        self.assertNotIn("color_domain", details)

    def test_evaluate_preserves_gate_id_and_respects_fail_level(self):
        ctx = context(status(active=False))
        levels = {name: "off" for name in G.GATE_IDS}
        levels["color_imaging"] = "fail"
        with patch.dict("os.environ", {}, clear=True):
            report = G.evaluate(ctx, gates_cfg=levels)
        self.assertFalse(report.ok)
        self.assertEqual([item.id for item in report.fails], ["color_imaging"])


class SpatialGateContextTests(unittest.TestCase):
    def fake_service(self, snapshot):
        svc = SimpleNamespace(
            calibrator=SimpleNamespace(config_path="unused.json"),
            cfg=SimpleNamespace(camera=copy.deepcopy(CAM),
                                color={"source": "hsv", "wb_spatial": {"enabled": True}},
                                source="fake.json"),
            white_map_status=Mock(return_value=copy.deepcopy(snapshot)),
            start=Mock(side_effect=AssertionError("must not start hardware")),
            get_latest_raw_frame=Mock(side_effect=AssertionError("must not request frames")))
        return svc

    def build(self, service):
        with patch.object(G, "_load_json", return_value={}):
            return G.build_context(service=service, race=False, env={})

    def test_service_snapshot_only_no_camera_or_acquisition(self):
        svc = self.fake_service(status())
        ctx = self.build(svc)
        svc.white_map_status.assert_called_once_with()
        svc.start.assert_not_called()
        svc.get_latest_raw_frame.assert_not_called()
        ctx.classes = {"hsv": HSV, "imaging_fp": G.imaging_fp(
            CAM, G.color_domain_from_white_map_status(status()))}
        self.assertTrue(check(ctx)[0])

    def test_disabled_never_queries_status_even_if_it_would_error(self):
        svc = self.fake_service(None)
        svc.cfg.color["wb_spatial"]["enabled"] = False
        svc.white_map_status.side_effect = AssertionError("disabled should ignore maps")
        ctx = self.build(svc)
        svc.white_map_status.assert_not_called()
        ctx.classes = {"hsv": HSV, "imaging_fp": old_fp(CAM)}
        self.assertTrue(check(ctx)[0])

    def test_unavailable_or_broken_status_does_not_fallback(self):
        for mode in ("missing", "exception", "inactive", "disabled"):
            svc = self.fake_service(status(active=False))
            if mode == "missing":
                del svc.white_map_status
            elif mode == "exception":
                svc.white_map_status.side_effect = RuntimeError("map corrupt")
            elif mode == "disabled":
                svc.white_map_status.return_value = status(enabled=False)
            ctx = self.build(svc)
            ctx.classes = {"hsv": HSV, "imaging_fp": old_fp(CAM)}
            with self.subTest(mode=mode):
                self.assertTrue(ctx.white_map_error)
                self.assertFalse(check(ctx)[0])

    def test_offline_enabled_cannot_certify_map_path_or_old_fingerprint(self):
        fake_cfg = SimpleNamespace(camera=copy.deepcopy(CAM),
                                   color={"source": "hsv", "wb_spatial": {
                                       "enabled": True, "path": "/claimed/valid.json"}},
                                   source="fake.json")
        # No real files are read and no CoordinateCalibrator is constructed.
        with patch.object(G, "_load_json", return_value={}), \
                patch("vision.config.load_vision_config", return_value=fake_cfg), \
                patch("vision.calibration.CoordinateCalibrator", side_effect=RuntimeError("offline fake")):
            ctx = G.build_context(service=None, race=False, env={})
        ctx.classes = {"hsv": HSV, "imaging_fp": old_fp(CAM)}
        self.assertIn("运行态空间基准尚未核验", ctx.white_map_error)
        ok, text, details = check(ctx)
        self.assertFalse(ok)
        self.assertIn("尚未核验", text)
        self.assertIsNone(details["imaging_fp_now"])


if __name__ == "__main__":
    unittest.main()
