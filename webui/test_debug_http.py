"""Exercise the actual debug HTTP handler with fake dependencies and memory streams."""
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
from urllib.parse import urlencode


class DebugHTTPTest(unittest.TestCase):
    token = "temporary-test-credential"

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
        self.settings = Mock()
        self.settings.save_remote.return_value = {"ok": True}
        self.settings.upload.side_effect = lambda headers, stream: {"bytes": len(stream.read())}
        self.server = Mock()
        with ExitStack() as fakes:
            fakes.enter_context(patch.object(self.tool, "build_service", return_value=self.svc))
            fakes.enter_context(patch.object(self.tool, "ThreadingHTTPServer", self.server))
            fakes.enter_context(patch.object(self.tool, "_competition_running", return_value=False))
            fakes.enter_context(patch.object(self.tool, "_web_token", return_value=self.token))
            fakes.enter_context(patch.dict(os.environ, {"IS_WEB_HOST": ""}))
            fakes.enter_context(patch.object(sys, "argv", ["vision_tool.py", "web"]))
            fakes.enter_context(patch.dict(sys.modules, {
                "UI.run_report": SimpleNamespace(RUNS_DIR="unused", list_runs=Mock()),
                "communication": SimpleNamespace(create_comm_client=Mock()),
                "webui.comm_debug": SimpleNamespace(CommDebug=Mock()),
                "webui.flow_debug": SimpleNamespace(FlowDebug=Mock()),
                "webui.pages": SimpleNamespace(),
                "webui.settings": SimpleNamespace(SettingsDebug=Mock(return_value=self.settings)),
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

    def test_startup_binds_loopback_and_does_not_log_password(self):
        self.assertEqual(self.address, ("127.0.0.1", 8090))
        self.assertNotIn(self.token, self.startup)
        self.assertNotIn("?t=", self.startup)

    def test_login_form_and_authenticated_action(self):
        code, head, html = self.request("GET", f"/?t={self.token}")
        self.assertEqual(code, 401)
        self.assertNotIn(b"Set-Cookie", head)
        self.assertIn(b'method="post" action="/login"', html)
        self.assertEqual(self.request("POST", "/api/scan", forbid_read=True)[0], 401)
        self.svc.scan.assert_not_called()

        for submitted, expected in (("incorrect", 401), (self.token, 303)):
            body = urlencode({"token": submitted}).encode()
            code, head, _ = self.request("POST", "/login", body=body, headers=(
                ("Content-Length", len(body)), ("Content-Type", "application/x-www-form-urlencoded"),
            ))
            self.assertEqual(code, expected)
        self.assertIn(b"HttpOnly; SameSite=Strict", head)
        self.assertIn(b"Location: /", head)
        self.assertNotIn(self.token.encode(), head)
        cookie = next(line for line in head.splitlines() if line.startswith(b"Set-Cookie:"))
        cookie = cookie.split(b": ", 1)[1].split(b";", 1)[0].decode()
        self.assertEqual(self.request("POST", "/api/scan", headers=(("Cookie", cookie),))[0], 200)
        self.svc.scan.assert_called_once()

    def test_json_limit_rejects_without_reading_even_in_settings(self):
        auth = (("X-Token", self.token),)
        with patch.object(self.tool, "MAX_JSON_BODY", 8):
            for path in ("/api/calib/add", "/api/settings/remote"):
                with self.subTest(path=path):
                    code, _, _ = self.request("POST", path, headers=auth + (("Content-Length", 9),), forbid_read=True)
                    self.assertEqual(code, 413)
            self.settings.save_remote.assert_not_called()
            body = b'{"a": 1}'
            self.assertEqual(len(body), 8)
            code, _, data = self.request("POST", "/api/settings/remote", body=body,
                                         headers=auth + (("Content-Length", len(body)),))
            self.assertEqual(code, 200)
            self.assertTrue(json.loads(data)["ok"])
            self.settings.save_remote.assert_called_once_with({"a": 1})

    def test_json_invalid_length_or_body_returns_400(self):
        auth = (("X-Token", self.token),)
        for length in ("-1", "bogus"):
            self.assertEqual(self.request("POST", "/api/calib/add", headers=auth + (
                ("Content-Length", length),), forbid_read=True)[0], 400)
        for raw, size in ((b"{}", 3), (b"[]", 2), (b"{", 1)):
            self.assertEqual(self.request("POST", "/api/calib/add", body=raw, headers=auth + (
                ("Content-Length", size),))[0], 400)

    def test_upload_uses_separate_handler(self):
        body = b"fake-file-content"
        with patch.object(self.tool, "MAX_JSON_BODY", 8):
            code, _, data = self.request("POST", "/api/settings/model/upload", body=body, headers=(
                ("X-Token", self.token), ("Content-Length", len(body)),
            ))
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(data), {"bytes": len(body)})

    def test_access_and_exception_logs_omit_legacy_query(self):
        with self.assertLogs(self.tool.log, "WARNING") as logs:
            self.svc.scan.side_effect = RuntimeError(self.token)
            code, _, data = self.request("POST", f"/api/scan?t={self.token}", headers=(("X-Token", self.token),))
        self.assertEqual(code, 500)
        self.assertNotIn(self.token.encode(), data)
        self.assertNotIn(self.token, "\n".join(logs.output))

    def test_generated_password_uses_separate_local_file(self):
        with tempfile.TemporaryDirectory() as scratch:
            target = Path(scratch) / ".web_token"
            with patch.dict(os.environ, clear=True), patch.object(self.tool, "TOKEN_FILE", target):
                token = self.tool._web_token(SimpleNamespace(no_auth=False))
                self.assertGreaterEqual(len(token), 32)
                self.assertEqual(target.read_text(encoding="utf-8").strip(), token)
                self.assertEqual(self.tool._web_token(SimpleNamespace(no_auth=False)), token)
                if os.name == "posix":
                    self.assertEqual(target.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
