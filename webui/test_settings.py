# -*- coding: utf-8 -*-
"""精简设置页 webui/settings.py 与 HTTP 路由单元测试（全部使用临时目录，不触碰真实模型）。"""
from __future__ import annotations

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tools import model_candidates as store
from webui import pages
from webui.settings import ModelSwitch, SwitchError


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _make_backup(models_dir: Path, backup_id: str, model_id: str | None,
                 bin_bytes: bytes | None, class_count: int = 2) -> Path:
    bdir = models_dir / "old" / backup_id
    bdir.mkdir(parents=True, exist_ok=True)
    files = {}
    if bin_bytes is not None:
        (bdir / "model.bin").write_bytes(bin_bytes)
        files["model.bin"] = store.digest(bdir / "model.bin")
        (bdir / "model.onnx").write_bytes(b"onnx-" + model_id.encode("utf-8") if model_id else b"onnx")
        files["model.onnx"] = store.digest(bdir / "model.onnx")
        _write_json(bdir / "model.json", {"names": [f"c{i}" for i in range(class_count)]})
        files["model.json"] = store.digest(bdir / "model.json")
    classes = {"classes": [{"id": i, "name": f"c{i}"} for i in range(class_count)]}
    _write_json(bdir / "classes.json", classes)
    files["classes.json"] = store.digest(bdir / "classes.json")
    if model_id is not None:
        _write_json(bdir / "ACTIVE.json", {
            "id": model_id,
            "sha256": files.get("model.bin", ""),
            "promoted_at": "2026-12-01T00:00:00+08:00",
            "backup_id": "",
            "bin": "model.bin",
            "onnx": "model.onnx",
        })
        files["ACTIVE.json"] = store.digest(bdir / "ACTIVE.json")
    _write_json(bdir / "backup_manifest.json", {
        "created_at": "2026-12-01T00:00:00+08:00",
        "files": files,
    })
    return bdir


def _make_candidate(cands_dir: Path, cid: str, has_bin: bool = True, stage: str = "validated") -> None:
    cdir = cands_dir / cid
    cdir.mkdir(parents=True, exist_ok=True)
    if has_bin:
        (cdir / "model.bin").write_bytes(b"cand-bin-" + cid.encode("utf-8"))
    _write_json(cdir / "meta.json", {"names": ["a", "b"]})
    _write_json(cdir / "report.json", {"created_at": "2026-12-20T00:00:00+08:00"})
    _write_json(cdir / "state.json", {"stage": stage})


class ModelSwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.models = self.root / "models"
        self.classes = self.root / "classes.json"
        self.cands = self.root / "candidates"
        self.lock = self.root / "competition.lock"
        self.models.mkdir()
        self.cands.mkdir()

        # Active model
        (self.models / "model.bin").write_bytes(b"active-bin")
        (self.models / "model.onnx").write_bytes(b"active-onnx")
        _write_json(self.models / "model.json", {"names": ["x", "y"]})
        _write_json(self.classes, {"classes": [{"id": 0, "name": "x"}, {"id": 1, "name": "y"}]})
        _write_json(self.models / "ACTIVE.json", {
            "id": "act00001",
            "sha256": store.digest(self.models / "model.bin"),
            "promoted_at": "2026-12-20T00:00:00+08:00",
            "backup_id": "20261210-000001",
            "bin": "model.bin",
            "onnx": "model.onnx",
        })

        # Legacy flat file
        old_dir = self.models / "old"
        old_dir.mkdir(parents=True, exist_ok=True)
        (old_dir / "legacy_old.onnx").write_bytes(b"legacy")

        # Backups: 2 distinct bin backups + 1 bin backup matching active sha + 1 without model.bin
        _make_backup(self.models, "20261211-000001", "bak00001", b"backup-bin-1", class_count=3)
        _make_backup(self.models, "20261212-000001", "bak00002", b"backup-bin-2", class_count=4)
        _make_backup(self.models, "20261213-000001", "act00001", b"active-bin", class_count=2)
        _make_backup(self.models, "20261214-000001", None, None, class_count=2)

        # Candidates: 1 with bin, 1 without bin
        _make_candidate(self.cands, "cafebabe", has_bin=True, stage="validated")
        _make_candidate(self.cands, "dead0000", has_bin=False, stage="converted")

        self.switcher = ModelSwitch(models_dir=self.models, classes_json=self.classes, candidates_dir=self.cands)
        self.lock_patch = patch.object(store, "COMPETITION_LOCK", self.lock)
        self.cand_patch = patch.object(store, "CANDIDATES", self.cands)
        self.lock_patch.start()
        self.cand_patch.start()

    def tearDown(self):
        self.cand_patch.stop()
        self.lock_patch.stop()
        self.tmp.cleanup()

    def test_list_counts_dedupes_active_sha_and_marks_non_bin(self):
        data = self.switcher.list()
        self.assertTrue(data["ok"])
        self.assertFalse(data["competition_lock"])
        self.assertEqual(data["summary"], {"total": 4, "active": 1, "backups": 2, "candidates": 1})
        by_id = {b["id"]: b for b in data["backups"]}
        self.assertTrue(by_id["20261211-000001"]["switchable"])
        self.assertTrue(by_id["20261213-000001"]["same_as_active"])
        self.assertFalse(by_id["20261214-000001"]["switchable"])
        self.assertEqual(by_id["20261214-000001"]["note"], "无 .bin，不可切换")
        self.assertEqual([c["id"] for c in data["candidates"]], ["cafebabe"])
        self.assertEqual([f["name"] for f in data["legacy_files"]], ["legacy_old.onnx"])

    def test_switch_uses_rollback_and_creates_backup(self):
        before_ids = {b["id"] for b in store.backups(self.models)}
        res = self.switcher.switch({"backup_id": "20261211-000001", "confirm": True})
        self.assertTrue(res["ok"])
        self.assertEqual(res["switched_to"], "20261211-000001")
        self.assertIn("restart_hint", res)
        self.assertIn("调试台", res["restart_hint"])
        after_active = store.read(self.models / "ACTIVE.json")
        self.assertEqual(after_active["id"], "bak00001")
        after_ids = {b["id"] for b in store.backups(self.models)}
        self.assertEqual(len(after_ids - before_ids), 1)
        self.assertIn(res["new_backup_id"], after_ids - before_ids)

    def test_switch_rejects_when_competition_lock_exists(self):
        self.lock.write_text("1234\n", encoding="utf-8")
        with self.assertRaises(SwitchError) as ctx:
            self.switcher.switch({"backup_id": "20261211-000001", "confirm": True})
        self.assertEqual(ctx.exception.code, 409)
        self.assertEqual(store.read(self.models / "ACTIVE.json")["id"], "act00001")

    def test_switch_validation_errors(self):
        cases = [
            ({"backup_id": "20261211-000001"}, 400),
            ({"backup_id": "bad/id", "confirm": True}, 400),
            ({"backup_id": "20990101-000001", "confirm": True}, 404),
            ({"backup_id": "20261214-000001", "confirm": True}, 409),
            ("not-a-dict", 400),
        ]
        for body, expected_code in cases:
            with self.subTest(body=body):
                with self.assertRaises(SwitchError) as ctx:
                    self.switcher.switch(body)
                self.assertEqual(ctx.exception.code, expected_code)


class SettingsHTTPTest(unittest.TestCase):
    def setUp(self):
        cwd = os.getcwd()
        try:
            from tools import vision_tool
        finally:
            os.chdir(cwd)
        self.tool = vision_tool
        self.svc = Mock()
        self.server = Mock()
        self.switcher = Mock()
        self.switcher.list.return_value = {"ok": True, "summary": {"total": 1, "active": 1, "backups": 0, "candidates": 0}}
        self.switcher.switch.return_value = {"ok": True, "switched_to": "20261211-000001", "new_backup_id": "20261224-000001", "restart_hint": "restart"}
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", self.server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock()),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock()),
                "webui.pages": pages,
                "webui.settings": SimpleNamespace(ModelSwitch=Mock(return_value=self.switcher)),
            }))
            fakes.enter_context(patch.dict(sys.modules, {
                "webui": SimpleNamespace(pages=pages),
            }))
            with self.assertLogs(self.tool.log, "INFO"):
                self.tool.main()
        _, self.handler = self.server.call_args.args

    def request(self, method, path, *, body=b"", headers=()):
        header_bytes = b"".join(f"{k}: {v}\r\n".encode() for k, v in headers)
        raw = io.BytesIO(f"{method} {path} HTTP/1.0\r\n".encode() + header_bytes + b"\r\n" + body)
        reply = io.BytesIO()
        with patch.object(self.handler, "setup", lambda h: vars(h).update(rfile=raw, wfile=reply)), \
             patch.object(self.handler, "finish", lambda h: None):
            self.handler(None, ("127.0.0.1", 1), None)
        head, _, data = reply.getvalue().partition(b"\r\n\r\n")
        return int(head.split()[1]), head, data

    def test_settings_page_models_and_csrf_switch(self):
        code, _, html = self.request("GET", "/settings")
        self.assertEqual(code, 200)
        self.assertIn(b'href="/settings"', html)

        code, _, data = self.request("GET", "/api/settings/models")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(data)["ok"])

        payload = json.dumps({"backup_id": "20261211-000001", "confirm": True}).encode()
        for hdrs in (
            (("Origin", "https://evil.invalid"), ("Host", "127.0.0.1:8090")),
            (("Sec-Fetch-Site", "cross-site"), ("Host", "127.0.0.1:8090")),
        ):
            code, _, _ = self.request("POST", "/api/settings/switch", body=payload,
                                      headers=hdrs + (("Content-Length", len(payload)),))
            self.assertEqual(code, 403)
        self.switcher.switch.assert_not_called()

        code, _, data = self.request("POST", "/api/settings/switch", body=payload,
                                     headers=(("Content-Length", len(payload)),))
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.switcher.switch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
