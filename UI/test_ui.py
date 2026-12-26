"""比赛流程组件单元测试: python3 -m unittest UI.test_ui"""
import os
import tempfile
import time
import unittest

from vision.interfaces import VisionTarget
from types import SimpleNamespace
from unittest.mock import patch


def T(label="", color="red", shape="cube", conf=0.9, u=100, v=100, bbox=(90, 90, 110, 110)):
    return VisionTarget(target_id=1, color=color, shape=shape, confidence=conf, u_pixel=u, v_pixel=v,
                        x_mm=0, y_mm=0, label=label, category=f"{shape}|{color}|", bbox=bbox, auto_pick_allowed=True)


class TestPlanner(unittest.TestCase):
    def test_slots_capacity_and_names(self):
        from UI.planner import SorterPlanner, display_name
        p = SorterPlanner()
        a = T(color="red")
        self.assertEqual(display_name(a), "红色正方体")
        s = p.slot_for(a)
        for _ in range(5):
            p.mark_done(a)
        self.assertEqual(p.slot_for(T(color="red")), s)
        self.assertEqual(len(p.warnings), 1)          # 超 4 件只告警一次
        self.assertEqual(p.slots_summary()[str(s + 1)]["count"], 5)

    def test_assess(self):
        from UI.planner import SorterPlanner
        p = SorterPlanner()
        a, b = T(conf=0.9), T(conf=0.9, u=105, bbox=(95, 90, 115, 110))
        self.assertIn("重叠", p.assess(a, [a, b]))
        self.assertIn("置信度", p.assess(T(conf=0.2), [T(conf=0.2)]))
        c = T(u=300, bbox=(290, 90, 310, 110))
        self.assertIsNone(p.assess(c, [a, c]))
        self.assertIs(p.pick_next([a, b, c]), c)       # 优先抓不重叠的


class TestRacePending(unittest.TestCase):
    def test_rescan_exhaustion_writes_no_motion(self):
        from threading import Event
        from unittest.mock import Mock
        from UI.controller import CompetitionController
        from UI.run_competition import CompetitionApp
        from communication.client import IntelligentSortingClient
        from communication.test_motion_guard import FakeSerial

        client = IntelligentSortingClient()
        transport = FakeSerial()
        client._serial = transport
        client._running = True
        target = T(conf=0.01)
        vision = Mock()
        vision.scan.return_value = ([target], None)
        vision.get_latest_frame_and_targets.return_value = (None, [target])
        vision.validate_auto_pick.return_value = (True, "")
        vision.detector.engine = None
        app = SimpleNamespace(client=client, vision=vision, stop_round=Event(), scan_n=0,
                              controller=CompetitionController(client), event=Mock(),
                              trigger=SimpleNamespace(fired_by="fixture"), ui=Mock())
        with patch.dict(os.environ, {"IS_ROBOT_LIMITS": "0,100,0,100"}), \
                patch("UI.run_competition.RunReport"), patch("UI.run_competition.MAX_UNCERTAIN_RETRY", 2):
            result = CompetitionApp.run_round(app)
        self.assertIn("重扫后目标仍待确认", result)
        self.assertEqual(vision.scan.call_count, 3)
        self.assertEqual(transport.frames, [])


class TestFailCaps(unittest.TestCase):
    def test_blocked_never_picked(self):
        from UI.planner import SorterPlanner
        p = SorterPlanner()
        a, b = T(u=100), T(u=300, bbox=(290, 90, 310, 110))
        self.assertIs(p.pick_next([a, b], blocked=[(100, 100)]), b)
        self.assertIsNone(p.pick_next([a], blocked=[(102, 101)]))     # 全被跳过 -> None, 不再退回失败件
        self.assertIs(p.pick_next([a], skip=[(100, 100)]), a)          # skip 只是暂避

    def test_spot_counter(self):
        from UI.run_competition import _count_spot_fail
        rec = []
        self.assertEqual(_count_spot_fail(rec, 100, 100, 25), 1)
        self.assertEqual(_count_spot_fail(rec, 110, 105, 25), 2)
        self.assertEqual(_count_spot_fail(rec, 300, 100, 25), 1)

    def test_slot_no_ack_aborts(self):
        from UI.controller import CompetitionController as SortController
        class C:
            calls = 0
            def send_storage_slot(self, s, **kwargs):
                C.calls += 1
                return False
            def execute_sorting_task_ex(self, **kw):
                raise AssertionError("盘没转到位不应抓取")
        ctl = SortController.__new__(SortController)
        ctl.client, ctl._task_id, ctl.timeout_s, ctl.cancel_flag, ctl.last_motion = C(), 0, 12, False, 0
        with patch.dict(os.environ, {"IS_ROBOT_LIMITS": "0,100,0,100"}):
            r = ctl.sort_one(10, 20, 2, auto_pick=SimpleNamespace(
                target=SimpleNamespace(x_mm=10, y_mm=20)))
        self.assertFalse(r.success)
        self.assertTrue(r.slot_fail)
        self.assertEqual(C.calls, 2)


class TestTrigger(unittest.TestCase):
    def test_arm_fire_once(self):
        from UI.start_trigger import StartTrigger
        t = StartTrigger("web")
        t.start()
        self.assertFalse(t.fire("web"))               # 未待机不触发
        t.arm()
        time.sleep(0.35)
        self.assertTrue(t.fire("web"))
        self.assertFalse(t.fire("web"))               # 只触发一次
        self.assertTrue(t.wait(timeout=0.5))
        self.assertEqual(t.fired_by, "web")


class TestColorCalib(unittest.TestCase):
    def test_solve(self):
        from vision.color_calib import solve_hsv
        smp = [{"color": "red", "h": 178, "s": 200, "v": 150}, {"color": "red", "h": 2, "s": 210, "v": 160},
               {"color": "yellow", "h": 28, "s": 200, "v": 200}, {"color": "green", "h": 65, "s": 180, "v": 120},
               {"color": "blue", "h": 112, "s": 200, "v": 120}, {"color": "white", "h": 0, "s": 15, "v": 220}]
        hsv = solve_hsv(smp, {})
        def name(h):
            for n, lo, hi in hsv["hue_bins"]:
                if lo <= h <= hi:
                    return n
        self.assertEqual(name(0), "red")
        self.assertEqual(name(175), "red")
        self.assertEqual(name(30), "yellow")
        self.assertEqual(name(70), "green")
        self.assertEqual(name(115), "blue")
        covered = sorted(h for n, lo, hi in hsv["hue_bins"] for h in range(lo, hi + 1))
        self.assertEqual(covered, list(range(180)))     # 0~179 全覆盖且不重叠
        with self.assertRaises(ValueError):
            solve_hsv([{"color": "red", "h": 0, "s": 5, "v": 100}, {"color": "blue", "h": 110, "s": 200, "v": 100}], {})


class TestModelSelect(unittest.TestCase):
    def test_new_pt_prefers_its_own_conversion(self):
        import json
        import vision.yolo_engine as ye
        d = tempfile.mkdtemp()
        old = ye.MODEL_DIR
        ye.MODEL_DIR = d
        try:
            pt = os.path.join(d, "best.pt")
            open(pt, "wb").write(b"new-weights")
            sha = ye.file_sha16(pt)
            for name, s in (("old.onnx", "deadbeef"), ("best_640x480.onnx", sha)):
                open(os.path.join(d, name), "wb").write(b"x")
                json.dump({"source_sha256": s}, open(os.path.join(d, name[:-5] + ".json"), "w"))
            self.assertTrue(ye.resolve_model_path().endswith("best_640x480.onnx"))
            open(pt, "wb").write(b"newer-weights")            # 换了 .pt 但还没转换
            p = ye.resolve_model_path()
            self.assertIn("尚未转换", ye.MODEL_NOTICE)
            self.assertTrue(p.endswith(".pt") or p.endswith(".onnx"))
        finally:
            ye.MODEL_DIR = old


class TestRemoteArgv(unittest.TestCase):
    def test_quoting(self):
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "tools"))
        import convert_model as cm
        w = cm.remote_argv({"remote": "u@1.2.3.4", "remote_type": "windows", "wsl_distro": "Ubuntu-22.04",
                            "remote_init": "", "ssh_port": 22}, "cd ~/x && hb_mapper --version")
        self.assertEqual(w[-8:-1], ["u@1.2.3.4", "wsl", "-d", "Ubuntu-22.04", "-e", "bash", "-lc"])
        self.assertEqual(w[-1], '"cd ~/x && hb_mapper --version"')
        l = cm.remote_argv({"remote": "u@h", "remote_type": "linux", "ssh_port": 22}, "echo ok")
        self.assertEqual(l[-3:], ["bash", "-lc", '"echo ok"'])


class TestScreenGrid(unittest.TestCase):
    def test_grid_model_lifecycle_and_bounds(self):
        from UI.screen_grid import GridModel
        gm = GridModel()
        gm.reset("running")
        self.assertEqual(gm.ver, 1)
        run1 = gm.snapshot({})["run_id"]
        gm.record_success(3, "/tmp/a.jpg")
        self.assertEqual(gm.image_path(3), "/tmp/a.jpg")
        snap = gm.snapshot({"3": {"label": "红球", "count": 1}})
        self.assertEqual(snap["active_slot"], 3)
        self.assertIn("3", snap["slot_images"])
        ver_before = gm.ver
        # 越界/非法 slot 忽略不抛
        for bad in (0, 7, -1, True, "3"):
            gm.record_success(bad, "/tmp/bad.jpg")
        self.assertEqual(gm.ver, ver_before)
        self.assertEqual(gm.snapshot({})["active_slot"], 3)
        # 非 running 时 active_slot 输出 None
        gm.set_state("finished")
        self.assertIsNone(gm.snapshot({})["active_slot"])
        # reset 后 run_id 递增、slot_images 清空
        gm.reset("standby")
        snap2 = gm.snapshot({})
        self.assertEqual(snap2["run_id"], run1 + 1)
        self.assertEqual(snap2["slot_images"], {})
        self.assertIsNone(snap2["active_slot"])
        self.assertEqual(snap2["total_done"], 0)

    def test_render_grid_dimensions_resilience_and_highlight_color(self):
        from UI.screen_grid import render_grid
        img0 = render_grid({}, {}, W=800, H=480)
        self.assertEqual(img0.size, (800, 480))
        snap = {
            "run_id": 1,
            "total_done": 2,
            "state": "running",
            "slots": {
                "2": {"label": "这是一个超级超级长的货物名称测试两行换行与省略号截断", "count": 2},
                "4": {"label": "蓝块", "count": 1},
            },
            "slot_images": {"2": 1},
            "active_slot": 4,
        }
        img = render_grid(snap, {2: "/nonexistent/path/missing.jpg"}, W=800, H=480)
        self.assertEqual(img.size, (800, 480))
        # 高亮列（第 4 列，无图）背景像素 ≈ #162a47 (22, 42, 71)
        usable_w = 800 - 6
        row_hdr_w = 62
        col_w = (usable_w - row_hdr_w) // 6
        col4_x = row_hdr_w + 1 + 3 * (col_w + 1) + col_w // 2
        px = img.getpixel((col4_x, 240))  # 图片行内背景（避免居中「无图」笔画）
        # 若中心恰好落在文字笔画上，检查同一格偏上 35px 的纯背景
        target_rgb = (0x16, 0x2A, 0x47)
        if any(abs(px[i] - target_rgb[i]) > 8 for i in range(3)):
            px = img.getpixel((col4_x, 225))
        for ch, exp in zip(px, target_rgb):
            self.assertLessEqual(abs(ch - exp), 8, f"pixel={px} expected~{target_rgb}")
        # 非 running 态即使 snap 残留 active_slot 也不高亮
        snap_done = dict(snap, state="finished")
        img_done = render_grid(snap_done, {}, W=800, H=480)
        px_done = img_done.getpixel((col4_x, 225))
        self.assertEqual(px_done, (0x0A, 0x10, 0x19))

    def test_screen_client_show_frame_payload_and_drop_oldest(self):
        import base64
        import threading
        from UI.remote_screen_client import ScreenClient
        sc = ScreenClient(endpoint="http://127.0.0.1:1/unreachable")
        sc._stop.set()
        sc._worker.join(timeout=1)
        try:
            png = b"\x89PNG\r\n\x1a\n" + b"x" * 16
            sc.show_frame(png, seq=1, name="红块", total=1, stage="运行中")
            item = sc._q.get_nowait()
            self.assertEqual(item["cmd"], "frame")
            self.assertEqual(base64.b64decode(item["frame"]), png)
            for k in ("seq", "name", "total", "stage"):
                self.assertIn(k, item)
            # 队列满时丢弃最旧、保留最新
            for i in range(12):
                sc.show_frame(png, seq=i, name=f"n{i}", total=i, stage="运行中")
            seqs = []
            while not sc._q.empty():
                seqs.append(sc._q.get_nowait()["seq"])
            self.assertEqual(seqs[-1], 11)
            self.assertEqual(len(seqs), 8)
        finally:
            sc.close()

    def test_competition_ui_show_grid_compat_and_frame_file(self):
        import UI.display_ui as dui
        pushed = []

        class FakeClient:
            def show(self, **kw):
                pushed.append(("show", kw))

            def show_frame(self, png, seq=0, name="", total=0, stage="分拣中"):
                pushed.append(("frame", png, seq, name, total, stage))

            def flush(self, timeout=1.0):
                return True

            def available(self):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            target_file = os.path.join(d, "is_screen_frame.png")
            with patch.object(dui, "FRAME_FILE", target_file):
                ui = dui.CompetitionUI()
                ui.client = FakeClient()
                # 只调 update_status 时仍走旧 render_screen（兼容）
                ui.update_status(1, "旧货物", 1, stage="分拣中")
                self.assertEqual(ui.grid.ver, 0)
                self.assertEqual(pushed[-1][0], "show")
                with patch.object(dui, "render_screen", wraps=dui.render_screen) as spy_old:
                    old_img = ui.render()
                    self.assertEqual(old_img.size, (ui.SCREEN_W, ui.SCREEN_H))
                    spy_old.assert_called_once()
                # 调过 show_grid 后走 render_grid 并写出 FRAME_FILE
                ui.grid.reset("running")
                ui.grid.set_total(1)
                ui.grid.record_success(2, "")
                v1 = ui.grid.ver
                ui.show_grid({"2": {"label": "绿柱", "count": 1}}, stage_text="运行中")
                self.assertTrue(os.path.exists(target_file))
                with open(target_file, "rb") as fh:
                    disk = fh.read()
                self.assertTrue(disk.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(disk, ui.last_frame_png)
                self.assertEqual(pushed[-1][0], "frame")
                self.assertEqual(pushed[-1][5], "运行中")
                self.assertGreaterEqual(ui.state["grid_ver"], v1)
                with patch.object(dui, "render_screen", side_effect=AssertionError("must not call old")):
                    new_img = ui.render()
                self.assertEqual(new_img.size, (ui.SCREEN_W, ui.SCREEN_H))

    def test_end_state_mapping_screen_seq_and_cache(self):
        import UI.display_ui as dui
        from UI.run_competition import CompetitionApp, round_end_grid_state
        for r in ("停止", "失败过多", "剩余货物无法抓取", "完成", "托盘或候选待确认", "重扫后目标仍待确认"):
            self.assertEqual(round_end_grid_state(r), "finished")
        for r in ("急停", "异常"):
            self.assertEqual(round_end_grid_state(r), "error")

        with tempfile.TemporaryDirectory() as d:
            with patch.object(dui, "FRAME_FILE", os.path.join(d, "frame.png")):
                ui = dui.CompetitionUI()
                ui.client = SimpleNamespace(
                    show_frame=lambda *a, **kw: None,
                    show=lambda *a, **kw: None,
                    flush=lambda timeout=1.0: True,
                    available=lambda: True,
                    close=lambda: None,
                )
                app = CompetitionApp.__new__(CompetitionApp)
                app.state = "standby"
                app.hint = ""
                app.t_round = 0.0
                app.elapsed_s = 0.0
                app.total_done = 0
                app.items = []
                app.events = []
                app.precheck = []
                app.scan_n = 0
                app.planner = None
                app.trigger = SimpleNamespace(describe=lambda: "web")
                app.ui = ui
                app._png_cache = (None, None)

                seq1 = app.state_dict()["screen_seq"]
                ui.grid.reset("running")
                ui.show_grid({})
                seq2 = app.state_dict()["screen_seq"]
                png1 = app.screen_png()
                self.assertNotEqual(seq1, seq2)
                ui.grid.set_total(1)
                ui.grid.record_success(1, "")
                ui.show_grid({"1": {"label": "红块", "count": 1}})
                seq3 = app.state_dict()["screen_seq"]
                png2 = app.screen_png()
                self.assertNotEqual(seq2, seq3)
                self.assertNotEqual(png1, png2)
                self.assertTrue(png1.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertTrue(png2.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_boot_pushes_frame_first_not_show(self):
        import UI.display_ui as dui
        import UI.run_competition as rc
        events = []

        class FakeScreen:
            def show(self, **kw):
                events.append(("show", kw))

            def show_frame(self, png, seq=0, name="", total=0, stage=""):
                events.append(("frame", seq, name, total, stage, png[:8]))

            def flush(self, timeout=1.0):
                return True

            def available(self):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            with patch.object(dui, "FRAME_FILE", os.path.join(d, "frame.png")):
                ui = dui.CompetitionUI()
                ui.client = FakeScreen()
                app = rc.CompetitionApp.__new__(rc.CompetitionApp)
                app.state = "checking"
                app.hint = ""
                app.ui = ui
                app.trigger = SimpleNamespace(start=lambda: None)
                app.client = SimpleNamespace(motion_calib_path=None, send_clear=lambda: None,
                                             link_description="mock")
                app.event = lambda *a, **kw: None
                app._connect = lambda: True
                fake_vision = SimpleNamespace(
                    detector=SimpleNamespace(),
                    calibrator=SimpleNamespace(config_path=None),
                    set_camera_source=lambda **kw: None,
                    start=lambda: None,
                    get_fresh_frames=lambda *a, **kw: [],
                )
                with patch.object(rc, "RUN_PAGE_PORT", 0), \
                     patch.object(rc, "LOCK_FILE", os.path.join(d, "lock")), \
                     patch.object(rc, "create_vision_service", return_value=fake_vision):
                    self.assertTrue(app.boot())
                self.assertTrue(events, "boot() 应至少推送一条大屏消息")
                self.assertEqual(events[0][0], "frame")
                self.assertEqual(events[0][4], "启动中")
                self.assertEqual(events[0][5], b"\x89PNG\r\n\x1a\n")

    def test_reset_pushes_4x7_standby_frame(self):
        import UI.display_ui as dui
        from PIL import Image
        pushed = []

        class FakeClient:
            def show(self, **kw):
                pushed.append(("show", kw))

            def show_frame(self, png, seq=0, name="", total=0, stage=""):
                pushed.append(("frame", seq, name, total, stage, png))

            def flush(self, timeout=1.0):
                return True

            def available(self):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            target_file = os.path.join(d, "is_screen_frame.png")
            with patch.object(dui, "FRAME_FILE", target_file):
                ui = dui.CompetitionUI()
                ui.client = FakeClient()
                ui.reset("自检")
                self.assertTrue(pushed)
                self.assertEqual(pushed[-1][0], "frame")
                self.assertEqual(ui.state["stage"], "自检")
                self.assertGreater(ui.grid.ver, 0)
                self.assertTrue(os.path.exists(target_file))
                with open(target_file, "rb") as fh:
                    disk = fh.read()
                self.assertTrue(disk.startswith(b"\x89PNG\r\n\x1a\n"))
                with Image.open(target_file) as im:
                    self.assertEqual(im.size, (ui.SCREEN_W, ui.SCREEN_H))

    def test_reset_does_not_call_render_screen(self):
        import UI.display_ui as dui
        pushed = []

        class FakeClient:
            def show(self, **kw):
                pushed.append(("show", kw))

            def show_frame(self, png, seq=0, name="", total=0, stage=""):
                pushed.append(("frame", seq, name, total, stage, png))

            def flush(self, timeout=1.0):
                return True

            def available(self):
                return True

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            target_file = os.path.join(d, "is_screen_frame.png")
            with patch.object(dui, "FRAME_FILE", target_file), \
                 patch.object(dui, "render_screen", side_effect=AssertionError("render_screen called")):
                ui = dui.CompetitionUI()
                ui.client = FakeClient()
                ui.reset("自检")
                self.assertTrue(pushed)
                self.assertEqual(pushed[-1][0], "frame")


if __name__ == "__main__":
    unittest.main()
