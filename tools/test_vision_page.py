"""视觉调试页（/）HTML 与前端 JS 结构单测（不依赖 cv2/numpy/真硬件）。"""
from __future__ import annotations

import pathlib
import re
import unittest

# 采用正则直接读取 tools/vision_tool.py 中的 HTML = r"""..."""，
# 避免无 OpenCV/numpy 的最小环境导入失败，也无需向 sys.modules 打桩。
_SRC_PATH = pathlib.Path(__file__).with_name("vision_tool.py")


def _load_source() -> str:
    return _SRC_PATH.read_text(encoding="utf-8")


def _extract_html(src: str) -> str:
    m = re.search(r'^HTML\s*=\s*r"""(.*?)"""\s*$', src, re.M | re.S)
    if not m:
        raise AssertionError("未能从 tools/vision_tool.py 解析出 HTML 字符串")
    return m.group(1)


def _extract_pane(html: str, pane_id: str, next_pane_id: str) -> str:
    start = html.index(f'id="{pane_id}"')
    end = html.index(f'id="{next_pane_id}"', start)
    return html[start:end]


class VisionPageLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _load_source()
        cls.html = _extract_html(cls.src)

    def test_tabs_count_order_and_labels(self):
        m = re.search(r'<div class="tabs">(.*?)</div>', self.html, re.S)
        self.assertIsNotNone(m, "未找到 class=\"tabs\" 容器")
        buttons = re.findall(r"<button\b[^>]*>(.*?)</button>", m.group(1), re.S)
        self.assertEqual(
            buttons,
            ["状态", "托盘/标定", "畸变", "相机", "颜色", "大屏", "复盘"],
        )
        tab_fn = re.search(r"function tab\(t\)\{for\(let k of \[(.*?)\]\)", self.html)
        self.assertIsNotNone(tab_fn, "未找到 tab() 数组定义")
        keys = re.findall(r"'([^']+)'", tab_fn.group(1))
        self.assertEqual(keys, ["st", "tray", "dist", "cam", "col", "scr", "run"])
        self.assertNotIn("'cal'", tab_fn.group(1))

    def test_removed_cal_pane_and_preview_wb_frontend(self):
        for forbidden in ("p_cal", "t_cal", "pwb_title", "previewWb"):
            self.assertNotIn(forbidden, self.html, f"HTML 中不应再包含 {forbidden}")

    def test_tray_pane_contains_calib_and_collapsible_roi(self):
        tray_html = _extract_pane(self.html, "p_tray", "p_dist")
        self.assertIn("画面点选标定", tray_html)
        for token in ('id="bc"', 'id="extra"', 'id="cp"', "<details", 'id="br"', 'id="extra_roi"'):
            self.assertIn(token, tray_html, f"p_tray 缺少 {token}")
        self.assertLess(tray_html.index('id="bc"'), tray_html.index('id="tr_refs"'))
        self.assertLess(tray_html.index('id="cp"'), tray_html.index('id="tr_refs"'))
        self.assertLess(tray_html.index("<details"), tray_html.index('id="br"'))
        self.assertNotIn("标定/ROI", tray_html)
        self.assertIn("也可用上方『画面点选标定』点击画面添加", tray_html)

    def test_moved_ids_are_unique(self):
        for elem_id in ("bc", "br", "bfx", "extra", "extra_roi", "cp", "tr_refs"):
            matches = re.findall(rf'\bid="{re.escape(elem_id)}"', self.html)
            self.assertEqual(len(matches), 1, f'id="{elem_id}" 出现 {len(matches)} 次，应为 1 次')

    def test_mode_updates_extra_and_extra_roi_and_opens_details(self):
        m = re.search(r"function mode\(m\)\{.*?\n[^\n]*refresh\(\)\}", self.html, re.S)
        self.assertIsNotNone(m, "未找到 mode() 定义")
        body = m.group(0)
        self.assertIn("$('extra').innerHTML", body)
        self.assertIn("$('extra_roi').innerHTML", body)
        self.assertIn("roi_details", body)
        self.assertIn(".open=true", body)

    def test_camset_guards_unsupported_gain_and_wb(self):
        m = re.search(r"async function camset\(save\)\{[^\n]*", self.html)
        self.assertIsNotNone(m, "未找到 camset(save) 定义")
        fn = m.group(0)
        self.assertRegex(fn, r"gain_supported\s*!==\s*false.*?gain_db")
        self.assertRegex(fn, r"wb_supported\s*!==\s*false.*?wb_kelvin")
        self.assertIn("CAM_WB_MODE!=='auto_freeze'", fn)
        self.assertRegex(fn, r"exposure_supported\s*!==\s*false.*?exposure_us")

    def test_camera_pane_controls_and_fp_warning(self):
        cam_html = _extract_pane(self.html, "p_cam", "p_col")
        for token in ("10000 us", "20000 us", 'id="pl_hz"', 'id="wb_mode"', 'id="btn_wb_freeze"', "white-space:nowrap", "恢复驱动默认值", "成像指纹"):
            self.assertIn(token, cam_html)
        self.assertNotIn("镜像预览白平衡", cam_html)


if __name__ == "__main__":
    unittest.main()
