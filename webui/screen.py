# -*- coding: utf-8 -*-
"""比赛大屏全屏页 (/screen)。赛规要求装置屏只能显示, 无任何交互控件。

大屏预览 (/screen.png) 读取物理屏服务 (:8756) 的当前状态和落盘图片, 保证网页预览
与装置屏一致; 物理屏服务不可达时由调用方回退到实时识别预览。
"""
from __future__ import annotations

import io
import json
import os
import threading
import urllib.request

SCREEN_HTML = (
    '<!doctype html><html lang="zh"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1">'
    '<title>分拣大屏</title>'
    '<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}'
    'img{width:100vw;height:100vh;object-fit:contain;display:block}</style></head>'
    "<body><img id=\"s\" src=\"/screen.png\" alt=\"\">"
    "<script>setInterval(function(){var e=document.getElementById('s');e.src='/screen.png?'+Date.now();},1200);</script>"
    "</body></html>"
)

X5_STATE_URL = "http://127.0.0.1:8756/api/state"
X5_IMAGE_FILE = "/tmp/x5_screen_image.jpg"

_CACHE = {"key": None, "png": b""}
_CACHE_LOCK = threading.Lock()


def x5_screen_state(url: str = X5_STATE_URL, timeout: float = 0.35):
    """读取物理屏大屏服务当前状态; 服务不可达返回 None。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            st = json.loads(resp.read().decode("utf-8"))
        return st if isinstance(st, dict) else None
    except Exception:
        return None


def _image_sig(path: str) -> str:
    if not path:
        return ""
    try:
        st = os.stat(path)
        return "%s:%s" % (st.st_mtime_ns, st.st_size)
    except OSError:
        return ""


def resolve_image_path(state, fallback_path: str = "") -> str:
    """取物理屏当前显示的货物图片。

    容器内看不到宿主机 /tmp, 所以同时检查宿主机落盘文件与调用方提供的容器内路径,
    取最新的一份; has_image 为假时与物理屏一样不显示图片。
    """
    if state is None:
        return fallback_path if fallback_path and os.path.exists(fallback_path) else ""
    if not state.get("has_image"):
        return ""
    best, best_mtime = "", None
    for path in (X5_IMAGE_FILE, fallback_path):
        if not path:
            continue
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if best_mtime is None or mtime > best_mtime:
            best, best_mtime = path, mtime
    return best


def screen_signature(state, image_path: str, fallback_rev="") -> str:
    """大屏当前内容签名; 任一项变化即代表网页预览需要刷新。"""
    if state is None:
        return "fallback:%s" % fallback_rev
    return "|".join(str(v) for v in (
        state.get("ts"), state.get("seq"), state.get("name"), state.get("total"),
        state.get("stage"), state.get("has_image"), _image_sig(image_path)))


def render_preview(state: dict, image_path: str, renderer=None) -> bytes:
    """把物理屏当前内容渲染成 PNG; 状态未变化时直接复用缓存。"""
    if renderer is None:
        from UI.display_ui import render_screen as renderer

    key = screen_signature(state, image_path)
    with _CACHE_LOCK:
        if _CACHE["key"] == key and _CACHE["png"]:
            return _CACHE["png"]
    buf = io.BytesIO()
    renderer(int(state.get("seq") or 0), str(state.get("name") or "--"),
             int(state.get("total") or 0), image_path or "",
             str(state.get("stage") or "分拣中")).save(buf, "PNG")
    png = buf.getvalue()
    with _CACHE_LOCK:
        _CACHE["key"] = key
        _CACHE["png"] = png
    return png