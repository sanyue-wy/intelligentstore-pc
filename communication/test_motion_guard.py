"""Exercise the last transport boundary using only recorded writes."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from communication.client import AutoPickAuthorization, IntelligentSortingClient
from communication.protocol import (
    CmdFlags, GripCmd, HostCmd, StorageCmd, TrayCmd, ZCmd, pack_cmd, unpack_cmd,
)


class FakeSerial:
    is_open = True

    def __init__(self):
        self.frames = []

    def write(self, data):
        self.frames.append(unpack_cmd(data))
        return len(data)


class MotionGuardTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('IS_ROBOT_LIMITS', None)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'calib.json'
        self.path.write_text(json.dumps({'robot_limits_mm': {
            'x_min': 0, 'x_max': 10, 'y_min': 0, 'y_max': 20}}), encoding='utf8')
        self.client = IntelligentSortingClient()
        self.client.motion_calib_path = self.path
        self.fake = FakeSerial()
        self.client._serial = self.fake
        self.client._running = True
        self.allowed = True

    @contextmanager
    def auto_pick_write_guard(self, target, *, permit=False):
        yield self.allowed, 'expired'

    def test_four_closed_edges_and_sub_encoding_step_outside(self):
        for x, y in [(0, 10), (10, 10), (5, 0), (5, 20)]:
            self.assertTrue(self.client.send_move(1, x, y, wait_ack=False))
        for x, y in [(-0.0001, 10), (10.0001, 10), (5, -0.0001), (5, 20.0001)]:
            self.assertFalse(self.client.send_move(1, x, y, wait_ack=False))
        self.assertEqual([frame.flags for frame in self.fake.frames], [CmdFlags.MOTION] * 4)

    def test_invalid_values_and_invalid_configuration_emit_no_motion(self):
        for val in (float('nan'), float('inf'), None, False, 'bad'):
            self.assertFalse(self.client.send_move(1, val, 5, wait_ack=False))
        for malformed in ('{broken', '{}', '{"robot_limits_mm":{"x_min":9,"x_max":1,"y_min":0,"y_max":10}}'):
            self.path.write_text(malformed, encoding='utf8')
            self.assertFalse(self.client.send_move(1, 1, 5, wait_ack=False))
        self.assertEqual(self.fake.frames, [])
        self.assertTrue(self.client.send_estop())
        self.assertTrue(self.client.send_cancel(wait_ack=False))
        self.assertEqual([frame.flags for frame in self.fake.frames], [CmdFlags.ESTOP, CmdFlags.CANCEL])

    def test_expired_auto_pick_and_retry_revalidation(self):
        auth = AutoPickAuthorization(self, SimpleNamespace(x_mm=5, y_mm=10))
        self.allowed = False
        self.assertFalse(self.client.send_move(1, 5, 10, wait_ack=False, auto_pick=auth))
        self.assertFalse(self.client.send_storage_slot(1, wait_ack=False, auto_pick=auth))
        self.assertFalse(self.client.send_permit(1, wait_ack=False, auto_pick=auth))
        self.assertEqual(self.fake.frames, [])
        self.allowed = True
        write = self.fake.write

        def write_then_revoke(data):
            result = write(data)
            self.allowed = False
            return result

        self.fake.write = write_then_revoke
        self.assertFalse(self.client.send_cmd(CmdFlags.MOTION, task_id=1, x_mm=5, y_mm=10,
                                              ack_timeout_s=0, auto_pick=auth))
        self.assertEqual([frame.flags for frame in self.fake.frames], [CmdFlags.MOTION])

    def test_valid_auto_pick_and_manual_permit_does_not_unlock_it(self):
        auth = AutoPickAuthorization(self, SimpleNamespace(x_mm=5, y_mm=10))
        self.assertTrue(self.client.send_move(1, 5, 10, wait_ack=False, auto_pick=auth))
        self.assertFalse(self.client.send_permit(1, wait_ack=False, manual=True))
        self.assertTrue(self.client.send_permit(1, wait_ack=False, auto_pick=auth))
        self.assertEqual([frame.flags for frame in self.fake.frames], [CmdFlags.MOTION, CmdFlags.PERMIT])

    def test_missing_limits_only_block_coordinate_motion(self):
        self.path.write_text(json.dumps({"robot_limits_mm": None}), encoding="utf8")
        self.assertTrue(self.client.send_grip_close(wait_ack=False))
        self.assertTrue(self.client.send_z_down(wait_ack=False))
        self.assertTrue(self.client.send_tray_shake(wait_ack=False))
        self.assertTrue(self.client.send_storage_step(True, wait_ack=False))
        self.assertTrue(self.client.send_storage_slot(2, wait_ack=False))
        frames = self.fake.frames
        self.assertEqual(len(frames), 5)
        self.assertEqual([f.flags for f in frames],
                         [CmdFlags.GRIP, CmdFlags.Z_MOTION, CmdFlags.AUX,
                          CmdFlags.AUX, CmdFlags.AUX])
        self.assertEqual(frames[0].grip_cmd, GripCmd.CLOSE)
        self.assertEqual(frames[1].z_cmd, ZCmd.DOWN)
        self.assertEqual(frames[2].tray_cmd, TrayCmd.SHAKE)
        self.assertEqual(frames[3].storage_cmd, StorageCmd.STEP_CCW)
        self.assertEqual(frames[4].storage_cmd, StorageCmd.GOTO_SLOT)
        self.assertEqual(frames[4].storage_param, 2)

        self.assertFalse(self.client.send_move(1, 5, 10, wait_ack=False))
        self.assertEqual(self.client.last_send_error, "机械臂限位缺失或无效")
        self.assertFalse(self.client.send_permit(1, wait_ack=False, manual=True))
        self.assertEqual(self.client.last_send_error, "机械臂限位缺失或无效")
        self.assertEqual(len(self.fake.frames), 5)

    def test_missing_limits_still_guard_auto_pick_and_bad_commands(self):
        self.path.write_text(json.dumps({"robot_limits_mm": None}), encoding="utf8")
        auth = AutoPickAuthorization(self, SimpleNamespace(x_mm=5, y_mm=10))
        self.assertFalse(self.client.send_move(1, 5, 10, wait_ack=False, auto_pick=auth))
        self.assertFalse(self.client.send_storage_slot(1, wait_ack=False, auto_pick=auth))
        self.assertEqual(self.fake.frames, [])
        bad = HostCmd(flags=CmdFlags.AUX, seq=1, storage_cmd=StorageCmd.GOTO_SLOT,
                      storage_param=6)
        self.assertFalse(self.client.send_raw_frame(pack_cmd(bad)))
        self.assertEqual(self.client.last_send_error, "无效托盘或储物格指令")
        self.assertEqual(self.fake.frames, [])
