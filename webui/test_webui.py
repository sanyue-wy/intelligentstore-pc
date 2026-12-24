# -*- coding: utf-8 -*-
"""网页接口自动化测试: 口令、静态资源、页面渲染、通讯 mock、流程后端、执行页 HTTP。"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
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
        self.assertIn("text/css", base.guess_type("app.css"))
        self.assertIsNone(base.read_static("../base.py"))

    def test_pages(self):
        for p in ("/comm", "/flow", "/run"):
            h = pages.page(p)
            self.assertIn("智能分拣调试台", h)
            self.assertIn("/static/app.css", h)
        h = pages.page("/run")
        for marker in ("自检", "本轮分拣", "流程 / 错误", "大屏预览", "当前目标"):
            self.assertIn(marker, h)
        self.assertIn('href="/screen"', h)
        self.assertIn("screen_seq", h)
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

    def test_run_page_http(self):
        from UI.run_page import RunPage
        port = free_port()
        rp = RunPage(StubApp(), port=port, host="127.0.0.1")
        self.assertTrue(rp.start())
        time.sleep(0.3)
        try:
            st, body = _get("http://127.0.0.1:%d/" % port)
            self.assertEqual(st, 200)
            self.assertIn(b"<html", body)
            st, b = _get("http://127.0.0.1:%d/api/state" % port)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(b)["state"], "standby")
            st, b = _get("http://127.0.0.1:%d/screen" % port)
            self.assertEqual(st, 200)
            self.assertIn(b"screen.png", b)
            st, b = _post("http://127.0.0.1:%d/api/start" % port)
            self.assertEqual(st, 200)
            self.assertTrue(json.loads(b)["ok"])
            st, b = _get("http://127.0.0.1:%d/static/app.css" % port)
            self.assertEqual(st, 200)
        finally:
            rp.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
