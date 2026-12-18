# -*- coding: utf-8 -*-
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from communication.client import AutoPickAuthorization
from UI.virtual_stm import VirtualPickGate, virtual_stm_enabled
from webui.flow_debug import FlowDebug


class TestVirtualPickGate(unittest.TestCase):
    def test_only_explicit_env_enables_virtual_mode(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(virtual_stm_enabled())
        with patch.dict(os.environ, {"IS_VIRTUAL_STM": "1"}, clear=True):
            self.assertTrue(virtual_stm_enabled())
        with patch.dict(os.environ, {"VIRTUAL_STM": "true"}, clear=True):
            self.assertTrue(virtual_stm_enabled())

    def test_authorize_targets_copies_and_binds_batch(self):
        original = SimpleNamespace(
            category="cube|red|", shape="cube", color="red", info="",
            auto_pick_allowed=False, auto_pick_reason="tray_observation_unreliable",
            diagnostics={"source": "test"}, x_mm=10.0, y_mm=20.0,
        )
        gate = VirtualPickGate()
        targets = gate.authorize_targets([original])

        self.assertFalse(original.auto_pick_allowed)
        self.assertEqual(original.auto_pick_reason, "tray_observation_unreliable")
        self.assertTrue(targets[0].auto_pick_allowed)
        self.assertEqual(targets[0].auto_pick_reason, "")
        self.assertEqual(targets[0].x_mm, original.x_mm)
        self.assertEqual(targets[0].diagnostics["source"], "test")
        self.assertEqual(targets[0].diagnostics["virtual_stm_original_reason"],
                         "tray_observation_unreliable")
        self.assertEqual(gate.validate_auto_pick(targets[0]), (True, ""))
        self.assertEqual(gate.validate_auto_pick(original),
                         (False, "virtual_target_not_authorized"))

        auth = AutoPickAuthorization(gate, targets[0])
        with auth.guard(permit=True) as verdict:
            self.assertEqual(verdict, (True, "virtual_stm"))

    def test_flow_scan_only_authorizes_mock_and_clears_on_client_change(self):
        original = SimpleNamespace(
            category="cube|red|", shape="cube", color="red", info="",
            auto_pick_allowed=False, auto_pick_reason="tray_observation_unreliable",
            diagnostics={"source": "test"}, x_mm=10.0, y_mm=20.0,
        )
        svc = SimpleNamespace(scan=lambda: ([original], {"n": 1}))
        mock = SimpleNamespace(is_mock=True)
        real = SimpleNamespace(is_mock=False)
        with patch.dict(os.environ, {"IS_VIRTUAL_STM": "1"}, clear=True):
            flow = FlowDebug(svc, client=mock)
            flow.scan()
            self.assertFalse(original.auto_pick_allowed)
            self.assertTrue(flow.targets[0].auto_pick_allowed)
            self.assertIs(flow._pick_authority(), flow._virtual_gate)

            flow.client = real
            self.assertIs(flow._pick_authority(), svc)
            flow.scan()
            self.assertFalse(flow.targets[0].auto_pick_allowed)
            self.assertIs(flow._pick_authority(), svc)

    def test_real_client_pending_target_never_reaches_controller(self):
        from MessegeCenter.topics import VisionTarget

        target = VisionTarget(category="cube|red|", label="red", confidence=0.95,
                              x_mm=10.0, y_mm=20.0)
        svc = SimpleNamespace(
            scan=lambda: ([target], {"n": 1}),
            validate_auto_pick=lambda _target: (False, "tray_position_mismatch"),
            calibrator=SimpleNamespace(config_path=None),
        )
        client = SimpleNamespace(is_mock=False, is_connected=True)
        with patch.dict(os.environ, {"IS_VIRTUAL_STM": "1"}, clear=True):
            flow = FlowDebug(svc, client=client)
            flow.scan()
            with patch.object(flow, "_ctrl", side_effect=AssertionError("机械臂控制器不应被调用")):
                result = flow.exec_one()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "tray_position_mismatch")

    def test_strict_run_blocks_planner_rejection(self):
        target = SimpleNamespace(
            label="red", auto_pick_allowed=True, auto_pick_reason="",
            x_mm=10.0, y_mm=20.0,
        )
        svc = SimpleNamespace(
            scan=lambda: ([target], {"n": 1}),
            validate_auto_pick=lambda _target: (True, ""),
            calibrator=SimpleNamespace(config_path=None),
        )
        client = SimpleNamespace(is_mock=False, is_connected=True)
        with patch.dict(os.environ, {}, clear=True):
            flow = FlowDebug(svc, client=client)
            flow.targets = [target]
            flow.planner = SimpleNamespace(
                pick_next=lambda _targets: target,
                assess=lambda _target, _targets: "目标重叠风险",
            )
            with patch.object(flow, "_ensure_client", return_value=True), \
                    patch.object(flow, "_ctrl", side_effect=AssertionError("不应执行动作")):
                result = flow.exec_one({"strict": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "目标重叠风险")

    def test_flow_debug_authority_requires_mock_client(self):
        svc = SimpleNamespace()
        gate = VirtualPickGate()
        with patch.dict(os.environ, {"IS_VIRTUAL_STM": "1"}, clear=True):
            fd_mock = FlowDebug(svc, client=SimpleNamespace(is_mock=True))
            fd_mock._virtual_gate = gate
            self.assertIs(fd_mock._pick_authority(), gate)

            fd_real = FlowDebug(svc, client=SimpleNamespace(is_mock=False))
            fd_real._virtual_gate = gate
            self.assertIs(fd_real._pick_authority(), svc)
        with patch.dict(os.environ, {}, clear=True):
            fd_mock = FlowDebug(svc, client=SimpleNamespace(is_mock=True))
            fd_mock._virtual_gate = gate
            self.assertIs(fd_mock._pick_authority(), svc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
