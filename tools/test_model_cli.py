# -*- coding: utf-8 -*-
"""tools/model_cli.py 单元测试（全 mock 或临时目录，不触碰真实 vision/models/ 或比赛锁）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from tools import model_candidates as store, model_cli


class ModelCLITest(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = model_cli.main(argv)
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_help_and_convert_note(self):
        code, out, _ = self.run_cli(["--help"])
        self.assertEqual(code, 0)
        for sub in ("status", "import", "inspect", "approve", "validate",
                    "promote", "rollback", "delete", "dataset", "convert"):
            self.assertIn(sub, out)
        code, out, _ = self.run_cli(["convert", "--help"])
        self.assertEqual(code, 0)
        self.assertIn("唯一不输出 JSON", out)
        self.assertIn("IS_SSH_BATCH=1", out)

    def test_status_returns_valid_json_and_isolates_underlying_prints(self):
        def noisy_summaries():
            print("NOISY_STDOUT_FROM_UNDERLYING")
            return [{"id": "abcd1234", "stage": "converted"}]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            models = root / "models"
            cands = root / "candidates"
            models.mkdir()
            cands.mkdir()
            (models / "model.bin").write_bytes(b"bin")
            (models / "ACTIVE.json").write_text(json.dumps({"id": "abcd1234"}), encoding="utf-8")
            lock = root / "competition.lock"
            with patch.object(store, "MODELS", models), \
                 patch.object(store, "CANDIDATES", cands), \
                 patch.object(store, "COMPETITION_LOCK", lock), \
                 patch.object(store, "summaries", side_effect=noisy_summaries), \
                 patch.object(store, "backups", return_value=[]), \
                 patch("tools.model_dataset.stats", return_value={"regression": {"images": 0, "coverage": {}}}), \
                 patch.object(model_cli, "_board_ready", return_value=False):
                code, out, err = self.run_cli(["status"])
        self.assertEqual(code, 0)
        self.assertNotIn("NOISY_STDOUT_FROM_UNDERLYING", out)
        self.assertIn("NOISY_STDOUT_FROM_UNDERLYING", err)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertEqual(data["active"], {"id": "abcd1234"})
        self.assertFalse(data["competition_lock"])
        self.assertFalse(data["board_ready"])
        self.assertEqual(len(data["candidates"]), 1)

    def test_approve_requires_confirm_diff(self):
        code, _, err = self.run_cli(["approve", "abcd1234"])
        self.assertEqual(code, 2)
        self.assertIn("--confirm-diff", err)

    def test_approve_saves_classes_then_approves_with_revision(self):
        calls = []

        def fake_review(cid, rows=None, *, approve=False, reviewer="本地操作员", revision=None):
            calls.append((cid, rows, approve, reviewer, revision))
            return {"classes": [], "diff": {}, "revision": "rev-after", "state": {"stage": "approved"}}

        with tempfile.TemporaryDirectory() as tmp:
            cf = Path(tmp) / "classes.json"
            cf.write_text(json.dumps({"classes": [{"id": 0, "name": "cube"}]}), encoding="utf-8")
            with patch.object(store, "review", side_effect=fake_review), \
                 patch.object(store, "details", return_value={"revision": "rev-123"}):
                code, out, _ = self.run_cli([
                    "approve", "abcd1234", "--confirm-diff", "--classes-json", str(cf),
                ])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["ok"])
        self.assertEqual(calls[0], ("abcd1234", [{"id": 0, "name": "cube"}], False, "本地操作员", None))
        self.assertEqual(calls[1], ("abcd1234", None, True, "AI助手", "rev-123"))

    def test_import_inspect_promote_rollback_delete_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            z = Path(tmp) / "cand.zip"
            z.write_bytes(b"zipdata")
            dest = Path(tmp) / "abcd1234"
            dest.mkdir()
            (dest / "state.json").write_text(json.dumps({"stage": "converted"}), encoding="utf-8")
            with patch("tools.candidate_import.import_candidate", return_value=dest):
                code, out, _ = self.run_cli(["import", str(z)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), {"ok": True, "id": "abcd1234", "stage": "converted"})

            with patch.object(store, "details", return_value={"classes": [], "diff": {}, "revision": "r1", "state": {}}):
                code, out, _ = self.run_cli(["inspect", "abcd1234"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["revision"], "r1")

            with patch.object(store, "candidate", return_value=dest) as cand_mock, \
                 patch.object(store, "promote_candidate", return_value={"backup_id": "20261224-010203", "restart_hint": "restart"}) as prom_mock:
                code, out, _ = self.run_cli(["promote", "abcd1234"])
            self.assertEqual(code, 0)
            cand_mock.assert_called_once_with("abcd1234")
            prom_mock.assert_called_once_with(dest)
            self.assertEqual(json.loads(out)["backup_id"], "20261224-010203")

            # promote does not accept --force
            code, _, _ = self.run_cli(["promote", "abcd1234", "--force"])
            self.assertEqual(code, 2)

            with patch.object(store, "rollback", return_value={"backup_id": "20261224-010203", "restart_hint": "restart"}):
                code, out, _ = self.run_cli(["rollback", "20261224-010203"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out)["ok"])

            with patch.object(store, "delete") as del_mock:
                code, out, _ = self.run_cli(["delete", "abcd1234"])
            self.assertEqual(code, 0)
            del_mock.assert_called_once_with("abcd1234")
            self.assertTrue(json.loads(out)["ok"])

    def test_candidate_error_maps_to_exit_1_json(self):
        with patch.object(store, "delete", side_effect=store.CandidateError(409, "比赛锁存在，设置只读")):
            code, out, _ = self.run_cli(["delete", "deadbeef"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data, {"ok": False, "code": 409, "error": "比赛锁存在，设置只读"})

    def test_validate_subprocess_exit_0_and_3(self):
        with tempfile.TemporaryDirectory() as tmp:
            cand = Path(tmp) / "abcd1234"
            cand.mkdir()
            (cand / "report.json").write_text(json.dumps({
                "consistency": 0.95,
                "performance": {"fps": 20.0},
                "regression": {"status": "evaluated"},
                "validation_error": "回归图片不足",
            }), encoding="utf-8")
            with patch.object(store, "candidate", return_value=cand), \
                 patch.object(model_cli.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run_mock:
                code, out, _ = self.run_cli(["validate", "abcd1234", "--force"])
            self.assertEqual(code, 0)
            cmd = run_mock.call_args.args[0]
            self.assertIn("--validate", cmd)
            self.assertIn("abcd1234", cmd)
            self.assertIn("--force", cmd)
            self.assertEqual(json.loads(out)["consistency"], 0.95)

            with patch.object(store, "candidate", return_value=cand), \
                 patch.object(model_cli.subprocess, "run", return_value=SimpleNamespace(returncode=3)):
                code, out, _ = self.run_cli(["validate", "abcd1234"])
            self.assertEqual(code, 3)
            data = json.loads(out)
            self.assertFalse(data["ok"])
            self.assertIn("回归图片不足", data["error"])

    def test_convert_passthrough_sets_ssh_batch_and_exit_code(self):
        with patch.object(model_cli.subprocess, "run", return_value=SimpleNamespace(returncode=4)) as run_mock:
            code, out, _ = self.run_cli(["convert", "--", "tools/build/incoming/best.pt", "--dry-run"])
        self.assertEqual(code, 4)
        self.assertEqual(out, "")
        args = run_mock.call_args.args[0]
        env = run_mock.call_args.kwargs["env"]
        self.assertEqual(args[1:], [str(model_cli.CONVERT_PY), "tools/build/incoming/best.pt", "--dry-run"])
        self.assertEqual(env.get("IS_SSH_BATCH"), "1")

    def test_dataset_stats_and_capture(self):
        with patch("tools.model_dataset.stats", return_value={"regression": {"images": 2, "coverage": {}}}), \
             patch("tools.model_dataset.recordings", return_value=[Path("/x/a.jpg")]):
            code, out, _ = self.run_cli(["dataset", "stats"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["recordings"], ["a.jpg"])

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "frame.jpg"
            img.write_bytes(b"fake")
            fake_frame = np.zeros((10, 10, 3), dtype=np.uint8)
            fake_preview = {"image": "b64", "names": ["cube"], "targets": [{"name": "cube", "conf": 0.9, "box": [0.5, 0.5, 0.2, 0.2]}]}
            with patch("cv2.imread", return_value=fake_frame), \
                 patch("vision.yolo_engine.YoloEngine", return_value=SimpleNamespace(is_ready=True)), \
                 patch("vision.config.load_vision_config", return_value=SimpleNamespace(model={})), \
                 patch("tools.model_dataset.preview", return_value=(b"jpg", fake_preview)), \
                 patch("tools.model_dataset.save", return_value="saved.jpg") as save_mock:
                code, out, _ = self.run_cli(["dataset", "capture", "--kind", "regression", "--image", str(img)])
                self.assertEqual(code, 0)
                data = json.loads(out)
                self.assertFalse(data["saved"])
                self.assertNotIn("image", data)
                save_mock.assert_not_called()

                code, out, _ = self.run_cli([
                    "dataset", "capture", "--kind", "regression", "--image", str(img),
                    "--labels", '["cube"]',
                ])
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["file"], "saved.jpg")
                save_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
