# -*- coding: utf-8 -*-
"""设置页后端单测: 上传 / 任务锁 / 选项白名单 / 结论 / 配置保留 / 恢复。

全部路径 monkeypatch 到 tempfile.mkdtemp(), 不碰仓库里的真实文件。
跑: cd <工程根> && python3 -m unittest webui.test_settings
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REAL_ROOT = os.path.dirname(HERE)
sys.path.insert(0, REAL_ROOT)

from webui import pages, settings as S   # noqa: E402


class FakeHeaders(dict):
    pass


class FakeRFile:
    def __init__(self, data, cut=None):
        self.data = data
        self.pos = 0
        self.cut = cut

    def read(self, n):
        if self.cut is not None and self.pos >= self.cut:
            return b""
        end = min(len(self.data), self.pos + n)
        if self.cut is not None:
            end = min(end, self.cut)
        b = self.data[self.pos:end]
        self.pos = end
        return b


class SettingsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="is_settings_")
        self._saved = {}
        for name in ("ROOT", "CONVERT_CFG", "STAGE_DIR", "JOBS_DIR", "MODELS_DIR", "OLD_DIR",
                     "CLASSES_JSON", "SSH_DIR", "SSH_KEY", "CONVERT_PY", "COMPETITION_LOCK",
                     "MAX_UPLOAD"):
            self._saved[name] = getattr(S, name)
        S.ROOT = self.tmp
        S.CONVERT_CFG = os.path.join(self.tmp, "tools", "convert_config.json")
        S.STAGE_DIR = os.path.join(self.tmp, "tools", "build", "incoming")
        S.JOBS_DIR = os.path.join(self.tmp, "tools", "build", "convert_jobs")
        S.MODELS_DIR = os.path.join(self.tmp, "vision", "models")
        S.OLD_DIR = os.path.join(S.MODELS_DIR, "old")
        S.CLASSES_JSON = os.path.join(self.tmp, "vision", "classes.json")
        S.SSH_DIR = os.path.join(self.tmp, "tools", ".convert_ssh")
        S.SSH_KEY = os.path.join(S.SSH_DIR, "id_ed25519")
        S.CONVERT_PY = os.path.join(self.tmp, "tools", "convert_model.py")
        S.COMPETITION_LOCK = os.path.join(self.tmp, "is_competition.lock")
        S.MAX_UPLOAD = 1024 ** 3
        for d in (S.STAGE_DIR, S.JOBS_DIR, S.MODELS_DIR, S.OLD_DIR, S.SSH_DIR):
            os.makedirs(d, exist_ok=True)
        os.makedirs(os.path.dirname(S.CONVERT_CFG), exist_ok=True)
        with open(S.CONVERT_CFG, "w", encoding="utf-8") as f:
            json.dump({"_说明": ["keep"], "_门禁说明": ["keep2"], "remote": "u@h",
                       "remote_type": "windows", "wsl_distro": "Ubuntu-22.04",
                       "remote_dir": "~/rdk_convert", "remote_init": "", "ssh_port": 22,
                       "cosine_min": 0.99, "consistency_min": 0.85,
                       "calib_min_images": 20, "calib_max_images": 200,
                       "hard_cases_dir": "dataset/hard_cases",
                       "regression_dir": "records/regress"}, f, ensure_ascii=False)
        with open(S.CLASSES_JSON, "w", encoding="utf-8") as f:
            json.dump({"classes": [{"id": 0, "name": "cube", "shape_cn": "cube", "height_mm": 30},
                                   {"id": 1, "name": "plate"}]}, f)
        self.sd = S.SettingsDebug()

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(S, k, v)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------------------------------------------------------- helpers
    def _script(self, body):
        p = os.path.join(self.tmp, "fake_convert.py")
        with open(p, "w", encoding="utf-8") as f:
            f.write(body)
        self.sd._command = p
        return p

    def _stage(self, name="m.pt", data=b"PK\x03\x04demo"):
        p = os.path.join(S.STAGE_DIR, name)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def _upload(self, name, data, length=None, cut=None):
        h = FakeHeaders()
        h["X-Filename"] = name
        if length is not None:
            h["Content-Length"] = length
        else:
            h["Content-Length"] = str(len(data))
        return self.sd.upload(h, FakeRFile(data, cut))

    def _wait(self, job_id, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            st = self.sd.state(job_id, 0)
            if st["status"] != "running":
                return st
            time.sleep(0.05)
        self.fail("job did not finish in %ss" % timeout)

    def _start(self, **kw):
        body = {"staged": "m.pt", "mode": "onnx"}
        body.update(kw)
        return self.sd.start_convert(body)


class TestPages(SettingsBase):
    def test_settings_nav_and_page(self):
        links = dict(pages.LINKS)
        self.assertEqual(links.get("设置"), "/settings")
        h = pages.page("/settings")
        self.assertIsNotNone(h)
        for title in ("远程编译机", "导入模型", "任务进度与日志", "当前模型"):
            self.assertIn(title, h)
        with open(os.path.join(REAL_ROOT, "tools", "vision_tool.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('<a href="/settings">设置</a>', src)


class TestUpload(SettingsBase):
    def test_rejects_non_pt(self):
        with self.assertRaises(S.SettingsError) as cm:
            self._upload("model.onnx", b"PK\x03\x04x")
        self.assertEqual(cm.exception.code, 400)

    def test_rejects_oversize(self):
        S.MAX_UPLOAD = 10
        with self.assertRaises(S.SettingsError) as cm:
            self._upload("m.pt", b"PK\x03\x04x", length=11)
        self.assertEqual(cm.exception.code, 413)

    def test_sanitizes_traversal_and_keeps_models_untouched(self):
        before = sorted(os.listdir(S.MODELS_DIR))
        r = self._upload("../evil.pt", b"PK\x03\x04hello")
        self.assertTrue(r["ok"])
        self.assertTrue(r["name"].startswith("evil_"))
        self.assertNotIn("..", r["name"])
        self.assertEqual(before, sorted(os.listdir(S.MODELS_DIR)))
        self.assertTrue(os.path.isfile(os.path.join(S.STAGE_DIR, r["name"])))

    def test_rejects_bad_header_without_part(self):
        with self.assertRaises(S.SettingsError) as cm:
            self._upload("m.pt", b"XXXXnot-a-pt")
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual([n for n in os.listdir(S.STAGE_DIR) if n.endswith(".part")], [])

    def test_missing_length_is_411(self):
        h = FakeHeaders()
        h["X-Filename"] = "m.pt"
        with self.assertRaises(S.SettingsError) as cm:
            self.sd.upload(h, FakeRFile(b"PK\x03\x04x"))
        self.assertEqual(cm.exception.code, 411)

    def test_interrupted_upload_leaves_no_part(self):
        with self.assertRaises(S.SettingsError) as cm:
            self._upload("m.pt", b"PK\x03\x04abcdef", length=10, cut=6)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual([n for n in os.listdir(S.STAGE_DIR) if n.endswith(".part")], [])


class TestWriteLock(SettingsBase):
    def test_competition_lock_blocks_all_writes(self):
        with open(S.COMPETITION_LOCK, "w") as f:
            f.write(str(os.getpid()))
        self._stage()
        calls = [
            lambda: self._upload("m.pt", b"PK\x03\x04x"),
            lambda: self.sd.save_remote({"remote": "a@b"}),
            lambda: self.sd.make_key(),
            lambda: self.sd.delete_staged({"name": "m.pt"}),
            lambda: self._start(),
            lambda: self.sd.cancel(""),
            lambda: self.sd.install(),
        ]
        for fn in calls:
            with self.assertRaises(S.SettingsError) as cm:
                fn()
            self.assertEqual(cm.exception.code, 409, fn)

    def test_second_job_is_rejected(self):
        self._stage()
        self._script("import time\ntime.sleep(30)\n")
        r = self._start()
        self.assertTrue(r["ok"])
        with self.assertRaises(S.SettingsError) as cm:
            self._start()
        self.assertEqual(cm.exception.code, 409)
        self.assertIn(r["job_id"], str(cm.exception))
        self.sd.cancel(r["job_id"])
        st = self._wait(r["job_id"])
        self.assertEqual(st["status"], "cancelled")


class TestOptions(SettingsBase):
    def test_unknown_option(self):
        self._stage()
        with self.assertRaises(S.SettingsError) as cm:
            self._start(bogus=1)
        self.assertEqual(cm.exception.code, 400)

    def test_bad_cal_type(self):
        self._stage()
        with self.assertRaises(S.SettingsError) as cm:
            self._start(cal_type="nope")
        self.assertEqual(cm.exception.code, 400)

    def test_calib_outside_root(self):
        self._stage()
        with self.assertRaises(S.SettingsError) as cm:
            self._start(calib="../outside")
        self.assertEqual(cm.exception.code, 400)

    def test_calib_missing(self):
        self._stage()
        with self.assertRaises(S.SettingsError) as cm:
            self._start(calib="no/such/dir")
        self.assertEqual(cm.exception.code, 400)


class TestConclusions(SettingsBase):
    def test_exit_0_done(self):
        self._stage()
        self._script(
            "import sys\n"
            "print('\\x1b[1;36m[9/9] 完成\\x1b[0m')\n"
            "print('  -> vision/models/new.onnx')\n"
            "print('  旧模型移到 models/old/: best_old.bin')\n"
            "sys.exit(0)\n")
        st = self._wait(self._start()["job_id"])
        self.assertEqual(st["status"], "done")
        c = st["conclusion"]
        self.assertEqual(c["kind"], "done")
        self.assertIn("vision/models/new.onnx", c["deployed"])
        self.assertIn("best_old.bin", c["archived"])
        self.assertEqual(st["progress"]["step"], 9)
        self.assertEqual(st["progress"]["total"], 9)

    def test_exit_3_gate_failed(self):
        self._stage()
        self._script(
            "import sys\n"
            "print('\\x1b[1;36m[8/9] 判定\\x1b[0m')\n"
            "print('  余弦相似度 0.9500 < 0.99')\n"
            "print('门禁不通过, 本次不部署 (vision/models 下文件未改动)')\n"
            "sys.exit(3)\n")
        st = self._wait(self._start()["job_id"])
        self.assertEqual(st["status"], "gate_failed")
        self.assertEqual(st["conclusion"]["kind"], "gate_failed")
        self.assertTrue(any("余弦" in l for l in st["conclusion"]["lines"]))
        self.assertNotIn("\x1b", st["log"])

    def test_exit_1_failed(self):
        self._stage()
        self._script("import sys\nprint('boom')\nsys.exit(1)\n")
        st = self._wait(self._start()["job_id"])
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["conclusion"]["kind"], "failed")
        self.assertTrue(any("boom" in l for l in st["conclusion"]["lines"]))

    def test_progress_ansi(self):
        p = S.parse_progress("\x1b[1;36m[3/9] 同步类别\x1b[0m")
        self.assertEqual((p["step"], p["total"], p["percent"], p["text"]),
                         (3, 9, 33, "同步类别"))


class TestConfigSave(SettingsBase):
    def test_preserves_comment_and_extra_keys(self):
        r = self.sd.save_remote({"remote": "a@b", "ssh_port": 2222})
        self.assertTrue(r["ok"])
        with open(S.CONVERT_CFG, encoding="utf-8") as f:
            raw = json.load(f)
        self.assertEqual(raw["_说明"], ["keep"])
        self.assertEqual(raw["_门禁说明"], ["keep2"])
        self.assertEqual(raw["hard_cases_dir"], "dataset/hard_cases")
        self.assertEqual(raw["regression_dir"], "records/regress")
        self.assertEqual(raw["remote"], "a@b")
        self.assertEqual(raw["ssh_port"], 2222)

    def test_env_override_not_written(self):
        old = os.environ.get("IS_COMPILE_HOST")
        os.environ["IS_COMPILE_HOST"] = "env@host"
        try:
            self.sd.save_remote({"remote": "file@host"})
            with open(S.CONVERT_CFG, encoding="utf-8") as f:
                raw = json.load(f)
            self.assertEqual(raw["remote"], "file@host")
            self.assertEqual(self.sd.remote_info()["env_override"], "env@host")
        finally:
            if old is None:
                os.environ.pop("IS_COMPILE_HOST", None)
            else:
                os.environ["IS_COMPILE_HOST"] = old


class TestRecovery(SettingsBase):
    def test_stale_running_job_becomes_failed(self):
        jid = "stale_job"
        meta = {"job_id": jid, "kind": "convert", "pid": 99999999, "argv": [],
                "staged_file": None, "started_at": "x", "started_ts": time.time(),
                "status": "running", "exit_code": None}
        with open(os.path.join(S.JOBS_DIR, jid + ".json"), "w", encoding="utf-8") as f:
            json.dump(meta, f)
        with open(os.path.join(S.JOBS_DIR, jid + ".log"), "w", encoding="utf-8") as f:
            f.write("old log\n")
        sd2 = S.SettingsDebug()
        st = sd2.state(jid, 0)
        self.assertEqual(st["status"], "failed")
        self.assertEqual(st["exit_code"], None)
        self._stage()
        sd2._command = self._script("import sys\nsys.exit(0)\n")
        r = sd2.start_convert({"staged": "m.pt", "mode": "onnx"})
        self.assertTrue(r["ok"])
        self._wait(r["job_id"])


class TestSshBatchMode(unittest.TestCase):
    def _load(self):
        path = os.path.join(REAL_ROOT, "tools", "convert_model.py")
        spec = importlib.util.spec_from_file_location("settings_test_convert_model", path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_batch_mode_only_when_env_set(self):
        cm = self._load()
        cfg = {"remote": "u@h", "ssh_port": 22, "remote_type": "windows", "wsl_distro": ""}
        old = os.environ.get("IS_SSH_BATCH")
        try:
            os.environ.pop("IS_SSH_BATCH", None)
            self.assertNotIn("BatchMode=yes", cm._ssh_base(cfg))
            os.environ["IS_SSH_BATCH"] = "1"
            self.assertIn("BatchMode=yes", cm._ssh_base(cfg))
        finally:
            if old is None:
                os.environ.pop("IS_SSH_BATCH", None)
            else:
                os.environ["IS_SSH_BATCH"] = old


if __name__ == "__main__":
    unittest.main()
