"""Exercise the actual debug HTTP handler with fake dependencies and memory streams."""
from contextlib import ExitStack
import io
import json
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class DebugHTTPTest(unittest.TestCase):
    secret = "temporary-test-secret"

    def setUp(self):
        cwd = os.getcwd()
        try:
            from tools import vision_tool
        finally:
            os.chdir(cwd)
        self.tool = vision_tool
        self.svc = Mock()
        self.svc.scan.return_value = ([], None)
        self.svc.last_scan = {}
        self.server = Mock()
        self.flow = Mock()
        self.flow.get_slot_image.return_value = None
        self.flow.get_scan_image.return_value = None
        self.flow.restart_full.return_value = {"ok": True}
        self.flow.snapshot.return_value = {}
        self.flow.running.return_value = False
        self.comm = Mock()
        self.comm.set_log_limit.return_value = {"ok": True, "max_logs": 1000, "count": 0}
        self.comm.clear_logs.return_value = {"ok": True, "count": 0}
        self.comm.export_logs.return_value = "12:00:00.123 TX aa bb\n"
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", self.server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock(return_value=self.comm)),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock(return_value=self.flow)),
                "webui.pages": SimpleNamespace(page=lambda path: '<html><a href="/settings">设置</a></html>' if path == "/settings" else None),
                "webui.settings": SimpleNamespace(ModelSwitch=Mock()),
            }))
            # Isolate the parent package as well; no UI/communication imports or real server.
            fakes.enter_context(patch.dict(sys.modules, {
                "webui": SimpleNamespace(pages=sys.modules["webui.pages"]),
            }))
            with self.assertLogs(self.tool.log, "INFO") as startup:
                self.tool.main()
        self.startup = "\n".join(startup.output)
        self.address, self.handler = self.server.call_args.args

    def request(self, method, path, *, body=b"", headers=(), forbid_read=False):
        header_bytes = b"".join(f"{k}: {v}\r\n".encode() for k, v in headers)
        raw = io.BytesIO(f"{method} {path} HTTP/1.0\r\n".encode() + header_bytes + b"\r\n" + body)
        if forbid_read:
            # Request-line and headers use readline; read() is reserved for the body.
            raw.read = Mock(side_effect=AssertionError("must not read rejected body"))
        reply = io.BytesIO()
        with patch.object(self.handler, "setup", lambda h: vars(h).update(rfile=raw, wfile=reply)), \
             patch.object(self.handler, "finish", lambda h: None):
            self.handler(None, ("127.0.0.1", 1), None)
        if forbid_read:
            raw.read.assert_not_called()
        head, _, data = reply.getvalue().partition(b"\r\n\r\n")
        return int(head.split()[1]), head, data

    def test_startup_binds_default_host_without_auth(self):
        self.assertEqual(self.address, ("0.0.0.0", 8090))
        self.assertNotIn("?t=", self.startup)
        self.assertIn("无口令", self.startup)

    def test_open_access_settings_page_and_cross_site_guard(self):
        code, _, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("智能分拣调试台".encode("utf-8"), html)
        self.assertIn(b'href="/settings"', html)

        self.assertEqual(self.request("GET", "/settings")[0], 200)

        for hdrs in (
            (("Origin", "https://evil.invalid"), ("Host", "127.0.0.1:8090")),
            (("Origin", "https://evil.invalid"),),
            (("Origin", "null"), ("Host", "127.0.0.1:8090")),
            (("Sec-Fetch-Site", "cross-site"), ("Host", "127.0.0.1:8090")),
        ):
            with self.subTest(headers=hdrs):
                code, _, _ = self.request("POST", "/api/scan", headers=hdrs, forbid_read=True)
                self.assertEqual(code, 403)
        self.svc.scan.assert_not_called()

        self.assertEqual(self.request("POST", "/api/scan")[0], 200)
        self.assertEqual(self.svc.scan.call_count, 1)

        code, _, _ = self.request("POST", "/api/scan", headers=(
            ("Origin", "http://127.0.0.1:8090"), ("Host", "127.0.0.1:8090"),
        ))
        self.assertEqual(code, 200)
        self.assertEqual(self.svc.scan.call_count, 2)

    def test_json_limit_rejects_without_reading(self):
        with patch.object(self.tool, "MAX_JSON_BODY", 8):
            code, _, _ = self.request("POST", "/api/calib/add", headers=(("Content-Length", 9),), forbid_read=True)
            self.assertEqual(code, 413)
            body = b'{"a": 1}'
            self.assertEqual(len(body), 8)
            code, _, data = self.request("POST", "/api/calib/add", body=body,
                                         headers=(("Content-Length", len(body)),))
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(data)["n"], 1)

    def test_json_invalid_length_or_body_returns_400(self):
        for length in ("-1", "bogus"):
            self.assertEqual(self.request("POST", "/api/calib/add", headers=(
                ("Content-Length", length),), forbid_read=True)[0], 400)
        for raw, size in ((b"{}", 3), (b"[]", 2), (b"{", 1)):
            self.assertEqual(self.request("POST", "/api/calib/add", body=raw, headers=(
                ("Content-Length", size),))[0], 400)

    def test_access_and_exception_logs_omit_legacy_query(self):
        with self.assertLogs(self.tool.log, "WARNING") as logs:
            self.svc.scan.side_effect = RuntimeError(self.secret)
            code, _, data = self.request("POST", f"/api/scan?t={self.secret}")
        self.assertEqual(code, 500)
        self.assertNotIn(self.secret.encode(), data)
        self.assertNotIn(self.secret, "\n".join(logs.output))

    def test_run_slot_image_and_restart_routes(self):
        self.flow.get_slot_image.return_value = b"\xff\xd8\xff\xd9"
        code, head, data = self.request("GET", "/api/run/slot_image?slot=1")
        self.assertEqual(code, 200)
        self.assertIn(b"Content-Type: image/jpeg", head)
        self.assertIn(b"Cache-Control: no-store", head)
        self.assertEqual(data, b"\xff\xd8\xff\xd9")
        self.flow.get_slot_image.assert_called_with(1)

        self.flow.get_slot_image.reset_mock()
        for bad_q in ("slot=0", "slot=7", "slot=abc", ""):
            with self.subTest(query=bad_q):
                suffix = f"?{bad_q}" if bad_q else ""
                code, _, _ = self.request("GET", f"/api/run/slot_image{suffix}")
                self.assertEqual(code, 404)
        self.flow.get_slot_image.assert_not_called()

        self.flow.get_slot_image.return_value = None
        code, _, _ = self.request("GET", "/api/run/slot_image?slot=2")
        self.assertEqual(code, 404)

        for hdrs in (
            (("Origin", "https://evil.invalid"), ("Host", "127.0.0.1:8090")),
            (("Sec-Fetch-Site", "cross-site"), ("Host", "127.0.0.1:8090")),
        ):
            with self.subTest(headers=hdrs):
                code, _, _ = self.request("POST", "/api/run/restart", headers=hdrs, forbid_read=True)
                self.assertEqual(code, 403)
        self.flow.restart_full.assert_not_called()

        code, _, data = self.request("POST", "/api/run/restart", headers=(
            ("Origin", "http://127.0.0.1:8090"), ("Host", "127.0.0.1:8090"),
        ))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data), {"ok": True})
        self.flow.restart_full.assert_called_once_with({})

    def test_run_page_html_and_official_badge_isolation(self):
        import importlib.util
        pages_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages.py")
        spec = importlib.util.spec_from_file_location("_real_webui_pages", pages_path)
        real_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real_pages)
        server = Mock()
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock()),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock(return_value=self.flow)),
                "webui.pages": real_pages,
                "webui.settings": SimpleNamespace(ModelSwitch=Mock()),
                "webui": SimpleNamespace(pages=real_pages),
            }))
            with self.assertLogs(self.tool.log, "INFO"):
                self.tool.main()
        self.handler = server.call_args.args[1]

        code, _, run_html = self.request("GET", "/run")
        self.assertEqual(code, 200)
        run_text = run_html.decode("utf-8")
        for marker in ("刷新重新开始", "复制全部日志", "仅复制错误 / 告警", "暂停日志刷新",
                       'id="scrGrid"', "正式比赛 · ./is.sh web --arm"):
            self.assertIn(marker, run_text)
        self.assertNotIn('id="scr"', run_text)
        self.assertNotIn("/screen.png", run_text)

        code, _, root_html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("调试模式 · 非比赛", root_html.decode("utf-8"))

        code, _, comm_html = self.request("GET", "/comm")
        self.assertEqual(code, 200)
        comm_text = comm_html.decode("utf-8")
        self.assertIn("调试模式 · 非比赛", comm_text)
        self.assertNotIn("正式比赛 · ./is.sh web --arm", comm_text)

    def test_screen_grid_static_vision_page_and_screen_png(self):
        import importlib.util
        import UI.display_ui as dui
        from webui import screen as sm

        code, ctype_head, js_bytes = self.request("GET", "/static/screen_grid.js")
        self.assertEqual(code, 200)
        self.assertIn(b"javascript", ctype_head.lower())
        js_text = js_bytes.decode("utf-8")
        for tok in ("ISScreenGrid", "imgErr", "window.ISScreenGrid&&window.ISScreenGrid.imgErr(this)"):
            self.assertIn(tok, js_text)
        self.assertNotIn('onerror="imgErr(this)"', js_text)

        code, _, root_html = self.request("GET", "/")
        self.assertEqual(code, 200)
        root_text = root_html.decode("utf-8")
        self.assertIn("/static/screen_grid.js", root_text)
        self.assertIn('id="scrGrid"', root_text)
        self.assertNotIn("scrimg", root_text)
        self.assertNotIn("common.js", root_text)
        self.assertIn(".screen-box img{border:0}", root_text)
        self.assertIn("#p_scr .screen-box{min-width:640px}", root_text)

        # /screen.png: 注入 last_frame_png 时返回同一字节
        injected = b"\x89PNG\r\n\x1a\nINJECTED"
        self.flow.last_frame_png = injected
        code, head, data = self.request("GET", "/screen.png")
        self.assertEqual(code, 200)
        self.assertIn(b"image/png", head)
        self.assertEqual(data, injected)

        # 都没有时返回合法 PNG，且不调用旧 UI.display_ui.render_screen
        self.flow.last_frame_png = None
        with patch.object(sm, "IS_FRAME_FILE", "/tmp/__no_such_is_frame__.png"), \
             patch.object(sm, "X5_FRAME_FILE", "/tmp/__no_such_x5_frame__.png"), \
             patch.object(sm, "x5_screen_state", return_value=None), \
             patch.object(dui, "render_screen", side_effect=AssertionError("must not call legacy")):
            code, head, data = self.request("GET", "/screen.png")
        self.assertEqual(code, 200)
        self.assertIn(b"image/png", head)
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))

        # /run 引入 screen_grid.js 且不含本地 function renderScreen
        pages_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages.py")
        spec = importlib.util.spec_from_file_location("_real_webui_pages_grid", pages_path)
        real_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real_pages)
        run_text = real_pages.page("/run")
        self.assertIn("/static/screen_grid.js", run_text)
        self.assertNotIn("function renderScreen", run_text)

    def test_flow_scan_image_route(self):
        # 扫描前 404
        self.flow.get_scan_image.return_value = None
        self.assertEqual(self.request("GET", "/api/flow/scan_image.jpg")[0], 404)

        # 非法 kind / id 404
        self.flow.get_scan_image.reset_mock()
        for bad_q in ("kind=bad", "id=0", "id=-1", "id=abc", "id=1.5", "id=1&kind=nope"):
            with self.subTest(query=bad_q):
                code, _, _ = self.request("GET", f"/api/flow/scan_image.jpg?{bad_q}")
                self.assertEqual(code, 404)
        self.flow.get_scan_image.assert_not_called()

        # 扫描后 200 + image/jpeg + Cache-Control: no-store
        jpg = b"\xff\xd8\xff\xe0TEST\xff\xd9"
        self.flow.get_scan_image.return_value = jpg
        code, head, data = self.request("GET", "/api/flow/scan_image.jpg?id=3&kind=raw")
        self.assertEqual(code, 200)
        self.assertIn(b"Content-Type: image/jpeg", head)
        self.assertIn(b"Cache-Control: no-store", head)
        self.assertEqual(data, jpg)
        self.flow.get_scan_image.assert_called_with(3, "raw")

        # 默认 kind=annotated、缺省 id=None
        self.flow.get_scan_image.reset_mock()
        code, _, _ = self.request("GET", "/api/flow/scan_image.jpg")
        self.assertEqual(code, 200)
        self.flow.get_scan_image.assert_called_with(None, "annotated")

    def test_flow_page_html_markers_and_offline(self):
        import importlib.util
        pages_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages.py")
        spec = importlib.util.spec_from_file_location("_real_webui_pages_flow", pages_path)
        real_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real_pages)
        server = Mock()
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock()),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock(return_value=self.flow)),
                "webui.pages": real_pages,
                "webui.settings": SimpleNamespace(ModelSwitch=Mock()),
                "webui": SimpleNamespace(pages=real_pages),
            }))
            with self.assertLogs(self.tool.log, "INFO"):
                self.tool.main()
        handler = server.call_args.args[1]
        raw = io.BytesIO(b"GET /flow HTTP/1.0\r\n\r\n")
        reply = io.BytesIO()
        with patch.object(handler, "setup", lambda h: vars(h).update(rfile=raw, wfile=reply)), \
             patch.object(handler, "finish", lambda h: None):
            handler(None, ("127.0.0.1", 1), None)
        head, _, body = reply.getvalue().partition(b"\r\n\r\n")
        self.assertEqual(int(head.split()[1]), 200)
        html = body.decode("utf-8")
        for marker in ("flowImg", "flowOverlay", "snapStrip", "imgModal", "snapMetaBadge",
                       'id="targets"', 'id="slots"', 'id="log"'):
            self.assertIn(marker, html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)

    def test_comm_log_routes(self):
        # POST /api/comm/logs/limit 把 body 原样转给 set_log_limit
        payload = json.dumps({"max_logs": 1000}).encode("utf-8")
        code, _, data = self.request("POST", "/api/comm/logs/limit", body=payload,
                                     headers=(("Content-Length", len(payload)),))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data), {"ok": True, "max_logs": 1000, "count": 0})
        self.comm.set_log_limit.assert_called_once_with({"max_logs": 1000})

        # POST /api/comm/logs/clear
        code, _, data = self.request("POST", "/api/comm/logs/clear")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data), {"ok": True, "count": 0})
        self.comm.clear_logs.assert_called_once_with()

        # GET /api/comm/logs.txt 返回 text/plain 与 Cache-Control: no-store
        code, head, data = self.request("GET", "/api/comm/logs.txt")
        self.assertEqual(code, 200)
        self.assertIn(b"Content-Type: text/plain; charset=utf-8", head)
        self.assertIn(b"Cache-Control: no-store", head)
        self.assertEqual(data.decode("utf-8"), "12:00:00.123 TX aa bb\n")

    def test_comm_page_html_log_controls(self):
        import importlib.util
        pages_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pages.py")
        spec = importlib.util.spec_from_file_location("_real_webui_pages_comm", pages_path)
        real_pages = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(real_pages)
        server = Mock()
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock(return_value=self.comm)),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock(return_value=self.flow)),
                "webui.pages": real_pages,
                "webui.settings": SimpleNamespace(ModelSwitch=Mock()),
                "webui": SimpleNamespace(pages=real_pages),
            }))
            with self.assertLogs(self.tool.log, "INFO"):
                self.tool.main()
        handler = server.call_args.args[1]
        raw = io.BytesIO(b"GET /comm HTTP/1.0\r\n\r\n")
        reply = io.BytesIO()
        with patch.object(handler, "setup", lambda h: vars(h).update(rfile=raw, wfile=reply)), \
             patch.object(handler, "finish", lambda h: None):
            handler(None, ("127.0.0.1", 1), None)
        head, _, body = reply.getvalue().partition(b"\r\n\r\n")
        self.assertEqual(int(head.split()[1]), 200)
        html = body.decode("utf-8")
        for marker in ('id="logLimit"', "copyLogs", "clearLogs", "/api/comm/logs.txt",
                       'id="log"', 'id="logsub"', 'id="port"', 'id="baud"',
                       'id="link"', 'id="status"', 'id="slot"', 'id="mx"', 'id="my"'):
            self.assertIn(marker, html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)


if __name__ == "__main__":
    unittest.main()
