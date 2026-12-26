#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
x5_remote_server.py — RDK X5「比赛大屏 + 调试界面远程化」统一服务
================================================================

赛项规定（2027 工创《智能分拣》PDF 第 10/12 页）:
  * 装置上那块高亮屏**只能显示分拣信息**（序号 / 货物名称 / 图片 / 总分拣数）；
  * 调试界面、比赛执行时的操作界面不得出现在这块屏上。

本服务同时做两件事:

  [A] /screen —— 分拣成功页（唯一允许上物理屏的内容）
      渲染成 800x480 JPEG，推给物理屏窗口和远程客户端。
      状态来源: competition/display_ui.py → ws send {cmd:"show",...}

  [B] /ui —— 调试/比赛操作界面的「远程镜像 + 远程控制」
      调试程序跑在独立虚拟显示 :99（1280x820），
      这里把它抓成 MJPEG 推给笔记本，并把笔记本的鼠标/键盘注入回 :99。
      物理屏 :0 上永远不会出现这些窗口。

浏览器直接用:  http://<X5-IP>:8756/          （落地页，含跳转）
              http://<X5-IP>:8756/ui        （调试界面，可 F11 全屏）
              http://<X5-IP>:8756/screen    （分拣大屏预览）

单文件、无第三方依赖（只用到系统的 ffmpeg / libX11 / libXtst）。
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from typing import Dict, List, Optional, Set, Tuple

# ============================================================================
# 0. 常量
# ============================================================================

PORT_DEFAULT = 8756
SCREEN_W, SCREEN_H = 800, 480          # 物理屏 / 大屏
UI_W, UI_H = 1280, 820                 # 调试界面虚拟屏 :99
UI_DISPLAY = ":99"
PHYS_DISPLAY = ":0"
STATE_FILE = "/tmp/x5_screen_state.json"
IMAGE_FILE = "/tmp/x5_screen_image.jpg"   # 货物图片单独落盘，供大屏窗口读取
FRAME_FILE = "/tmp/x5_screen_frame.png"   # 4x7 整帧 PNG，供物理屏窗口直接铺满显示
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

BG = (12, 16, 24)
BAR = (0, 120, 215)
TXT = (255, 255, 255)
DIM = (150, 160, 175)
OK = (0, 220, 120)


# ============================================================================
# 1. 极简 WebSocket 服务端（RFC6455 子集：文本 / 二进制 / ping / close）
# ============================================================================

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WSClosed(Exception):
    pass


class WSSocket:
    def __init__(self, sock: socket.socket, addr, path: str):
        self.sock = sock
        self.addr = addr
        self.path = path
        self.alive = True
        self._send_lock = threading.Lock()

    # -- 发送 ---------------------------------------------------------------
    def _send_raw(self, data: bytes) -> None:
        with self._send_lock:
            if not self.alive:
                raise WSClosed()
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False
                raise WSClosed()

    def send_frame(self, opcode: int, payload: bytes) -> None:
        head = bytearray()
        head.append(0x80 | opcode)
        n = len(payload)
        if n < 126:
            head.append(n)
        elif n < (1 << 16):
            head.append(126)
            head += struct.pack(">H", n)
        else:
            head.append(127)
            head += struct.pack(">Q", n)
        self._send_raw(bytes(head) + payload)

    def send_text(self, text: str) -> None:
        self.send_frame(0x1, text.encode("utf-8"))

    def send_json(self, obj) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False))

    def send_binary(self, data: bytes) -> None:
        self.send_frame(0x2, data)

    # -- 接收 ---------------------------------------------------------------
    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except OSError:
                raise WSClosed()
            if not chunk:
                raise WSClosed()
            buf += chunk
        return buf

    def recv_frame(self) -> Tuple[int, bytes]:
        b1, b2 = self._recv_exact(2)
        opcode = b1 & 0x0F
        masked = b2 & 0x80
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else b"\x00\x00\x00\x00"
        payload = self._recv_exact(length) if length else b""
        if masked and payload:
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
        return opcode, payload

    def close(self) -> None:
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def http_read_request(sock: socket.socket) -> Optional[Tuple[str, Dict[str, str], bytes]]:
    """读取一个 HTTP 请求头，返回 (path, headers, rest_body_bytes)。

    rest_body_bytes 是与请求头同一个 TCP 包里已经到达的 body 片段，
    必须回传给调用方，否则 POST 的 JSON body 会丢失。
    """
    sock.settimeout(15.0)
    data = b""
    while b"\r\n\r\n" not in data:
        try:
            chunk = sock.recv(4096)
        except OSError:
            return None
        if not chunk:
            return None
        data += chunk
        if len(data) > 131072:
            return None
    head, _, rest = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 2:
        return None
    path = parts[1]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return path, headers, rest


def ws_upgrade(sock: socket.socket, headers: Dict[str, str]) -> bool:
    key = headers.get("sec-websocket-key")
    if not key:
        return False
    accept = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    resp = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
    )
    try:
        sock.sendall(resp.encode())
    except OSError:
        return False
    sock.settimeout(None)
    return True


def http_respond(sock: socket.socket, body: bytes, ctype: str,
                 status: str = "200 OK") -> None:
    resp = (
        f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
        "Access-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
    ).encode() + body
    try:
        sock.sendall(resp)
    except OSError:
        pass
    finally:
        try:
            sock.close()
        except OSError:
            pass


# ============================================================================
# 2. 分拣大屏：状态 + 渲染
# ============================================================================

def _write_atomic(path: str, data: bytes, mode: int = 0o644) -> None:
    """原子落盘并显式赋权，确保 root 服务写入后 sunrise 桌面大屏进程可读。"""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _fit_image(pic, w: int, h: int):
    """按目标尺寸等比铺满（居中留边，不拉伸、不叠加文字）；尺寸一致时原图直出。"""
    from PIL import Image
    pic = pic.convert("RGB")
    if pic.size == (w, h):
        return pic
    scale = min(w / max(1, pic.width), h / max(1, pic.height))
    nw = max(1, int(round(pic.width * scale)))
    nh = max(1, int(round(pic.height * scale)))
    resized = pic.resize((nw, nh), Image.LANCZOS)
    canvas = Image.new("RGB", (w, h), BG)
    canvas.paste(resized, ((w - nw) // 2, (h - nh) // 2))
    return canvas


def _frame_file_to_jpeg(path: str, w: int, h: int) -> Optional[bytes]:
    try:
        from PIL import Image
        with Image.open(path) as im:
            pic = _fit_image(im, w, h)
        buf = io.BytesIO()
        pic.save(buf, "JPEG", quality=88)
        return buf.getvalue()
    except Exception:
        return None


class ScreenState:
    """分拣成功页的当前内容（与 PDF 要求的四个字段一一对应）。"""

    FIELDS = ("seq", "name", "total", "image_b64", "stage", "color")

    def __init__(self):
        self.seq = 0
        self.name = "等待分拣"
        self.total = 0
        self.image_b64 = ""
        self.stage = "待机"
        self.color = ""
        self.frame = False
        self.frame_ts = 0.0
        self.ts = time.time()
        self._lock = threading.Lock()

    def snapshot(self) -> Dict:
        with self._lock:
            snap = {k: getattr(self, k) for k in self.FIELDS}
            snap["frame"] = bool(self.frame)
            snap["frame_ts"] = self.frame_ts
            snap["ts"] = self.ts
        snap["image"] = snap.pop("image_b64")
        return snap

    def public(self) -> Dict:
        """不带图片的轻量状态（JSON 广播用）。"""
        snap = self.snapshot()
        snap.pop("image", None)
        snap["has_image"] = bool(self.image_b64)
        return snap

    def _dump_state_file(self, snap: Dict) -> None:
        try:
            body = json.dumps({k: v for k, v in snap.items() if k != "image"},
                              ensure_ascii=False).encode("utf-8")
            _write_atomic(STATE_FILE, body, 0o644)
        except OSError:
            pass

    def update(self, **kw) -> Dict:
        with self._lock:
            for k, v in kw.items():
                key = "image_b64" if k == "image" else k
                if key in self.FIELDS:
                    setattr(self, key, v if v is not None else "")
            self.frame = False
            self.ts = time.time()
        snap = self.snapshot()
        # 图片单独写成文件：JSON 里塞 base64 会让大屏窗口每次读都很慢，
        # 也会让 /tmp/x5_screen_state.json 变得巨大。
        img_path = ""
        raw_b64 = snap.get("image") or ""
        try:
            if raw_b64:
                data = base64.b64decode(str(raw_b64).split(",", 1)[-1])
                with open(IMAGE_FILE, "wb") as f:
                    f.write(data)
                img_path = IMAGE_FILE
            elif os.path.exists(IMAGE_FILE):
                os.remove(IMAGE_FILE)
        except Exception:
            img_path = IMAGE_FILE if os.path.exists(IMAGE_FILE) else ""
        self._dump_state_file(snap)
        snap["image_file"] = img_path
        return snap

    def update_frame(self, png_bytes: bytes, **kw) -> Dict:
        if not png_bytes or not png_bytes.startswith(PNG_MAGIC):
            raise ValueError("invalid PNG frame")
        _write_atomic(FRAME_FILE, png_bytes, 0o644)
        now = time.time()
        with self._lock:
            for k, v in kw.items():
                if k in self.FIELDS and k != "image_b64":
                    setattr(self, k, v if v is not None else "")
            self.image_b64 = ""
            self.frame = True
            self.frame_ts = now
            self.ts = now
        snap = self.snapshot()
        self._dump_state_file(snap)
        snap["frame_file"] = FRAME_FILE
        return snap


def find_cjk_font() -> Optional[str]:
    for p in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/arphic/uming.ttc",
    ):
        if os.path.exists(p):
            return p
    return None


def render_bigscreen(state: Dict, cjk_font: Optional[str]) -> bytes:
    """800x480 = 物理屏原始分辨率。返回 JPEG。"""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return render_bigscreen_numpy(state)

    img = Image.new("RGB", (SCREEN_W, SCREEN_H), BG)
    d = ImageDraw.Draw(img)

    cache: Dict[int, object] = {}

    def font(size: int):
        if size not in cache:
            f = None
            if cjk_font:
                try:
                    f = ImageFont.truetype(cjk_font, size)
                except OSError:
                    f = None
            cache[size] = f or ImageFont.load_default()
        return cache[size]

    # 顶栏
    d.rectangle([0, 0, SCREEN_W, 58], fill=BAR)
    d.text((22, 13), "智能分拣", font=font(32), fill=TXT)
    stage = str(state.get("stage") or "")
    if stage:
        tw = d.textlength(stage, font=font(26))
        d.text((SCREEN_W - tw - 22, 17), stage, font=font(26), fill=TXT)

    # 左：货物图片
    box = (26, 80, 336, 400)
    d.rectangle(box, outline=(58, 68, 88), width=2)
    ok_pic = False
    raw_b64 = state.get("image") or ""
    if raw_b64:
        try:
            raw = base64.b64decode(str(raw_b64).split(",", 1)[-1])
            pic = Image.open(io.BytesIO(raw)).convert("RGB")
            iw, ih = box[2] - box[0] - 18, box[3] - box[1] - 18
            pic.thumbnail((iw, ih))
            img.paste(pic, (box[0] + (iw + 18 - pic.width) // 2,
                            box[1] + (ih + 18 - pic.height) // 2))
            ok_pic = True
        except Exception:
            ok_pic = False
    if not ok_pic:
        t = "货物图片"
        tw = d.textlength(t, font=font(24))
        d.text(((box[0] + box[2] - tw) / 2, (box[1] + box[3]) / 2 - 15),
               t, font=font(24), fill=DIM)

    # 右：序号 / 名称 / 总数
    x = 366
    d.text((x, 88), "序号", font=font(24), fill=DIM)
    d.text((x, 116), str(state.get("seq", 0)), font=font(66), fill=TXT)

    d.text((x, 204), "货物名称", font=font(24), fill=DIM)
    name = str(state.get("name") or "--")
    nf = font(44)
    while d.textlength(name, font=nf) > SCREEN_W - x - 22 and nf.size > 18:
        nf = font(nf.size - 2)
    d.text((x, 232), name, font=nf, fill=TXT)

    d.text((x, 306), "分拣成功总数量", font=font(24), fill=DIM)
    d.text((x, 334), str(state.get("total", 0)), font=font(66), fill=OK)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def render_bigscreen_numpy(state: Dict) -> bytes:
    """无 PIL 时的降级渲染（ASCII 文案，只为不崩）。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return b""
    img = np.zeros((SCREEN_H, SCREEN_W, 3), np.uint8)
    img[:] = (24, 16, 12)
    cv2.rectangle(img, (0, 0), (SCREEN_W, 58), (215, 120, 0), -1)
    cv2.putText(img, "SMART SORTING", (22, 42), cv2.FONT_HERSHEY_SIMPLEX,
                1.0, (255, 255, 255), 2)
    cv2.putText(img, f"#{state.get('seq',0)}", (366, 180),
                cv2.FONT_HERSHEY_SIMPLEX, 2.0, (255, 255, 255), 4)
    cv2.putText(img, f"total {state.get('total',0)}", (366, 400),
                cv2.FONT_HERSHEY_SIMPLEX, 1.4, (120, 220, 0), 3)
    ok, enc = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return enc.tobytes() if ok else b""


# ============================================================================
# 3. 调试界面镜像：ffmpeg x11grab → MJPEG 分帧 → 广播
# ============================================================================

class JpegSplitter:
    """从连续的 MJPEG 字节流里切出完整 JPEG 帧。"""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data: bytes) -> List[bytes]:
        self.buf += data
        frames = []
        while True:
            start = self.buf.find(b"\xff\xd8\xff")
            if start < 0:
                if len(self.buf) > 1 << 20:
                    self.buf.clear()
                break
            end = self.buf.find(b"\xff\xd9", start + 3)
            if end < 0:
                if start > 0:
                    del self.buf[:start]
                break
            frames.append(bytes(self.buf[start:end + 2]))
            del self.buf[:end + 2]
        return frames


class MirrorService:
    """抓 :99 画面并推给所有 /ui 客户端。"""

    def __init__(self, display: str, width: int, height: int, fps: int,
                 quality: int):
        self.display = display
        self.width = width
        self.height = height
        self.fps = fps
        self.quality = quality
        self._clients: Set[WSSocket] = set()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._running = True
        self._last: bytes = b""
        self._paused = threading.Event()
        self._display_ready = False
        self._last_probe = 0.0
        self._enc_lock = threading.Lock()

    # -- 虚拟显示可用性 ----------------------------------------------------
    def display_alive(self) -> bool:
        """:99 是否可用（Xvfb 没起时不要空转 ffmpeg）。"""
        now = time.time()
        if now - self._last_probe < 3.0:
            return self._display_ready
        self._last_probe = now
        try:
            env = dict(os.environ, DISPLAY=self.display)
            r = subprocess.run(["xdpyinfo"], capture_output=True, timeout=5,
                               env=env)
            self._display_ready = r.returncode == 0
        except Exception:
            self._display_ready = False
        return self._display_ready

    # -- 客户端 ------------------------------------------------------------
    def add(self, ws: WSSocket) -> None:
        with self._lock:
            self._clients.add(ws)
        print(f"[ui] + client {ws.addr} 共 {len(self._clients)}")
        if self._last:
            try:
                ws.send_binary(self._last)
            except WSClosed:
                self.drop(ws)
        self.ensure_encoder()

    def drop(self, ws: WSSocket) -> None:
        with self._lock:
            self._clients.discard(ws)
        ws.close()
        print(f"[ui] - client {ws.addr} 剩 {len(self._clients)}")

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def broadcast(self, jpeg: bytes) -> None:
        self._last = jpeg
        dead = []
        with self._lock:
            targets = list(self._clients)
        for ws in targets:
            try:
                ws.send_binary(jpeg)
            except WSClosed:
                dead.append(ws)
        for ws in dead:
            self.drop(ws)

    # -- 编码 --------------------------------------------------------------
    def ensure_encoder(self) -> None:
        with self._enc_lock:
            if self._proc and self._proc.poll() is None:
                return
            if not shutil.which("ffmpeg"):
                print("[ui] ffmpeg 不存在，镜像不可用")
                return
            if not self.display_alive():
                # :99 未就绪：稍后由 pump 重试，避免日志刷屏
                return
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "x11grab", "-draw_mouse", "1",
                "-framerate", str(self.fps),
                "-video_size", f"{self.width}x{self.height}",
                "-i", self.display,
                "-c:v", "mjpeg", "-q:v", str(self.quality),
                "-f", "mjpeg", "pipe:1",
            ]
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=1 << 16)
            print(f"[ui] encoder 启动 pid={self._proc.pid} "
                  f"{self.width}x{self.height}@{self.fps}fps")

    def capture_once(self) -> bytes:
        """单帧抓取（无客户端时的兜底/自检）。"""
        try:
            out = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-f", "x11grab", "-video_size",
                 f"{self.width}x{self.height}", "-i", self.display,
                 "-frames:v", "1", "-c:v", "mjpeg", "-q:v",
                 str(self.quality), "-f", "mjpeg", "pipe:1"],
                capture_output=True, timeout=12)
            return out.stdout if out.returncode == 0 else b""
        except Exception:
            return b""

    def pump(self) -> None:
        splitter = JpegSplitter()
        backoff = 1.0
        idle_since = 0.0
        while self._running:
            # 无人观看时关掉 ffmpeg，把 CPU 让给视觉推理
            if self.client_count() == 0:
                if self._proc is not None:
                    if idle_since == 0.0:
                        idle_since = time.time()
                    elif time.time() - idle_since > 2.0:
                        self._stop_encoder()
                        splitter = JpegSplitter()
                        print("[ui] 无客户端，暂停编码器")
                        idle_since = 0.0
                time.sleep(0.5)
                continue
            idle_since = 0.0

            proc = self._proc
            if proc is None or proc.stdout is None:
                if not self.display_alive():
                    time.sleep(3.0)
                    continue
                self.ensure_encoder()
                if self._proc is None:
                    time.sleep(backoff)
                    backoff = min(backoff * 1.5, 15.0)
                    continue
                backoff = 1.0
                continue
            try:
                chunk = proc.stdout.read(1 << 16)
            except Exception:
                chunk = b""
            if not chunk:
                time.sleep(1.0)
                self._stop_encoder()
                splitter = JpegSplitter()
                continue
            for frame in splitter.feed(chunk):
                self.broadcast(frame)

    def _stop_encoder(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=3)
            except Exception:
                pass
            self._proc = None

    def stop(self) -> None:
        self._running = False
        self._stop_encoder()


# ============================================================================
# 4. X11 输入注入（XTest，ctypes，无额外依赖）
# ============================================================================

class XInputInjector:
    """把浏览器的鼠标/键盘事件注入到 :99。"""

    _SPECIAL = {
        "Enter": "Return", "Backspace": "BackSpace", "Tab": "Tab",
        "Escape": "Escape", "Delete": "Delete", "Home": "Home",
        "End": "End", "PageUp": "Prior", "PageDown": "Next",
        "ArrowLeft": "Left", "ArrowRight": "Right",
        "ArrowUp": "Up", "ArrowDown": "Down",
        "Shift": "Shift_L", "Control": "Control_L", "Alt": "Alt_L",
        "Meta": "Super_L", "CapsLock": "Caps_Lock",
        " ": "space",
    }

    def __init__(self, display: str):
        self.display_name = display
        self.lock = threading.Lock()
        self.ok = False
        self.dpy = None
        try:
            self.xlib = ctypes.CDLL("libX11.so.6")
            self.xtst = ctypes.CDLL("libXtst.so.6")
            self.xlib.XOpenDisplay.restype = ctypes.c_void_p
            self.xlib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            self.xlib.XFlush.argtypes = [ctypes.c_void_p]
            self.xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]
            self.xlib.XStringToKeysym.argtypes = [ctypes.c_char_p]
            self.xlib.XStringToKeysym.restype = ctypes.c_ulong
            self.xlib.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            self.xlib.XKeysymToKeycode.restype = ctypes.c_uint
            self.xlib.XKeycodeToKeysym.argtypes = [
                ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int]
            self.xlib.XKeycodeToKeysym.restype = ctypes.c_ulong
            self.xtst.XTestFakeMotionEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_ulong]
            self.xtst.XTestFakeButtonEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            self.xtst.XTestFakeKeyEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
            self.dpy = self.xlib.XOpenDisplay(display.encode())
            self.ok = bool(self.dpy)
        except Exception as exc:      # pragma: no cover
            print(f"[input] XTest 初始化失败: {exc}")
        print(f"[input] display={display} ready={self.ok}")

    # -- 内部 --------------------------------------------------------------
    def _flush(self):
        self.xlib.XFlush(self.dpy)

    def _keysym(self, name: str) -> int:
        return int(self.xlib.XStringToKeysym(name.encode("utf-8")))

    def _keycode(self, keysym: int) -> int:
        return int(self.xlib.XKeysymToKeycode(self.dpy, keysym))

    # -- 对外 --------------------------------------------------------------
    def move(self, x: int, y: int) -> None:
        if not self.ok:
            return
        with self.lock:
            self.xtst.XTestFakeMotionEvent(self.dpy, 0, int(x), int(y), 0)
            self._flush()

    def button(self, btn: int, down: bool) -> None:
        if not self.ok:
            return
        with self.lock:
            self.xtst.XTestFakeButtonEvent(self.dpy, int(btn), 1 if down else 0, 0)
            self._flush()

    def wheel(self, up: bool, times: int = 1) -> None:
        if not self.ok:
            return
        btn = 4 if up else 5
        with self.lock:
            for _ in range(max(1, min(times, 10))):
                self.xtst.XTestFakeButtonEvent(self.dpy, btn, 1, 0)
                self.xtst.XTestFakeButtonEvent(self.dpy, btn, 0, 0)
            self._flush()

    def key(self, name: str, mods: Optional[List[str]] = None) -> None:
        """按下并释放一个键；mods 为同时按住的修饰键列表。"""
        if not self.ok:
            return
        ks_name = self._SPECIAL.get(name, name)
        keysym = self._keysym(ks_name)
        if not keysym and len(name) == 1:
            keysym = self._keysym(name)
        if not keysym:
            return
        kc = self._keycode(keysym)
        if not kc:
            return
        mod_codes = []
        for m in (mods or []):
            mks = self._keysym(self._SPECIAL.get(m, m))
            mkc = self._keycode(mks) if mks else 0
            if mkc:
                mod_codes.append(mkc)
        with self.lock:
            for mkc in mod_codes:
                self.xtst.XTestFakeKeyEvent(self.dpy, mkc, 1, 0)
            self.xtst.XTestFakeKeyEvent(self.dpy, kc, 1, 0)
            self.xtst.XTestFakeKeyEvent(self.dpy, kc, 0, 0)
            for mkc in reversed(mod_codes):
                self.xtst.XTestFakeKeyEvent(self.dpy, mkc, 0, 0)
            self._flush()

    def type_text(self, text: str) -> None:
        """整段文本输入。

        中文/长文本走「写剪贴板 → Ctrl+V」最可靠（xdotool type 逐键合成
        在 250ms 级延迟下仍会丢字）；纯 ASCII 短文本直接 xdotool type。
        """
        if not text:
            return
        env = dict(os.environ, DISPLAY=self.display_name)

        # 含非 ASCII，或长度较大 → 剪贴板粘贴
        non_ascii = any(ord(c) > 127 for c in text)
        if non_ascii or len(text) > 24:
            pasted = ((shutil.which("xclip") and
                       self._paste_via_clipboard(text, env))
                      or (shutil.which("xdotool") and
                          self._type_via_xdotool(text, env)))
            if pasted:
                return

        if shutil.which("xdotool"):
            self._type_via_xdotool(text, env)
            return

        for ch in text:
            self.key(ch)

    def _type_via_xdotool(self, text: str, env: Dict[str, str]) -> bool:
        """逐键合成输入；对中文可能丢字，仅作兜底。"""
        try:
            for i in range(0, len(text), 100):
                subprocess.run(
                    ["xdotool", "type", "--clearmodifiers", "--delay", "80",
                     text[i:i + 100]],
                    env=env, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=30)
            return True
        except Exception as exc:
            print(f"[input] xdotool type 失败: {exc}")
            return False

    def _paste_via_clipboard(self, text: str, env: Dict[str, str]) -> bool:
        """把 text 放进 X 剪贴板，确认可读回后再发 Ctrl+V。"""
        try:
            # 先清掉可能残留的旧持有者，避免读到上一次的内容
            subprocess.run(["pkill", "-f", "xclip -selection clipboard"],
                           capture_output=True, timeout=5)
            time.sleep(0.15)
            # xclip 会 fork 后常驻持有选区，communicate 返回即表示已写入
            p = subprocess.Popen(["xclip", "-selection", "clipboard"],
                                 stdin=subprocess.PIPE, env=env,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            p.communicate(text.encode("utf-8"), timeout=5)

            # 确认剪贴板真的可读回（高负载下需要多等几轮）
            want = text
            got = ""
            for _ in range(12):
                time.sleep(0.12)
                try:
                    r = subprocess.run(
                        ["xclip", "-selection", "clipboard", "-o"],
                        env=env, capture_output=True, timeout=3)
                    got = r.stdout.decode("utf-8", "replace")
                except Exception:
                    got = ""
                if got == want:
                    break
            if got != want:
                print(f"[input] 剪贴板未就绪（读回 {got[:20]!r}），改用逐键输入")
                return False

            # 释放可能按住的键，再发 Ctrl+V
            subprocess.run(["xdotool", "key", "--clearmodifiers",
                            "ctrl+v"], env=env, capture_output=True,
                           timeout=8)
            return True
        except Exception as exc:
            print(f"[input] 剪贴板粘贴失败: {exc}")
            return False


# ============================================================================
# 5. 主服务
# ============================================================================

class RemoteServer:
    def __init__(self, host: str, port: int, ui_display: str,
                 ui_size: Tuple[int, int], fps: int, quality: int):
        self.host = host
        self.port = port
        self.ui_display = ui_display
        self.ui_size = ui_size
        self.state = ScreenState()
        self.cjk_font = find_cjk_font()
        self.screen_clients: Set[WSSocket] = set()
        self.screen_lock = threading.Lock()
        self.mirror = MirrorService(ui_display, ui_size[0], ui_size[1],
                                    fps, quality)
        self.injector = XInputInjector(ui_display)
        self._running = True
        self._dirty = threading.Event()
        self._dirty.set()
        self._last_screen_jpeg = b""

    # -- 大屏 --------------------------------------------------------------
    def add_screen_client(self, ws: WSSocket) -> None:
        with self.screen_lock:
            self.screen_clients.add(ws)
        self._dirty.set()   # 新观众连入立即置脏，保证首帧是最新画面（空载跳过的兜底）
        print(f"[screen] + client {ws.addr}")
        try:
            ws.send_json({"type": "state", **self.state.public()})
            if self._last_screen_jpeg:
                ws.send_binary(self._last_screen_jpeg)
        except WSClosed:
            self.drop_screen_client(ws)

    def drop_screen_client(self, ws: WSSocket) -> None:
        with self.screen_lock:
            self.screen_clients.discard(ws)
        ws.close()
        print(f"[screen] - client {ws.addr}")

    def broadcast_screen_text(self, obj) -> None:
        msg = json.dumps(obj, ensure_ascii=False)
        with self.screen_lock:
            targets = list(self.screen_clients)
        dead = []
        for ws in targets:
            try:
                ws.send_text(msg)
            except WSClosed:
                dead.append(ws)
        for ws in dead:
            self.drop_screen_client(ws)

    def broadcast_screen_frame(self, jpeg: bytes) -> None:
        if not jpeg:
            return
        self._last_screen_jpeg = jpeg
        with self.screen_lock:
            targets = list(self.screen_clients)
        dead = []
        for ws in targets:
            try:
                ws.send_binary(jpeg)
            except WSClosed:
                dead.append(ws)
        for ws in dead:
            self.drop_screen_client(ws)

    def screen_render_loop(self) -> None:
        # 空载节能：无 WebSocket 观众且本轮不是被“状态变化”唤醒时，跳过重绘。
        # 依据：broadcast_screen_frame 只推给 self.screen_clients；物理屏 :0 由
        # x5_bigscreen.service 独立绘制，与这里无关。
        # 帧率不变：有客户端时两者皆为假，每轮（≤1s）照旧渲染并推送。
        while self._running:
            try:
                signaled = self._dirty.wait(timeout=1.0)
                self._dirty.clear()
                with self.screen_lock:
                    has_clients = bool(self.screen_clients)
                if not has_clients and not signaled:
                    continue                      # 空载：不渲染、不推送
                snap = self.state.snapshot()
                jpeg = None
                if snap.get("frame") and os.path.exists(FRAME_FILE):
                    jpeg = _frame_file_to_jpeg(FRAME_FILE, SCREEN_W, SCREEN_H)
                if not jpeg:
                    jpeg = render_bigscreen(snap, self.cjk_font)
                self.broadcast_screen_frame(jpeg)
            except Exception:
                traceback.print_exc()
                time.sleep(0.5)

    def apply_state(self, msg: Dict) -> None:
        def as_int(v, default=0):
            try:
                return int(v)
            except (TypeError, ValueError):
                return default

        raw_frame = msg.get("frame")
        if msg.get("cmd") == "frame" or raw_frame:
            try:
                png = base64.b64decode(str(raw_frame or "").split(",", 1)[-1])
                self.state.update_frame(
                    png,
                    seq=as_int(msg.get("seq"), 0),
                    name=str(msg.get("name") or "--"),
                    total=as_int(msg.get("total"), 0),
                    stage=str(msg.get("stage") or "分拣中"),
                    color=str(msg.get("color") or ""),
                )
            except Exception as exc:
                print(f"[screen] 忽略无效 frame 推送: {exc}")
                return
            self._dirty.set()
            self.broadcast_screen_text({"type": "state", **self.state.public()})
            return

        self.state.update(
            seq=as_int(msg.get("seq"), 0),
            name=str(msg.get("name") or "--"),
            total=as_int(msg.get("total"), 0),
            image=str(msg.get("image") or ""),
            stage=str(msg.get("stage") or "分拣中"),
            color=str(msg.get("color") or ""),
        )
        self._dirty.set()
        self.broadcast_screen_text({"type": "state", **self.state.public()})

    # -- 请求分发 ----------------------------------------------------------
    def handle_conn(self, conn: socket.socket, addr) -> None:
        try:
            req = http_read_request(conn)
            if req is None:
                conn.close()
                return
            path, headers, body_head = req
            route = path.split("?", 1)[0].rstrip("/") or "/"
            qs = path.split("?", 1)[1] if "?" in path else ""

            if headers.get("upgrade", "").lower() == "websocket":
                if not ws_upgrade(conn, headers):
                    conn.close()
                    return
                ws = WSSocket(conn, addr, route)
                if route in ("/ui", "/ui/ws", "/mirror"):
                    self.serve_ui_socket(ws)
                elif route in ("/screen", "/screen/ws", "/bigscreen"):
                    self.serve_screen_socket(ws)
                else:
                    ws.close()
                return

            # 普通 HTTP
            if route == "/api/screen":
                self.serve_state_api(conn, headers, body_head)
                return
            if route == "/api/state":
                http_respond(conn, json.dumps(
                    {"ok": True, **self.state.public()},
                    ensure_ascii=False).encode(), "application/json")
                return
            if route == "/healthz":
                http_respond(conn, json.dumps({
                    "ok": True,
                    "ui_display": self.ui_display,
                    "ui_display_alive": self.mirror.display_alive(),
                    "ui_clients": self.mirror.client_count(),
                    "screen_clients": len(self.screen_clients),
                    "screen_state": self.state.public(),
                }).encode(), "application/json")
                return
            if route == "/screen":
                http_respond(conn, PAGE_SCREEN.encode(), "text/html; charset=utf-8")
                return
            if route in ("/ui", "/mirror"):
                http_respond(conn, PAGE_UI.encode(), "text/html; charset=utf-8")
                return
            if route == "/":
                http_respond(conn, PAGE_INDEX.encode(), "text/html; charset=utf-8")
                return
            if route == "/favicon.ico":
                http_respond(conn, b"", "image/x-icon", "204 No Content")
                return
            http_respond(conn, b"not found", "text/plain; charset=utf-8", "404 Not Found")
        except Exception:
            traceback.print_exc()
            try:
                conn.close()
            except OSError:
                pass

    def serve_state_api(self, conn: socket.socket, headers: Dict[str, str],
                        body_head: bytes) -> None:
        """POST /api/screen —— 无 WebSocket 时的状态推送通道。"""
        want = 0
        try:
            want = int(headers.get("content-length", "0") or 0)
        except ValueError:
            want = 0
        data = bytearray(body_head)
        conn.settimeout(8.0)
        while len(data) < want and len(data) < (8 << 20):
            try:
                chunk = conn.recv(min(1 << 20, want - len(data)))
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        try:
            msg = json.loads(bytes(data).decode("utf-8") or "{}")
        except Exception:
            msg = {}
        self.apply_state(msg if isinstance(msg, dict) else {})
        http_respond(conn, b'{"ok":true}', "application/json")

    def serve_screen_socket(self, ws: WSSocket) -> None:
        self.add_screen_client(ws)
        try:
            while self._running and ws.alive:
                opcode, payload = ws.recv_frame()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    ws.send_frame(0xA, payload)
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                cmd = msg.get("cmd")
                if cmd in ("show", "frame") or msg.get("frame"):
                    self.apply_state(msg)
                elif cmd == "get":
                    ws.send_json({"type": "state", **self.state.public()})
                elif cmd in ("open_ui", "close_ui", "restart_ui"):
                    subprocess.Popen(["/usr/local/bin/x5_remote_ctl", cmd],
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        except (WSClosed, OSError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            self.drop_screen_client(ws)

    def serve_ui_socket(self, ws: WSSocket) -> None:
        self.mirror.add(ws)
        try:
            ws.send_json({"type": "hello", "w": self.ui_size[0],
                          "h": self.ui_size[1], "display": self.ui_display})
            while self._running and ws.alive:
                opcode, payload = ws.recv_frame()
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    ws.send_frame(0xA, payload)
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                self.on_ui_event(msg)
        except (WSClosed, OSError):
            pass
        except Exception:
            traceback.print_exc()
        finally:
            self.mirror.drop(ws)

    def on_ui_event(self, msg: Dict) -> None:
        ev = msg.get("ev")
        w, h = self.ui_size
        if ev == "move":
            self.injector.move(int(msg.get("x", 0) * w), int(msg.get("y", 0) * h))
        elif ev == "down":
            btn = int(msg.get("btn", 1))
            self.injector.move(int(msg.get("x", 0) * w), int(msg.get("y", 0) * h))
            self.injector.button(btn, True)
        elif ev == "up":
            self.injector.button(int(msg.get("btn", 1)), False)
        elif ev == "click":
            self.injector.move(int(msg.get("x", 0) * w), int(msg.get("y", 0) * h))
            self.injector.button(int(msg.get("btn", 1)), True)
            self.injector.button(int(msg.get("btn", 1)), False)
        elif ev == "wheel":
            self.injector.wheel(bool(msg.get("up", True)),
                                int(msg.get("n", 1)))
        elif ev == "key":
            self.injector.key(str(msg.get("key", "")),
                              msg.get("mods") or [])
        elif ev == "text":
            self.injector.type_text(str(msg.get("text", "")))
        elif ev == "cmd":
            subprocess.Popen(["/usr/local/bin/x5_remote_ctl",
                              str(msg.get("cmd", "restart_ui"))],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)

    # -- 主循环 ------------------------------------------------------------
    def serve_forever(self) -> None:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self.host, self.port))
        srv.listen(24)
        print(f"[server] http://{self.host}:{self.port}/  "
              f"(/screen 大屏, /ui 调试界面)")

        threading.Thread(target=self.screen_render_loop, daemon=True).start()
        threading.Thread(target=self.mirror.pump, daemon=True).start()

        while self._running:
            try:
                conn, addr = srv.accept()
            except OSError:
                break
            threading.Thread(target=self.handle_conn, args=(conn, addr),
                             daemon=True).start()
        srv.close()


# ============================================================================
# 6. 物理屏大屏窗口（仅显示，无控件）
# ============================================================================

def prepare_physical_display(display: str, width: int, height: int) -> None:
    """物理屏铺满前的环境准备（开机/重连都要跑一次）。

    三个会直接毁掉比赛的坑:
      1. framebuffer 比屏幕大 → 鼠标移到右下角时 Xorg 平移画面，大屏滑走；
      2. DPMS 默认 600s 关屏 → 比赛中途黑屏；
      3. 屏保/blank → 同上。
    """
    def sh(args, timeout=10):
        try:
            subprocess.run(args, env=dict(os.environ, DISPLAY=display),
                           capture_output=True, timeout=timeout)
            return True
        except Exception:
            return False

    if not shutil.which("xrandr"):
        return
    # 1) 先把 CRTC 切到原生模式，再把 framebuffer 收回到同样大小
    sh(["xrandr", "--output", "HDMI-1", "--mode", f"{width}x{height}"])
    sh(["xrandr", "--fb", f"{width}x{height}"])
    # 2) 禁用屏保与 DPMS
    #    顺序很重要: `xset dpms force on` 会重新启用 DPMS，所以必须先 force on
    sh(["xset", "dpms", "force", "on"])
    sh(["xset", "s", "off"])
    sh(["xset", "s", "noblank"])
    sh(["xset", "-dpms"])
    print(f"[bigscreen] 显示准备完成 {display} → {width}x{height}，已禁用屏保/DPMS")


def run_bigscreen_window(display: str, fullscreen: bool = True) -> None:
    import tkinter as tk
    from PIL import Image, ImageTk

    os.environ["DISPLAY"] = display
    cjk = find_cjk_font()

    # 关键：先整理显示环境，再建窗，保证窗口尺寸 == 屏幕尺寸
    prepare_physical_display(display, SCREEN_W, SCREEN_H)

    root = tk.Tk()
    root.title("智能分拣 · 分拣信息")
    root.configure(bg="#0c1018")
    root.geometry(f"{SCREEN_W}x{SCREEN_H}+0+0")
    if fullscreen:
        root.attributes("-fullscreen", True)
    root.attributes("-topmost", True)
    try:
        root.configure(cursor="none")
    except Exception:
        pass

    lbl = tk.Label(root, bg="#0c1018", bd=0, highlightthickness=0)
    lbl.pack(fill="both", expand=True)
    holder: Dict[str, object] = {"img": None}
    last_sig = [None]
    geo = {"w": SCREEN_W, "h": SCREEN_H}

    def on_resize(ev):
        # 窗口尺寸变了（显示模式切换等）→ 按新尺寸重画，保证铺满
        if ev.width > 1 and ev.height > 1:
            if (ev.width, ev.height) != (geo["w"], geo["h"]):
                geo["w"], geo["h"] = ev.width, ev.height
                last_sig[0] = None
                refresh()

    lbl.bind("<Configure>", on_resize)

    def refresh():
        try:
            data = {"seq": 0, "name": "等待分拣", "total": 0,
                    "stage": "待机", "image": "", "frame": False}
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    data.update(json.load(f))
            w, h = geo["w"], geo["h"]
            if data.get("frame") and os.path.exists(FRAME_FILE):
                fstat = os.stat(FRAME_FILE)
                sig = ("frame", fstat.st_mtime_ns, fstat.st_size, w, h)
                if sig != last_sig[0]:
                    with Image.open(FRAME_FILE) as im:
                        pic = _fit_image(im, w, h)
                    tkimg = ImageTk.PhotoImage(pic)
                    holder["img"] = tkimg
                    lbl.configure(image=tkimg)
                    last_sig[0] = sig
            else:
                # 货物图片单独落盘，这里读文件（而不是 JSON 里的 base64）
                img_stat = None
                if os.path.exists(IMAGE_FILE):
                    try:
                        img_stat = os.stat(IMAGE_FILE)
                        with open(IMAGE_FILE, "rb") as f:
                            data["image"] = base64.b64encode(f.read()).decode()
                    except OSError:
                        img_stat = None
                sig = ("show", data.get("seq"), data.get("name"), data.get("total"),
                       data.get("stage"), w, h,
                       img_stat.st_mtime if img_stat else 0)
                if sig != last_sig[0]:
                    last_sig[0] = sig
                    jpeg = render_bigscreen(data, cjk)
                    if jpeg:
                        pic = Image.open(io.BytesIO(jpeg))
                        # 800x480 原生尺寸时是 1:1 不缩放；其它分辨率按比例铺满
                        if pic.size != (w, h):
                            pic = pic.resize((w, h), Image.LANCZOS)
                        tkimg = ImageTk.PhotoImage(pic)
                        holder["img"] = tkimg
                        lbl.configure(image=tkimg)
        except Exception:
            pass
        root.after(250, refresh)

    root.protocol("WM_DELETE_WINDOW", root.destroy)
    refresh()
    root.mainloop()


# ============================================================================
# 7. 内嵌网页
# ============================================================================

PAGE_INDEX = """<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RDK X5 · 智能分拣远程</title>
<style>
 body{margin:0;background:#12151c;color:#e8ecf4;font-family:system-ui,"Noto Sans CJK SC",sans-serif;
      display:flex;min-height:100vh;align-items:center;justify-content:center}
 .wrap{max-width:760px;padding:32px;width:100%}
 h1{font-size:26px;margin:0 0 6px}
 p{color:#9aa4b6;line-height:1.7;margin:8px 0 24px}
 a.card{display:block;text-decoration:none;color:inherit;background:#1b2130;border:1px solid #2b3448;
        border-radius:14px;padding:20px 22px;margin-bottom:14px;transition:.15s}
 a.card:hover{background:#212a3d;border-color:#3d6fd4}
 .t{font-size:19px;font-weight:600;margin-bottom:6px}
 .d{color:#9aa4b6;font-size:14px}
 code{background:#0e1219;padding:2px 7px;border-radius:6px;color:#7fd4a0}
</style></head><body><div class="wrap">
<h1>RDK X5 · 智能分拣远程通道</h1>
<p>比赛大屏只显示分拣信息；调试与比赛操作界面全部走远程，不在物理屏出现。</p>
<a class="card" href="/ui"><div class="t">① 调试 / 比赛操作界面</div>
<div class="d">1280×820 镜像，可直接用鼠标键盘操作（按 F11 全屏，Esc 退出全屏）</div></a>
<a class="card" href="/screen"><div class="t">② 分拣成功页（大屏预览）</div>
<div class="d">800×480，与物理屏内容完全一致，用于本机监看</div></a>
<a class="card" href="/api/state"><div class="t">③ 状态接口</div>
<div class="d"><code>GET /api/state</code> 读取当前分拣信息</div></a>
</div></body></html>"""


PAGE_SCREEN = """<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><title>分拣成功页 · 预览</title>
<style>
 html,body{margin:0;height:100%;background:#000;overflow:hidden}
 #wrap{width:100vw;height:100vh;display:flex;align-items:center;justify-content:center}
 img{width:100%;height:100%;object-fit:contain;image-rendering:auto}
 #dot{position:fixed;right:10px;top:8px;font:12px system-ui;color:#5c6a80}
</style></head><body>
<div id="wrap"><img id="v" alt=""></div><div id="dot">连接中…</div>
<script>
const img=document.getElementById('v'), dot=document.getElementById('dot');
let url=URL.createObjectURL(new Blob([]));
function connect(){
  const ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/screen');
  ws.binaryType='blob';
  ws.onopen=()=>{dot.textContent='已连接';};
  ws.onmessage=e=>{
    if(typeof e.data==='string'){ try{const m=JSON.parse(e.data);
      if(m.type==='state'){document.title='分拣信息 · '+(m.name||'');}}catch(_){}}
    else{ const old=img.src; img.src=URL.createObjectURL(e.data);
          if(old&&old.startsWith('blob:')) setTimeout(()=>URL.revokeObjectURL(old),3000); }
  };
  ws.onclose=()=>{dot.textContent='断开，3s 重连';setTimeout(connect,3000);};
  ws.onerror=()=>{try{ws.close()}catch(_){}};
}
connect();
</script></body></html>"""


PAGE_UI = """<!doctype html><html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>RDK X5 · 调试界面</title>
<style>
 html,body{margin:0;height:100%;background:#0b0e14;overflow:hidden;
   font-family:system-ui,"Noto Sans CJK SC",sans-serif;color:#e8ecf4}
 #stage{position:absolute;inset:0 0 44px 0;display:flex;align-items:center;justify-content:center}
 #view{max-width:100%;max-height:100%;object-fit:contain;cursor:default;
       box-shadow:0 0 0 1px #223;background:#000}
 #bar{position:absolute;left:0;right:0;bottom:0;height:44px;display:flex;gap:8px;
      align-items:center;padding:0 10px;background:#141a24;border-top:1px solid #223}
 #bar .sp{flex:1}
 button,input{font:13px system-ui;background:#1d2636;color:#dfe6f2;border:1px solid #2c3a52;
   border-radius:8px;padding:7px 12px;cursor:pointer}
 button:hover{background:#25324a}
 input{background:#0f141d;cursor:text;min-width:200px}
 #st{color:#8fa0b8;font-size:12px}
 kbd{background:#0f141d;border:1px solid #2c3a52;border-radius:5px;padding:1px 5px;font-size:11px}
</style></head><body>
<div id="stage"><img id="view" alt="调试界面镜像"></div>
<div id="bar">
  <span id="st">连接中…</span>
  <span class="sp"></span>
  <input id="txt" placeholder="在此输入文字后回车 → 远端输入框">
  <button id="btnFs">全屏 (F11)</button>
  <button id="btnUi">打开/重启调试界面</button>
  <button id="btnCl">关闭调试界面</button>
  <span style="color:#6b7a90;font-size:11px">Ctrl+Alt+Del 可发送</span>
</div>
<script>
const view=document.getElementById('view'), st=document.getElementById('st');
let ws=null, connected=false, W=1280, H=820;
let urlCur='';
function setStatus(t,ok){ st.textContent=t; st.style.color = ok? '#7fd4a0':'#e07a7a'; }
function connect(){
  ws=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/ui');
  ws.binaryType='blob';
  ws.onopen=()=>{connected=true; setStatus('已连接',true);};
  ws.onclose=()=>{connected=false; setStatus('断开，2s 重连',false); setTimeout(connect,2000);};
  ws.onmessage=e=>{
    if(typeof e.data==='string'){
      try{const m=JSON.parse(e.data); if(m.type==='hello'){W=m.w;H=m.h;}}catch(_){}
      return;
    }
    const u=URL.createObjectURL(e.data);
    view.src=u; if(urlCur) URL.revokeObjectURL(urlCur); urlCur=u;
  };
}
function send(o){ if(ws&&connected){ ws.send(JSON.stringify(o)); } }
function norm(ev){
  const r=view.getBoundingClientRect();
  // object-fit: contain —— 反算黑边
  const scale=Math.min(r.width/W, r.height/H);
  const dw=W*scale, dh=H*scale;
  const ox=r.left+(r.width-dw)/2, oy=r.top+(r.height-dh)/2;
  const x=(ev.clientX-ox)/dw, y=(ev.clientY-oy)/dh;
  return {x:Math.min(1,Math.max(0,x)), y:Math.min(1,Math.max(0,y))};
}
let downBtn=0, lastMove=0;
view.addEventListener('mousemove',ev=>{
  const now=performance.now(); if(now-lastMove<33) return; lastMove=now;
  const p=norm(ev); send({ev:'move',x:p.x,y:p.y});
});
view.addEventListener('mousedown',ev=>{
  ev.preventDefault(); const p=norm(ev); downBtn=ev.button+1;
  send({ev:'down',x:p.x,y:p.y,btn:downBtn}); view.focus();
});
window.addEventListener('mouseup',ev=>{
  if(downBtn){ send({ev:'up',btn:downBtn}); downBtn=0; }
});
view.addEventListener('contextmenu',ev=>ev.preventDefault());
view.addEventListener('wheel',ev=>{
  ev.preventDefault(); send({ev:'wheel',up:ev.deltaY<0,n:Math.max(1,Math.min(5,Math.abs(ev.deltaY)/100|0))});
},{passive:false});
// 键盘：捕获常用键
const MODS=['Shift','Control','Alt','Meta'];
window.addEventListener('keydown',ev=>{
  if(ev.target.tagName==='INPUT') return;      // 输入框自己处理
  const key=normKey(ev.key);
  if(!key) return;
  ev.preventDefault();
  const mods=[]; if(ev.ctrlKey)mods.push('Control'); if(ev.shiftKey)mods.push('Shift');
  if(ev.altKey)mods.push('Alt'); if(ev.metaKey)mods.push('Meta');
  send({ev:'key',key:key,mods:mods});
});
function normKey(k){
  if(k.length===1) return k;
  const map={'Enter':'Enter','Backspace':'Backspace','Tab':'Tab','Escape':'Escape',
    'Delete':'Delete','Home':'Home','End':'End','PageUp':'PageUp','PageDown':'PageDown',
    'ArrowLeft':'ArrowLeft','ArrowRight':'ArrowRight','ArrowUp':'ArrowUp','ArrowDown':'ArrowDown',
    ' ':' ','Shift':'Shift','Control':'Control','Alt':'Alt','Meta':'Meta'};
  if(map[k]) return map[k];
  if(/^F([1-9]|1[0-2])$/.test(k)) return k;
  return null;
}
document.getElementById('txt').addEventListener('keydown',ev=>{
  if(ev.key==='Enter'){ const t=ev.target.value; if(t){send({ev:'text',text:t});} ev.target.value=''; ev.preventDefault(); }
});
document.getElementById('btnFs').onclick=()=>{ if(!document.fullscreenElement) document.documentElement.requestFullscreen(); else document.exitFullscreen(); };
document.getElementById('btnUi').onclick=()=>send({ev:'cmd',cmd:'restart_ui'});
document.getElementById('btnCl').onclick=()=>send({ev:'cmd',cmd:'close_ui'});
window.addEventListener('keydown',ev=>{ if(ev.key==='F11'){ ev.preventDefault();
  if(!document.fullscreenElement) document.documentElement.requestFullscreen(); else document.exitFullscreen(); }});
connect();
</script></body></html>"""


# ============================================================================
# 8. 入口
# ============================================================================

def main() -> None:
    ap = argparse.ArgumentParser(
        description="RDK X5 智能分拣：比赛大屏 + 调试界面远程化")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--ui-display", default=UI_DISPLAY)
    ap.add_argument("--ui-size", default=f"{UI_W}x{UI_H}")
    ap.add_argument("--fps", type=int, default=12)
    ap.add_argument("--quality", type=int, default=6,
                    help="MJPEG 质量 1(最好)~31(最差)")
    ap.add_argument("--bigscreen", default=None,
                    help="在指定 DISPLAY 上显示分拣大屏窗口，如 :0")
    ap.add_argument("--windowed", action="store_true")
    args = ap.parse_args()

    if args.bigscreen:
        run_bigscreen_window(args.bigscreen, fullscreen=not args.windowed)
        return

    w, h = (int(x) for x in args.ui_size.lower().split("x"))
    srv = RemoteServer(args.host, args.port, args.ui_display, (w, h),
                       args.fps, args.quality)

    def _stop(signum, frame):
        srv._running = False
        srv.mirror.stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    srv.serve_forever()


if __name__ == "__main__":
    main()
