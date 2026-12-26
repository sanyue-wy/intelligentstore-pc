# -*- coding: utf-8 -*-
"""网页接口自动化测试: 口令、静态资源、页面渲染、通讯 mock、流程后端、执行页 HTTP。"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from webui import base, pages            # noqa: E402
from webui.comm_debug import CommDebug   # noqa: E402
from webui.flow_debug import FlowDebug   # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _get(url):
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, r.read()


def _post(url):
    req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=8) as r:
        return r.status, r.read()


class FakeTarget:
    def __init__(self, i, u, v, conf):
        self.id = i
        self.u_pixel = u
        self.v_pixel = v
        self.confidence = conf
        self.bbox = (u - 10, v - 10, u + 10, v + 10)
        self.hits = 3
        self.label = "red"
        self.color = "red"
        self.x_mm = 100 + i * 10
        self.y_mm = 50


class FakeSvc:
    def scan(self):
        return [FakeTarget(1, 100, 100, 0.8), FakeTarget(2, 300, 200, 0.7)], {"n": 2}


class StubApp:
    def state_dict(self):
        return {"state": "standby", "elapsed_s": 0.0, "total_done": 0, "items": [], "events": [],
                "precheck": [], "precheck_ok": True, "precheck_summary": "ok", "slots": {},
                "warnings": [], "screen_seq": 0, "scan_n": 0, "hint": ""}

    def frame_jpeg(self):
        return b"\xff\xd8\xff\xd9"

    def screen_png(self):
        return b"\x89PNG\r\n\x1a\n"

    def request(self, a):
        return True, "ok:" + a


class WebuiTest(unittest.TestCase):
    def test_static(self):
        self.assertIsNotNone(base.read_static("app.css"))
        self.assertIsNotNone(base.read_static("common.js"))
        js = base.read_static("screen_grid.js")
        self.assertIsNotNone(js)
        js_text = js.decode("utf-8")
        for tok in ("ISScreenGrid", "imgErr", "window.ISScreenGrid&&window.ISScreenGrid.imgErr(this)"):
            self.assertIn(tok, js_text)
        self.assertNotIn('onerror="imgErr(this)"', js_text)
        self.assertIn("text/css", base.guess_type("app.css"))
        self.assertIsNone(base.read_static("../base.py"))

    def test_pages(self):
        for p in ("/comm", "/flow", "/run"):
            h = pages.page(p)
            self.assertIn("智能分拣调试台", h)
            self.assertIn("/static/app.css", h)
        h = pages.page("/run")
        for marker in ("自检", "本轮分拣", "流程 / 错误", "大屏预览", "当前目标",
                       "刷新重新开始", "复制全部日志", "仅复制错误 / 告警", "暂停日志刷新",
                       'id="scrGrid"', 'id="bestop"', "正式比赛 · ./is.sh web --arm"):
            self.assertIn(marker, h)
        self.assertIn('href="/screen"', h)
        self.assertNotIn('id="scr"', h)
        self.assertNotIn("/screen.png", h)
        self.assertNotIn("screen_seq", h)
        self.assertIn("/static/screen_grid.js", h)
        self.assertNotIn("function renderScreen", h)
        self.assertIn("分拣大屏（与装置屏一致）", h)
        for other in ("/comm", "/flow", "/settings"):
            oh = pages.page(other)
            self.assertIn("调试模式 · 非比赛", oh)
            self.assertNotIn("正式比赛 · ./is.sh web --arm", oh)
        self.assertIsNone(pages.page("/nope"))

    def test_screen_preview_uses_physical_state(self):
        from PIL import Image
        from webui import screen as sm
        calls = []

        def fake_render(seq, name, total, image_path, stage, W=800, H=480):
            calls.append((seq, name, total, image_path, stage))
            return Image.new("RGB", (8, 8), (1, 2, 3))

        sm._CACHE.update({"key": None, "png": b""})
        st = {"ok": True, "seq": 3, "name": "红色半球", "total": 5, "stage": "分拣中",
              "ts": 100.0, "has_image": False}
        first = sm.render_preview(st, "", renderer=fake_render)
        second = sm.render_preview(dict(st), "", renderer=fake_render)
        self.assertEqual(first, second)
        self.assertEqual(calls, [(3, "红色半球", 5, "", "分拣中")])
        changed = dict(st, ts=101.0, name="全部完成", stage="已完成")
        self.assertNotEqual(sm.screen_signature(st, ""), sm.screen_signature(changed, ""))
        sm.render_preview(changed, "", renderer=fake_render)
        self.assertEqual(len(calls), 2)
        self.assertEqual(sm.resolve_image_path(st, "/tmp/nope.jpg"), "")
        with tempfile.TemporaryDirectory() as d:
            old = os.path.join(d, "old.jpg")
            new = os.path.join(d, "new.jpg")
            with open(old, "wb") as fh:
                fh.write(b"old")
            time.sleep(0.02)
            with open(new, "wb") as fh:
                fh.write(b"newer")
            orig = sm.X5_IMAGE_FILE
            try:
                sm.X5_IMAGE_FILE = old
                self.assertEqual(sm.resolve_image_path(dict(st, has_image=True), new), new)
            finally:
                sm.X5_IMAGE_FILE = orig

    def test_comm_mock(self):
        c = CommDebug()
        r = c.connect_mock()
        self.assertTrue(r["ok"], r)
        s = c.snapshot()
        self.assertTrue(s["available"])
        self.assertTrue(s["connected"])
        d = c.send({"cmd": "clear"})
        self.assertIn("ok", d)
        self.assertIsInstance(c.list_ports(), list)
        self.assertTrue(c.disconnect()["ok"])

    def test_comm_log_limit_clear_export(self):
        c = CommDebug(client=None)
        self.assertEqual(c.max_logs, 400)
        self.assertEqual(c.snapshot()["max_logs"], 400)

        # 默认上限 400: 写 500 条后保留 400 条
        for i in range(1, 501):
            c._log("ev", f"init-{i}")
        snap = c.snapshot()
        self.assertEqual(snap["log_count"], 400)
        self.assertEqual(len(snap["logs"]), 400)

        # 调到 1000 后再写 1200 条: 已保存 1000 条, snapshot 只带最近 400 条, export_logs 输出全部 1000 行
        r = c.set_log_limit({"max_logs": 1000})
        self.assertEqual(r, {"ok": True, "max_logs": 1000, "count": 400})
        c.clear_logs()
        for i in range(1, 1201):
            c._log("tx" if i % 2 else "rx", f"msg-{i}")
        snap = c.snapshot()
        self.assertEqual(snap["log_count"], 1000)
        self.assertEqual(len(snap["logs"]), 400)
        self.assertEqual(snap["max_logs"], 1000)
        exported = c.export_logs()
        self.assertTrue(exported.endswith("\n"))
        lines = exported.splitlines()
        self.assertEqual(len(lines), 1000)
        self.assertRegex(lines[0], r"^\d{2}:\d{2}:\d{2}\.\d{3} (TX|RX|·) msg-201$")
        self.assertTrue(lines[-1].endswith("msg-1200"))

        # 调到 100: 立刻裁剪成最新 100 条, 首条为第 1101 条
        r = c.set_log_limit({"max_logs": 100})
        self.assertEqual(r, {"ok": True, "max_logs": 100, "count": 100})
        snap = c.snapshot()
        self.assertEqual(snap["log_count"], 100)
        self.assertEqual(len(snap["logs"]), 100)
        self.assertEqual(snap["logs"][0]["text"], "msg-1101")
        self.assertEqual(snap["logs"][-1]["text"], "msg-1200")

        # 非法值均拒绝, max_logs 不变
        for bad in (
            {"max_logs": 10},
            {"max_logs": 99999},
            {"max_logs": "600"},
            {"max_logs": 600.5},
            {"max_logs": True},
            {},
        ):
            with self.subTest(body=bad):
                res = c.set_log_limit(bad)
                self.assertFalse(res["ok"])
                self.assertEqual(c.max_logs, 100)

        # 清空: 条数归 0, log_seq +1, export_logs 为空串; 再写 1 条继续递增
        seq_before = c.snapshot()["log_seq"]
        self.assertEqual(c.clear_logs(), {"ok": True, "count": 0})
        snap = c.snapshot()
        self.assertEqual(snap["log_count"], 0)
        self.assertEqual(snap["logs"], [])
        self.assertEqual(snap["log_seq"], seq_before + 1)
        self.assertEqual(c.export_logs(), "")
        c._log("ev", "after-clear")
        self.assertEqual(c.snapshot()["log_seq"], seq_before + 2)

    def test_flow_scan_plan(self):
        svc = FakeSvc()
        c = CommDebug()
        c.connect_mock()
        fd = FlowDebug(svc, client=c.client,
                       target_to_dict=lambda t: {"id": t.id, "label": t.label, "conf": t.confidence,
                                                 "u": t.u_pixel, "v": t.v_pixel,
                                                 "x_mm": t.x_mm, "y_mm": t.y_mm})
        r = fd.scan()
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["targets"]), 2)
        r = fd.plan()
        self.assertTrue(r["ok"])
        self.assertIsNotNone(r["chosen"])
        s = fd.snapshot()
        self.assertTrue(s["connected"])
        self.assertTrue(s["targets"])
        fd.reset()
        self.assertEqual(fd.snapshot()["targets"], [])
        c.disconnect()

    def test_flow_plan_reports_pending_reason(self):
        svc = FakeSvc()
        fd = FlowDebug(svc, target_to_dict=lambda t: {"label": t.label})
        r = fd.scan()
        self.assertEqual(r["stat"], {"n": 2})
        for t in fd.targets:
            t.auto_pick_allowed = False
            t.auto_pick_reason = "tray_observation_unreliable"
        r = fd.plan()
        self.assertFalse(r["ok"])
        self.assertIn("tray_observation_unreliable", r["reason"])

    def test_full_run_exposes_competition_state_fields(self):
        target = SimpleNamespace(
            id=1, label="red", color="red", category="cube|red|", confidence=0.9,
            x_mm=10.0, y_mm=20.0, u_pixel=1.0, v_pixel=2.0,
            auto_pick_allowed=True, auto_pick_reason="",
        )
        svc = SimpleNamespace(
            scan=lambda: ([target], {"n": 1}),
            validate_auto_pick=lambda _target: (True, ""),
            calibrator=SimpleNamespace(config_path=None),
            begin_preview_hold=lambda: None,
            end_preview_hold=lambda: None,
        )
        client = SimpleNamespace(is_mock=False, is_connected=True, motion_calib_path=None)
        fd = FlowDebug(svc, client=client, target_to_dict=lambda t: {"label": t.label})
        fd.planner = SimpleNamespace(
            pick_next=lambda _targets: target,
            assess=lambda _target, _targets: None,
            slot_for=lambda _target: 0,
            mark_done=lambda _target: None,
            slots_summary=lambda: {"1": {"label": "red", "count": 1}},
            warnings=[],
        )
        result = SimpleNamespace(success=True, fatal=False, grip_fail=False, slot_fail=False,
                                 elapsed_s=1.5, message="ok")
        fd._controller = SimpleNamespace(sort_one=lambda *args, **kwargs: result)
        self.assertTrue(fd.start_full({"max_items": 1})["ok"])
        fd._run_thread.join(timeout=5)
        self.assertFalse(fd.running())
        s = fd.snapshot()
        self.assertEqual(s["state"], "finished")
        self.assertEqual(s["total_done"], 1)
        self.assertEqual(len(s["items"]), 1)
        item = s["items"][0]
        self.assertEqual(item["seq"], 1)
        self.assertEqual(item["label"], "red")
        self.assertEqual(item["slot"], 1)
        self.assertEqual(item["result"], "ok")
        self.assertIsInstance(s["elapsed_s"], float)
        self.assertTrue(s["precheck"])
        self.assertIn("precheck_summary", s)
        self.assertIn("events", s)
        self.assertTrue(all("level" in e for e in s["events"]))
        fd.reset()
        s = fd.snapshot()
        self.assertEqual(s["state"], "standby")
        self.assertEqual(s["total_done"], 0)
        self.assertEqual(s["items"], [])
        self.assertEqual(s["events"][-1]["msg"], "已重置")

    def test_flow_pushes_physical_screen(self):
        target = SimpleNamespace(
            id=1, label="红色半球", color="红色", category="hemisphere|red|", confidence=0.9,
            x_mm=10.0, y_mm=20.0, u_pixel=1.0, v_pixel=2.0, bbox=(0, 0, 10, 10),
            auto_pick_allowed=True, auto_pick_reason="",
        )
        svc = SimpleNamespace(
            scan=lambda: ([target], {"n": 1}),
            validate_auto_pick=lambda _target: (True, ""),
            calibrator=SimpleNamespace(config_path=None),
            begin_preview_hold=lambda: None,
            end_preview_hold=lambda: None,
        )
        client = SimpleNamespace(is_mock=False, is_connected=True, motion_calib_path=None)
        pushes = []

        class FakeScreen:
            def show(self, **kw):
                pushes.append(kw)

            def flush(self, timeout=1.0):
                return True

        fd = FlowDebug(svc, client=client, target_to_dict=lambda t: {"label": t.label},
                       screen_client=FakeScreen())
        fd.planner = SimpleNamespace(
            pick_next=lambda _targets: target,
            assess=lambda _target, _targets: None,
            slot_for=lambda _target: 0,
            mark_done=lambda _target: None,
            slots_summary=lambda: {"1": {"label": "红色半球", "count": 1}},
            warnings=[],
        )
        result = SimpleNamespace(success=True, fatal=False, grip_fail=False, slot_fail=False,
                                 elapsed_s=1.5, message="ok")
        fd._controller = SimpleNamespace(sort_one=lambda *args, **kwargs: result)
        self.assertTrue(fd.start_full({"max_items": 1})["ok"])
        fd._run_thread.join(timeout=5)
        names = [(p["seq"], p["name"], p["total"], p["stage"]) for p in pushes]
        self.assertEqual(names[0], (0, "开始分拣", 0, "分拣中"))
        self.assertEqual(names[1][:3], (1, "红色半球", 1))
        self.assertEqual(names[-1], (1, "全部完成", 1, "已完成"))

    def _make_flow_env(self, labels=("红色半球", "蓝色正方体", "绿色圆柱"), allow_mock=True,
                       controller_timeout=12.0, connected=True, sort_fn=None):
        seq = {"i": 0}

        def make_target(idx):
            lbl = labels[idx % len(labels)]
            return SimpleNamespace(
                id=idx + 1, label=lbl, color=lbl[:2], shape=lbl[2:], info="",
                category=f"{lbl}|{lbl}|", confidence=0.92,
                x_mm=10.0 + idx * 5, y_mm=20.0, u_pixel=100.0 + idx * 80, v_pixel=100.0,
                bbox=(idx * 80, 60, idx * 80 + 40, 120), hits=3,
                auto_pick_allowed=True, auto_pick_reason="",
            )

        def scan():
            return [make_target(seq["i"])], {"n": 1}

        svc = SimpleNamespace(
            scan=scan,
            validate_auto_pick=lambda _target: (True, ""),
            calibrator=SimpleNamespace(config_path=None),
            begin_preview_hold=lambda: None,
            end_preview_hold=lambda: None,
        )
        calls = []

        def connect_mock():
            calls.append("connect_mock")
            client.is_connected = True
            client.is_mock = True
            return True

        client = SimpleNamespace(
            is_mock=False, is_connected=connected, motion_calib_path=None,
            connect_mock=connect_mock,
        )
        fd = FlowDebug(svc, client=client, target_to_dict=lambda t: {"label": t.label},
                       controller_timeout=controller_timeout, allow_mock=allow_mock)
        ok_res = SimpleNamespace(success=True, fatal=False, grip_fail=False, slot_fail=False,
                                 elapsed_s=0.1, message="ok")
        def _wrapped_sort(*a, **kw):
            if sort_fn is not None:
                res = sort_fn(*a, **kw)
            else:
                res = ok_res
            seq["i"] += 1
            return res

        fd._controller = SimpleNamespace(sort_one=_wrapped_sort)
        return fd, client, calls

    def test_restart_full_resets_state_and_keeps_client(self):
        fd, client, _ = self._make_flow_env()
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        with tempfile.TemporaryDirectory() as d:
            img_path = os.path.join(d, "shot.jpg")
            with open(img_path, "wb") as fh:
                fh.write(b"\xff\xd8\xff\xd9")
            fd._save_shot = lambda _target, _idx: img_path
            self.assertTrue(fd.start_full({"max_items": 2})["ok"])
            fd._run_thread.join(timeout=5)
            self.assertEqual(fd.total_done, 2)
            self.assertTrue(fd.planner.slots_summary())
            self.assertTrue(fd.slot_images)
            old_run_id = fd._run_id
            old_client = fd.client
            gate = threading.Event()
            entered = threading.Event()

            def hold_precheck():
                entered.set()
                gate.wait(timeout=2)
                return {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}

            fd.refresh_precheck = hold_precheck
            r = fd.restart_full({"max_items": 1})
            self.assertTrue(r["ok"], r)
            self.assertTrue(entered.wait(timeout=2))
            try:
                s = fd.snapshot()
                self.assertEqual(fd._run_id, old_run_id + 1)
                self.assertEqual(s["run_id"], old_run_id + 1)
                self.assertIs(fd.client, old_client)
                self.assertTrue(fd.client.is_connected)
                self.assertEqual(fd.planner.slots_summary(), {})
                self.assertEqual(fd.items, [])
                self.assertEqual(fd.total_done, 0)
                self.assertEqual(fd.slot_images, {})
                msgs = [e["msg"] for e in s["events"]]
                self.assertTrue(msgs[0].startswith("已执行刷新重新开始"), msgs)
                self.assertTrue(any(m.startswith("===== 开始完整流程") for m in msgs), msgs)
                self.assertEqual(len([m for m in msgs if "开始完整流程" in m]), 1, msgs)
                self.assertFalse(any("结果:" in m for m in msgs), msgs)
            finally:
                gate.set()
                fd._run_thread.join(timeout=5)

    def test_restart_full_waits_for_old_thread_single_flow_thread(self):
        release_old = threading.Event()
        old_entered = threading.Event()
        new_started = threading.Event()
        run_count = {"n": 0}
        max_alive = {"n": 0}
        stop_monitor = threading.Event()

        def monitor():
            while not stop_monitor.is_set():
                alive = sum(1 for t in threading.enumerate() if t.name == "FlowFull" and t.is_alive())
                if alive > max_alive["n"]:
                    max_alive["n"] = alive
                time.sleep(0.005)

        def sort_fn(*a, **kw):
            run_count["n"] += 1
            if run_count["n"] == 1:
                old_entered.set()
                release_old.wait(timeout=3)
            else:
                new_started.set()
            return SimpleNamespace(success=True, fatal=False, grip_fail=False,
                                   slot_fail=False, elapsed_s=0.05, message="ok")

        fd, _, _ = self._make_flow_env(sort_fn=sort_fn)
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        mon = threading.Thread(target=monitor, daemon=True)
        mon.start()
        try:
            self.assertTrue(fd.start_full({"max_items": 2})["ok"])
            self.assertTrue(old_entered.wait(timeout=2))
            old_thread = fd._run_thread
            res_holder = {}

            def do_restart():
                res_holder["r"] = fd.restart_full({"max_items": 1})

            rt = threading.Thread(target=do_restart)
            rt.start()
            time.sleep(0.08)
            self.assertFalse(new_started.is_set())
            release_old.set()
            rt.join(timeout=5)
            self.assertTrue(res_holder["r"]["ok"], res_holder)
            self.assertFalse(old_thread.is_alive())
            fd._run_thread.join(timeout=5)
            self.assertTrue(new_started.is_set())
            self.assertLessEqual(max_alive["n"], 1)
        finally:
            release_old.set()
            stop_monitor.set()
            mon.join(timeout=2)

    def test_restart_full_timeout_keeps_state(self):
        release = threading.Event()
        entered = threading.Event()

        def blocked_sort(*a, **kw):
            entered.set()
            release.wait(timeout=5)
            return SimpleNamespace(success=True, fatal=False, grip_fail=False,
                                   slot_fail=False, elapsed_s=0.1, message="ok")

        fd, _, _ = self._make_flow_env(controller_timeout=0.05, sort_fn=blocked_sort)
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        fd.total_done = 2
        fd.items = [{"seq": 1, "label": "red", "slot": 1, "result": "ok"}]
        self.assertTrue(fd.start_full({"max_items": 1})["ok"])
        self.assertTrue(entered.wait(timeout=2))
        try:
            fd.controller_timeout = 0.05
            t_orig = fd._run_thread
            orig_join = t_orig.join

            def short_join(timeout=None):
                return orig_join(timeout=0.05)

            t_orig.join = short_join
            r = fd.restart_full({"max_items": 1})
            t_orig.join = orig_join
            self.assertFalse(r["ok"])
            self.assertIn("尚未结束", r["error"])
            self.assertEqual(fd.total_done, 2)
            self.assertEqual(len(fd.items), 1)
        finally:
            t_orig.join = orig_join
            release.set()
            fd._run_thread.join(timeout=5)

    def test_concurrent_restart_and_start_locks(self):
        release = threading.Event()
        entered = threading.Event()

        def slow_sort(*a, **kw):
            entered.set()
            release.wait(timeout=1.5)
            return SimpleNamespace(success=True, fatal=False, grip_fail=False,
                                   slot_fail=False, elapsed_s=0.05, message="ok")

        fd, _, _ = self._make_flow_env(sort_fn=slow_sort)
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        barrier = threading.Barrier(2)
        results = []
        lock = threading.Lock()

        def call_start():
            barrier.wait()
            r = fd.start_full({"max_items": 1})
            with lock:
                results.append(r)

        t1 = threading.Thread(target=call_start)
        t2 = threading.Thread(target=call_start)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(sum(1 for r in results if r.get("ok")), 1, results)
        self.assertEqual(sum(1 for t in threading.enumerate() if t.name == "FlowFull" and t.is_alive()), 1)
        release.set()
        fd._run_thread.join(timeout=5)

        release2 = threading.Event()
        entered2 = threading.Event()
        fd._controller.sort_one = lambda *a, **kw: (entered2.set(), release2.wait(timeout=0.3),
                                                    SimpleNamespace(success=True, fatal=False,
                                                                    grip_fail=False, slot_fail=False,
                                                                    elapsed_s=0.05, message="ok"))[2]
        self.assertTrue(fd.start_full({"max_items": 1})["ok"])
        self.assertTrue(entered2.wait(timeout=2))
        barrier2 = threading.Barrier(2)
        r_results = []

        def call_restart():
            barrier2.wait()
            r = fd.restart_full({"max_items": 1})
            with lock:
                r_results.append(r)

        rt1 = threading.Thread(target=call_restart)
        rt2 = threading.Thread(target=call_restart)
        rt1.start()
        rt2.start()
        time.sleep(0.05)
        release2.set()
        rt1.join(timeout=5)
        rt2.join(timeout=5)
        oks = [r for r in r_results if r.get("ok")]
        fails = [r for r in r_results if not r.get("ok")]
        self.assertEqual(len(oks), 1, r_results)
        self.assertEqual(len(fails), 1, r_results)
        self.assertTrue("请勿重复点击" in fails[0]["error"] or "已在运行" in fails[0]["error"], fails[0])
        fd._run_thread.join(timeout=5)

    def test_start_full_resumes_and_restart_or_reset_clears(self):
        def paced_sort(*a, **kw):
            time.sleep(0.08)
            return SimpleNamespace(success=True, fatal=False, grip_fail=False,
                                   slot_fail=False, elapsed_s=0.08, message="ok")

        fd, _, _ = self._make_flow_env(sort_fn=paced_sort)
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        with tempfile.TemporaryDirectory() as d:
            img1 = os.path.join(d, "g1.jpg")
            img2 = os.path.join(d, "g2.jpg")
            with open(img1, "wb") as fh:
                fh.write(b"img1")
            with open(img2, "wb") as fh:
                fh.write(b"img2")
            shots = [img1, img2, img1, img2]
            fd._save_shot = lambda _target, _idx: shots.pop(0) if shots else img1

            self.assertTrue(fd.start_full({"max_items": 2})["ok"])
            fd._run_thread.join(timeout=5)
            fd.stop_full()
            fd._run_thread.join(timeout=5)
            slots_before = fd.planner.slots_summary()
            items_before = len(fd.items)
            elapsed_before = fd.elapsed_s
            imgs_before = dict(fd.slot_images)
            self.assertEqual(fd.total_done, 2)
            self.assertEqual(fd.total_done, sum(v["count"] for v in slots_before.values()))
            self.assertGreater(elapsed_before, 0.0)
            self.assertTrue(imgs_before)

            # Pause right at resume start (before scan/slot_for) to assert exact inherited state
            item3_entered = threading.Event()
            item3_release = threading.Event()

            def gated_precheck():
                item3_entered.set()
                item3_release.wait(timeout=2)
                return {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}

            fd.refresh_precheck = gated_precheck
            self.assertTrue(fd.start_full({"max_items": 1})["ok"])
            self.assertTrue(item3_entered.wait(timeout=2))
            try:
                self.assertEqual(fd.planner.slots_summary(), slots_before)
                self.assertEqual(len(fd.items), items_before)
                self.assertEqual(fd.total_done, 2)
                self.assertEqual(fd.total_done, sum(v["count"] for v in fd.planner.slots_summary().values()))
                self.assertGreaterEqual(fd.snapshot()["elapsed_s"], elapsed_before)
                for k, v in imgs_before.items():
                    self.assertIn(k, fd.slot_images)
                    self.assertEqual(fd.slot_images[k]["ver"], v["ver"])
            finally:
                item3_release.set()
            fd._run_thread.join(timeout=5)
            self.assertEqual(fd.total_done, 3)
            self.assertEqual(fd.total_done, sum(v["count"] for v in fd.planner.slots_summary().values()))
            self.assertGreaterEqual(fd.elapsed_s, elapsed_before)
            self.assertTrue(any("继续完整流程" in e["msg"] for e in fd.events))

            # 6b: restart_full clears and sets running
            gate = threading.Event()
            entered = threading.Event()

            def hold_restart_precheck():
                entered.set()
                gate.wait(timeout=2)
                return {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}

            fd.refresh_precheck = hold_restart_precheck
            self.assertTrue(fd.restart_full({"max_items": 1})["ok"])
            self.assertTrue(entered.wait(timeout=2))
            self.assertEqual(fd.total_done, 0)
            self.assertEqual(fd.items, [])
            self.assertEqual(fd.planner.slots_summary(), {})
            self.assertEqual(fd.state, "running")
            gate.set()
            fd._run_thread.join(timeout=5)

            # 6b: reset clears and sets standby
            self.assertTrue(fd.reset()["ok"])
            self.assertEqual(fd.total_done, 0)
            self.assertEqual(fd.items, [])
            self.assertEqual(fd.planner.slots_summary(), {})
            self.assertEqual(fd.state, "standby")

    def test_official_no_mock_blocks_start_and_restart(self):
        fd, client, calls = self._make_flow_env(allow_mock=False, connected=False)
        self.assertFalse(fd.snapshot()["allow_mock"])
        r1 = fd.start_full({"max_items": 1})
        self.assertFalse(r1["ok"])
        self.assertIn("正式模式不使用 Mock", r1["error"])
        r2 = fd.restart_full({"max_items": 1})
        self.assertFalse(r2["ok"])
        self.assertIn("正式模式不使用 Mock", r2["error"])
        self.assertEqual(calls, [])
        self.assertFalse(client.is_connected)

    def test_slot_images_monotonic_and_error_guards(self):
        fd, _, _ = self._make_flow_env(labels=("红色半球", "蓝色正方体"))
        with tempfile.TemporaryDirectory() as d:
            p1 = os.path.join(d, "a.jpg")
            p2 = os.path.join(d, "b.jpg")
            with open(p1, "wb") as fh:
                fh.write(b"JPEG1")
            with open(p2, "wb") as fh:
                fh.write(b"JPEG2")
            shots = [p1, p2, p1]
            fd._save_shot = lambda _target, _idx: shots.pop(0)

            fd.scan()
            self.assertTrue(fd.exec_one({"strict": True})["ok"])
            s1 = fd.snapshot()["slot_images"]
            self.assertEqual(s1, {"1": 1})
            self.assertEqual(fd.get_slot_image(1), b"JPEG1")

            fd.scan()
            self.assertTrue(fd.exec_one({"strict": True})["ok"])
            s2 = fd.snapshot()["slot_images"]
            self.assertEqual(s2, {"1": 1, "2": 2})
            self.assertEqual(fd.get_slot_image(2), b"JPEG2")

            # slot_for exception must not record image
            def boom(_t):
                raise RuntimeError("planner boom")

            orig_slot_for = fd.planner.slot_for
            fd.planner.slot_for = boom
            fd.scan()
            self.assertTrue(fd.exec_one({"strict": True})["ok"])
            fd.planner.slot_for = orig_slot_for
            self.assertEqual(fd.snapshot()["slot_images"], {"1": 1, "2": 2})
            self.assertEqual(fd.get_slot_image(1), b"JPEG1")

            self.assertIsNone(fd.get_slot_image(0))
            self.assertIsNone(fd.get_slot_image(7))
            self.assertIsNone(fd.get_slot_image("1"))
            self.assertIsNone(fd.get_slot_image(True))

    RUN_TOKEN = "t" * 40

    @staticmethod
    def _http(method, url, body=None, headers=None):
        """返回 (status, headers, body)；4xx/5xx 不抛异常。"""
        import urllib.error
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method, headers=dict(headers or {}))
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def _start_run_page(self):
        from UI.run_page import RunPage
        port = free_port()
        rp = RunPage(StubApp(), port=port, host="127.0.0.1", token=self.RUN_TOKEN)
        self.assertTrue(rp.start())
        self.addCleanup(rp.stop)
        time.sleep(0.3)
        return "http://127.0.0.1:%d" % port

    def _login_cookie(self, base_url):
        st, hdr, b = self._http("POST", base_url + "/api/login", {"token": self.RUN_TOKEN})
        self.assertEqual(st, 200, b)
        set_cookie = hdr.get("Set-Cookie", "")
        self.assertIn("run_page_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        return set_cookie.split(";", 1)[0]

    def test_run_page_http(self):
        u = self._start_run_page()
        cookie = {"Cookie": self._login_cookie(u)}
        st, _, body = self._http("GET", u + "/", headers=cookie)
        self.assertEqual(st, 200)
        self.assertIn(b"<html", body)
        self.assertNotIn(b'id="login"', body)
        st, _, b = self._http("GET", u + "/api/state", headers=cookie)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(b)["state"], "standby")
        st, _, b = self._http("GET", u + "/screen", headers=cookie)
        self.assertEqual(st, 200)
        self.assertIn(b"screen.png", b)
        st, _, b = self._http("POST", u + "/api/start", {}, headers=cookie)
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(b)["ok"])
        st, _, b = self._http("GET", u + "/static/app.css", headers=cookie)
        self.assertEqual(st, 200)

    def test_run_page_requires_login(self):
        u = self._start_run_page()
        st, _, body = self._http("GET", u + "/")
        self.assertEqual(st, 200)
        self.assertIn(b'id="login"', body)
        for path in ("/api/state", "/screen", "/screen.png", "/static/app.css"):
            st, _, _ = self._http("GET", u + path)
            self.assertEqual(st, 401, path)
        st, _, _ = self._http("POST", u + "/api/start", {})
        self.assertEqual(st, 401)
        st, _, _ = self._http("GET", u + "/api/state",
                              headers={"Cookie": "run_page_session=9999999999.deadbeef"})
        self.assertEqual(st, 401)

    def test_run_page_rejects_wrong_token_and_cross_origin(self):
        u = self._start_run_page()
        st, hdr, _ = self._http("POST", u + "/api/login", {"token": "x" * 40})
        self.assertEqual(st, 401)
        self.assertFalse(hdr.get("Set-Cookie"))
        st, _, _ = self._http("POST", u + "/api/login", {"token": self.RUN_TOKEN},
                              headers={"Origin": "http://evil.example"})
        self.assertEqual(st, 403)
        cookie = self._login_cookie(u)
        st, _, _ = self._http("POST", u + "/api/start", {},
                              headers={"Cookie": cookie, "Origin": "http://evil.example"})
        self.assertEqual(st, 403)


    def test_flow_pushes_frame_when_supported(self):
        target = SimpleNamespace(
            id=1, label="红色半球", color="红色", category="hemisphere|red|", confidence=0.9,
            x_mm=10.0, y_mm=20.0, u_pixel=1.0, v_pixel=2.0, bbox=(0, 0, 10, 10),
            auto_pick_allowed=True, auto_pick_reason="",
        )
        svc = SimpleNamespace(
            scan=lambda: ([target], {"n": 1}),
            validate_auto_pick=lambda _target: (True, ""),
            calibrator=SimpleNamespace(config_path=None),
            begin_preview_hold=lambda: None,
            end_preview_hold=lambda: None,
        )
        client = SimpleNamespace(is_mock=False, is_connected=True, motion_calib_path=None)
        frames = []
        flushes = []

        class FakeFrameScreen:
            def show_frame(self, png, seq=0, name="", total=0, stage=""):
                frames.append((seq, name, total, stage, png))

            def flush(self, timeout=1.0):
                flushes.append(timeout)
                return True

        fd = FlowDebug(svc, client=client, target_to_dict=lambda t: {"label": t.label},
                       screen_client=FakeFrameScreen())
        self.assertIsNone(fd.last_frame_png)
        fd.planner = SimpleNamespace(
            pick_next=lambda _targets: target,
            assess=lambda _target, _targets: None,
            slot_for=lambda _target: 0,
            mark_done=lambda _target: None,
            slots_summary=lambda: {"1": {"label": "红色半球", "count": 1}},
            warnings=[],
        )
        result = SimpleNamespace(success=True, fatal=False, grip_fail=False, slot_fail=False,
                                 elapsed_s=1.5, message="ok")
        fd._controller = SimpleNamespace(sort_one=lambda *args, **kwargs: result)
        self.assertTrue(fd.start_full({"max_items": 1})["ok"])
        fd._run_thread.join(timeout=5)
        self.assertGreaterEqual(len(frames), 3)
        self.assertEqual(frames[0][:4], (0, "开始分拣", 0, "分拣中"))
        self.assertEqual(frames[1][:3], (1, "红色半球", 1))
        self.assertEqual(frames[-1][:4], (1, "全部完成", 1, "已完成"))
        for _seq, _name, _total, _stage, png in frames:
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(fd.last_frame_png, frames[-1][4])
        self.assertTrue(flushes)
        # reset() 立即写入待机 4×7 帧
        fd.reset()
        self.assertTrue(fd.last_frame_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(frames[-1][:4], (0, "等待开始", 0, "待机"))

    def test_screen_frame_png_priority_and_no_legacy_render(self):
        from unittest.mock import patch
        import UI.display_ui as dui
        from webui import screen as sm

        mem_png = b"\x89PNG\r\n\x1a\nMEM"
        is_png = b"\x89PNG\r\n\x1a\nIS"
        x5_png = b"\x89PNG\r\n\x1a\nX5"

        with tempfile.TemporaryDirectory() as d:
            p_is = os.path.join(d, "is_screen_frame.png")
            p_x5 = os.path.join(d, "x5_screen_frame.png")
            with patch.object(sm, "IS_FRAME_FILE", p_is), \
                 patch.object(sm, "X5_FRAME_FILE", p_x5), \
                 patch.object(dui, "render_screen", side_effect=AssertionError("must not call legacy")):
                # ① 进程内 last_frame_png
                with open(p_is, "wb") as fh:
                    fh.write(is_png)
                self.assertEqual(sm.screen_frame_png(SimpleNamespace(last_frame_png=mem_png),
                                                     state_fn=lambda: {"frame": True}), mem_png)
                # ② /tmp/is_screen_frame.png（mtime 10 分钟内）
                self.assertEqual(sm.screen_frame_png(SimpleNamespace(last_frame_png=None),
                                                     state_fn=lambda: {"frame": True}), is_png)
                # ② 过期 -> ③ /tmp/x5_screen_frame.png
                old_t = time.time() - 700
                os.utime(p_is, (old_t, old_t))
                with open(p_x5, "wb") as fh:
                    fh.write(x5_png)
                self.assertEqual(sm.screen_frame_png(None, state_fn=lambda: {"frame": True}), x5_png)
                # ③ frame=false -> ④ render_grid 空待机图
                fallback = sm.screen_frame_png(None, state_fn=lambda: {"frame": False})
                self.assertTrue(fallback.startswith(b"\x89PNG\r\n\x1a\n"))
                # ④ 无任何文件/服务不可达
                os.remove(p_x5)
                fallback2 = sm.screen_frame_png(None, state_fn=lambda: None)
                self.assertTrue(fallback2.startswith(b"\x89PNG\r\n\x1a\n"))


    def test_scan_snapshots_ring_and_clear(self):
        import numpy as np
        frame = np.zeros((24, 32, 3), dtype=np.uint8)
        svc = SimpleNamespace(
            scan=lambda: ([SimpleNamespace(
                target_id=1, label="红球", class_name="red_sphere", color="red", shape="sphere",
                info="", category="sphere|red|", confidence=0.9, u_pixel=16.0, v_pixel=12.0,
                x_mm=10.0, y_mm=20.0, bbox=(8, 4, 24, 20), hits=3,
                auto_pick_allowed=True, auto_pick_reason="",
            )], frame),
            get_last_scan_frames=lambda: {"ref": frame, "ann": frame, "infer": None, "time": 1.0},
            last_scan={"ok": True, "targets": 1},
            last_scan_det_rejects=[{"bbox": [1, 2, 10, 12], "reason": "bad_aspect",
                                    "class_name": "red_cube", "phase": "frame"}],
            last_scan_rejects=[{"u": 2.0, "v": 3.0, "x_mm": 999.0, "y_mm": 0.0,
                                "trigger": "robot", "reason": "out_of_range"}],
            detector=SimpleNamespace(roi_test="conservative", _live_tray_roi=np.array([[0, 0], [30, 0], [30, 20]]), roi=None),
            calibrator=SimpleNamespace(config_path=None),
            validate_auto_pick=lambda _t: (True, ""),
        )
        fd = FlowDebug(svc, target_to_dict=lambda t: {
            "id": t.target_id, "label": t.label, "class": t.class_name, "conf": t.confidence,
            "u": t.u_pixel, "v": t.v_pixel, "x_mm": t.x_mm, "y_mm": t.y_mm,
        })
        for _ in range(8):
            fd.scan()
        snaps = fd.snapshot()["scan_snapshots"]
        self.assertEqual(len(snaps), 6)
        self.assertEqual([s["id"] for s in snaps], [3, 4, 5, 6, 7, 8])
        self.assertEqual(fd.snapshot()["latest_scan_id"], 8)
        self.assertEqual(fd.snapshot()["targets_snap_id"], 8)
        self.assertEqual(snaps[-1]["width"], 32)
        self.assertEqual(snaps[-1]["height"], 24)
        self.assertEqual(snaps[-1]["targets"][0]["bbox"], [8.0, 4.0, 24.0, 20.0])

        fd.reset()
        s = fd.snapshot()
        self.assertEqual(s["scan_snapshots"], [])
        self.assertEqual(s["latest_scan_id"], 0)
        self.assertEqual(s["targets_snap_id"], 0)

        fd.scan()
        self.assertEqual(len(fd.snapshot()["scan_snapshots"]), 1)
        fd.client = SimpleNamespace(is_connected=True, is_mock=True)
        fd.refresh_precheck = lambda: {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        gate = threading.Event()
        entered = threading.Event()
        def hold():
            entered.set()
            gate.wait(timeout=2)
            return {"ok": True, "precheck": [], "precheck_ok": True, "precheck_summary": ""}
        fd.refresh_precheck = hold
        orig_scan = fd.scan
        def noop_scan():
            return {"ok": True, "targets": [], "stat": None}
        fd.scan = noop_scan
        try:
            self.assertTrue(fd.restart_full({"max_items": 1})["ok"])
            self.assertTrue(entered.wait(timeout=2))
            self.assertEqual(fd._scan_snaps, [])
            self.assertEqual(fd._targets_snap_id, 0)
        finally:
            gate.set()
            fd._run_thread.join(timeout=5)
            fd.scan = orig_scan

    def test_plan_updates_targets_snap_without_mutating_slot_of(self):
        t1 = SimpleNamespace(
            target_id=11, label="红球", class_name="red_sphere", color="red", shape="sphere",
            info="", category="sphere|red|", confidence=0.9, u_pixel=50.0, v_pixel=50.0,
            x_mm=10.0, y_mm=20.0, bbox=(40, 40, 60, 60), hits=3,
            auto_pick_allowed=True, auto_pick_reason="",
        )
        t2 = SimpleNamespace(
            target_id=22, label="蓝块", class_name="blue_cube", color="blue", shape="cube",
            info="", category="cube|blue|", confidence=0.95, u_pixel=90.0, v_pixel=50.0,
            x_mm=30.0, y_mm=20.0, bbox=(80, 40, 100, 60), hits=3,
            auto_pick_allowed=True, auto_pick_reason="",
        )
        batches = [[t1], [t2]]
        svc = SimpleNamespace(scan=lambda: (batches.pop(0), None), last_scan={})
        fd = FlowDebug(svc, target_to_dict=lambda t: {"id": t.target_id, "label": t.label})
        fd.scan()   # id=1 (targets=[t1])
        fd.scan()   # id=2 (targets=[t2])
        # 人为把 self.targets 与 _targets_snap_id 指回 #1，验证 plan() 不误写“最新”#2
        fd.targets = [t1]
        fd._targets_snap_id = 1
        fd.planner.slot_of = {"cube|blue|": 0}
        before = dict(fd.planner.slot_of)
        r = fd.plan()
        self.assertTrue(r["ok"])
        self.assertEqual(fd.planner.slot_of, before)
        snaps = {s["id"]: s for s in fd.snapshot()["scan_snapshots"]}
        self.assertEqual(snaps[1]["chosen_id"], 11)
        self.assertEqual(snaps[1]["planned_slot"], 2)
        self.assertFalse(snaps[1]["slot_assigned"])
        self.assertIsNone(snaps[2]["chosen_id"])

        # 已有类别则 slot_assigned=True
        fd.targets = [t2]
        fd._targets_snap_id = 2
        fd.plan()
        self.assertEqual(fd.planner.slot_of, before)
        snaps = {s["id"]: s for s in fd.snapshot()["scan_snapshots"]}
        self.assertEqual(snaps[2]["chosen_id"], 22)
        self.assertEqual(snaps[2]["planned_slot"], 1)
        self.assertTrue(snaps[2]["slot_assigned"])

    def test_exec_one_marks_done_on_final_rescanned_snapshot(self):
        # 场景 A: Mock 模式首次 exec_one 自动 scan()
        counter = {"n": 0}
        def make_t(tid):
            return SimpleNamespace(
                target_id=tid, label="红球", class_name="red_sphere", color="red", shape="sphere",
                info="", category="sphere|red|", confidence=0.9, u_pixel=10.0, v_pixel=20.0,
                x_mm=15.0, y_mm=25.0, bbox=(0, 10, 20, 30), hits=3,
                auto_pick_allowed=True, auto_pick_reason="",
            )
        def scan_mock():
            counter["n"] += 1
            return [make_t(100 + counter["n"])], None

        svc_m = SimpleNamespace(
            scan=scan_mock, last_scan={}, calibrator=SimpleNamespace(config_path=None),
            validate_auto_pick=lambda _t: (True, ""),
        )
        client_m = SimpleNamespace(is_mock=True, is_connected=True, motion_calib_path=None)
        fd_m = FlowDebug(svc_m, client=client_m, target_to_dict=lambda t: {"id": t.target_id, "label": t.label})
        fd_m._controller = SimpleNamespace(sort_one=lambda *a, **kw: SimpleNamespace(
            success=True, fatal=False, grip_fail=False, slot_fail=False, elapsed_s=0.1, message="ok",
        ))
        fd_m.scan()   # snap #1, tid=101; _virtual_gate is None -> exec_one 会再次自动 scan() -> snap #2, tid=102
        self.assertTrue(fd_m.exec_one()["ok"])
        snaps_m = {s["id"]: s for s in fd_m.snapshot()["scan_snapshots"]}
        self.assertEqual(snaps_m[1]["done_ids"], [])
        self.assertEqual(snaps_m[2]["done_ids"], [102])
        self.assertEqual(snaps_m[2]["chosen_id"], 102)
        self.assertEqual(snaps_m[2]["planned_slot"], 1)
        self.assertTrue(snaps_m[2]["slot_assigned"])

        # 场景 B: 真机 validate_auto_pick 首次返回 tray_authorization_expired 触发重扫
        r_count = {"scan": 0, "val": 0}
        def scan_real():
            r_count["scan"] += 1
            return [make_t(200 + r_count["scan"])], None
        def validate_real(_t):
            r_count["val"] += 1
            if r_count["val"] == 1:
                return False, "tray_authorization_expired"
            return True, ""

        svc_r = SimpleNamespace(
            scan=scan_real, last_scan={}, calibrator=SimpleNamespace(config_path=None),
            validate_auto_pick=validate_real,
        )
        client_r = SimpleNamespace(is_mock=False, is_connected=True, motion_calib_path=None)
        fd_r = FlowDebug(svc_r, client=client_r, target_to_dict=lambda t: {"id": t.target_id, "label": t.label})
        fd_r._controller = SimpleNamespace(sort_one=lambda *a, **kw: SimpleNamespace(
            success=True, fatal=False, grip_fail=False, slot_fail=False, elapsed_s=0.1, message="ok",
        ))
        fd_r.scan()   # snap #1
        self.assertTrue(fd_r.exec_one()["ok"])  # snap #2 (真机重扫) -> expired -> snap #3 (确认重扫)
        snaps_r = {s["id"]: s for s in fd_r.snapshot()["scan_snapshots"]}
        self.assertEqual(snaps_r[1]["done_ids"], [])
        self.assertEqual(snaps_r[2]["done_ids"], [])
        self.assertEqual(snaps_r[3]["done_ids"], [203])
        self.assertEqual(snaps_r[3]["chosen_id"], 203)
        self.assertEqual(snaps_r[3]["planned_slot"], 1)
        self.assertTrue(snaps_r[3]["slot_assigned"])

    def test_scan_snapshot_roi_mode_and_poly(self):
        import numpy as np
        live_poly = np.array([[10, 10], [90, 10], [90, 80], [10, 80]], dtype=float)
        expand_poly = np.array([[2, 2], [98, 2], [98, 90], [2, 90]], dtype=float)
        det = SimpleNamespace(roi_test="conservative", _live_tray_roi=live_poly, roi=expand_poly)
        svc = SimpleNamespace(scan=lambda: ([], None), last_scan={}, detector=det)
        fd = FlowDebug(svc)
        fd.scan()
        sn1 = fd.snapshot()["scan_snapshots"][-1]
        self.assertEqual(sn1["roi_mode"], "conservative")
        self.assertEqual(sn1["roi_poly"], live_poly.tolist())

        det.roi_test = "center_px"
        fd.scan()
        sn2 = fd.snapshot()["scan_snapshots"][-1]
        self.assertEqual(sn2["roi_mode"], "center_px")
        self.assertEqual(sn2["roi_poly"], expand_poly.tolist())

    def test_get_scan_image_and_snapshot_json_clean(self):
        try:
            import cv2  # noqa: F401
            has_cv2 = True
        except Exception:
            has_cv2 = False

        fd = FlowDebug(SimpleNamespace(scan=lambda: ([], None), last_scan={}))
        self.assertIsNone(fd.get_scan_image())
        self.assertIsNone(fd.get_scan_image(1, "invalid"))

        # 回退语义: annotated 缺图回退 raw
        with fd._lock:
            fd._scan_snaps.append({
                "id": 1, "time": "12:00:00", "width": 10, "height": 10,
                "ann_jpg": None, "raw_jpg": b"\xff\xd8RAW", "infer_jpg": None,
                "targets": [], "det_rejects": [], "limit_rejects": [],
                "roi_poly": [], "roi_mode": "", "chosen_id": None,
                "planned_slot": None, "slot_assigned": False, "done_ids": [], "scan_stat": None,
            })
        self.assertEqual(fd.get_scan_image(1, "annotated"), b"\xff\xd8RAW")
        self.assertIsNone(fd.get_scan_image(1, "bogus"))
        self.assertIsNone(fd.get_scan_image(1, "infer"))
        self.assertEqual(fd.get_scan_image(None, "raw"), b"\xff\xd8RAW")

        # 递归检查 snapshot() 不含 bytes 值与 *_jpg 键
        snap_payload = fd.snapshot()
        self.assertIn("latest_scan_id", snap_payload)
        self.assertIn("scan_snapshots", snap_payload)
        self.assertTrue(snap_payload["scan_snapshots"][0]["has_raw"])
        self.assertFalse(snap_payload["scan_snapshots"][0]["has_ann"])

        def walk(obj, path="root"):
            self.assertNotIsInstance(obj, (bytes, bytearray), f"bytes found at {path}")
            if isinstance(obj, dict):
                for k, v in obj.items():
                    self.assertFalse(str(k).endswith("_jpg"), f"*_jpg key found at {path}.{k}")
                    walk(v, f"{path}.{k}")
            elif isinstance(obj, (list, tuple)):
                for i, v in enumerate(obj):
                    walk(v, f"{path}[{i}]")

        walk(snap_payload)

        if not has_cv2:
            self.skipTest("cv2 不可用，跳过 JPEG 编码验证")
        import numpy as np
        img = np.full((24, 32, 3), 120, dtype=np.uint8)
        svc = SimpleNamespace(
            scan=lambda: ([], img),
            get_last_scan_frames=lambda: {"ref": img, "ann": img, "infer": img, "time": 1.0},
            last_scan={},
        )
        fd2 = FlowDebug(svc)
        fd2.scan()
        jpg = fd2.get_scan_image()
        self.assertIsNotNone(jpg)
        self.assertTrue(jpg.startswith(b"\xff\xd8"))
        self.assertTrue(fd2.get_scan_image(kind="raw").startswith(b"\xff\xd8"))
        self.assertTrue(fd2.get_scan_image(kind="infer").startswith(b"\xff\xd8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
