"""
USB / UVC 摄像头 (OpenCV VideoCapture, Linux V4L2 优先)。

注册名: "uvc"。接口契约见 vision/interfaces.py 的 VisionCamera。
采集线程 / 掉线重连由 cameras/grabber.py 统一负责, 本类只负责"读一帧"。

跨平台说明 (RDK X5 / Linux 适配):
    Windows 上 DirectShow (CAP_DSHOW) 打开 USB 摄像头更快, 但 CAP_DSHOW 是
    Windows 专有后端, 在 Linux 下 cv2.VideoCapture(id, cv2.CAP_DSHOW) 必然
    返回 not opened。因此本模块按平台选择后端, 并保留多后端回退:
        Linux   : CAP_V4L2 -> CAP_GSTREAMER(若编译) -> CAP_ANY
        Windows : CAP_DSHOW -> CAP_MSMF -> CAP_ANY
        macOS   : CAP_AVFOUNDATION -> CAP_ANY
    每次尝试的后端名与失败原因都会记录在 ``last_error`` / ``backend_name`` 中,
    便于无硬件环境定位问题 (不要静默吞掉)。
"""

from __future__ import annotations
import os
import sys
import glob
import time
import math
import logging
import errno
import struct
import threading
from typing import Any, Dict, Tuple, Optional, List

try:
    import fcntl
except ImportError:  # 非 Linux 平台
    fcntl = None  # type: ignore[assignment]

import cv2
import numpy as np

from ..interfaces import CameraInfo, VisionCamera

logger = logging.getLogger(__name__)


# ==============================================================================
# 平台与后端探测
# ==============================================================================

IS_WINDOWS = sys.platform.startswith("win")
IS_LINUX = sys.platform.startswith("linux")
IS_DARWIN = sys.platform == "darwin"

# ==============================================================================
# V4L2 ioctl 控制层 (按 CID 工作, 不依赖控件名与外部包)
# ==============================================================================

VIDIOC_QUERYCTRL = 0xC0445624   # struct v4l2_queryctrl (68B)
VIDIOC_G_CTRL = 0xC008561B      # struct v4l2_control (8B)
VIDIOC_S_CTRL = 0xC008561C

V4L2_CTRL_FLAG_DISABLED = 0x0001
V4L2_CTRL_FLAG_INACTIVE = 0x0010

_QUERYCTRL_FMT = "<II32siiiiI2I"
_CTRL_FMT = "<Ii"

V4L2_CTRL_IDS: Dict[str, int] = {
    "brightness": 0x00980900,
    "contrast": 0x00980901,
    "saturation": 0x00980902,
    "hue": 0x00980903,
    "auto_wb": 0x0098090C,
    "gamma": 0x00980910,
    "gain": 0x00980913,
    "power_line_frequency": 0x00980918,
    "wb_temperature": 0x0098091A,
    "sharpness": 0x0098091B,
    "backlight_compensation": 0x0098091C,
    "exposure_auto": 0x009A0901,
    "exposure_absolute": 0x009A0902,
}

BASELINE_CONTROLS: Tuple[str, ...] = (
    "brightness",
    "contrast",
    "saturation",
    "hue",
    "gamma",
    "sharpness",
    "backlight_compensation",
)

_POWER_LINE_HZ_TO_MENU: Dict[int, int] = {0: 0, 50: 1, 60: 2}
_UNAVAILABLE_ERRNOS = (errno.ENOTTY, errno.ENOSYS, errno.EPERM, errno.EACCES)


def _clamp_control_value(meta: Dict[str, Any], value: float) -> int:
    """按 V4L2 min/max 夹紧并按 step (相对 min) 对齐为整数。"""
    lo = int(meta["min"])
    hi = int(meta["max"])
    step = int(meta.get("step") or 1)
    if step <= 0:
        step = 1
    v = int(round(float(value)))
    if v < lo:
        v = lo
    elif v > hi:
        v = hi
    aligned = lo + int(round((v - lo) / step)) * step
    if aligned > hi:
        aligned -= step
    if aligned < lo:
        aligned = lo
    return int(aligned)


def available_capture_backends() -> List[int]:
    """返回本机 OpenCV 实际编译进来的 VideoCapture 后端 (过滤掉不可用的)。"""
    names = [
        ("CAP_V4L2", getattr(cv2, "CAP_V4L2", None)),
        ("CAP_DSHOW", getattr(cv2, "CAP_DSHOW", None)),
        ("CAP_MSMF", getattr(cv2, "CAP_MSMF", None)),
        ("CAP_AVFOUNDATION", getattr(cv2, "CAP_AVFOUNDATION", None)),
        ("CAP_GSTREAMER", getattr(cv2, "CAP_GSTREAMER", None)),
        ("CAP_ANY", getattr(cv2, "CAP_ANY", 0)),
    ]
    backends: List[int] = []
    for _name, api in names:
        if api is not None and api not in backends:
            backends.append(api)
    return backends


def capture_backend_candidates() -> List[Tuple[int, str]]:
    """
    按当前平台给出 VideoCapture 后端的尝试顺序: [(apiPreference, 名称), ...]

    CAP_ANY 永远放在最后兜底 —— 交给 OpenCV 自选后端, 保证即使平台判断
    有误也仍有一次机会打开设备。
    """
    cands: List[Tuple[int, str]] = []

    def _add(name: str):
        api = getattr(cv2, name, None)
        if api is not None and all(api != a for a, _ in cands):
            cands.append((api, name))

    if IS_LINUX:
        _add("CAP_V4L2")
        _add("CAP_GSTREAMER")
    elif IS_WINDOWS:
        _add("CAP_DSHOW")
        _add("CAP_MSMF")
    elif IS_DARWIN:
        _add("CAP_AVFOUNDATION")

    _add("CAP_ANY")
    return cands


def list_video_devices() -> List[str]:
    """
    枚举本机可用的视频设备节点 (Linux 下扫描 /dev/video*)。

    Windows/macOS 没有设备节点概念, 返回空列表 (改用整数索引)。
    """
    if not IS_LINUX:
        return []
    try:
        return sorted(glob.glob("/dev/video*"))
    except OSError:
        return []


class BaseCamera(VisionCamera):
    """相机接口基类"""
    def open(self) -> bool:
        raise NotImplementedError
    def close(self):
        raise NotImplementedError
    def is_opened(self) -> bool:
        raise NotImplementedError
    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        raise NotImplementedError
    @property
    def frame_size(self) -> Tuple[int, int]:
        return (self.width, self.height)


class PhysicalCamera(BaseCamera):
    """
    真实物理 USB 摄像头 (跨平台)。

    device_id 可以是:
        int     —— 设备索引, 如 0 -> /dev/video0 (Linux) / 第 0 个摄像头 (Windows)
        str     —— 设备路径 (Linux), 如 "/dev/video0"

    backend 为 None 时按平台自动选择 (Linux -> CAP_V4L2, Windows -> CAP_DSHOW),
    也可显式传入 cv2.CAP_* 强制指定, 便于排障。

    长期稳定运行相关:
        - open() 会依次尝试多个后端, 全部失败才返回 False, 并把每次失败原因
          汇总到 last_error, 绝不会抛异常给调用方。
        - read() 连续失败达到 max_read_failures 次会自动重开设备 (一次),
          避免 USB 摄像头偶发掉线导致采集线程永久空转。
    """

    def __init__(self, device_id=0, width: int = 640, height: int = 480,
                 backend: Optional[int] = None, fps: Optional[int] = None,
                 fourcc: Optional[str] = None, max_read_failures: int = 30,
                 auto_reopen: bool = True, warmup_reads: int = 3):
        self.device_id = device_id
        self.width = width
        self.height = height
        self.backend_override = backend
        self.fps = fps
        self.fourcc = fourcc
        self.max_read_failures = max(1, int(max_read_failures))
        self.auto_reopen = auto_reopen
        self.warmup_reads = max(0, int(warmup_reads))

        self._cap: Optional[cv2.VideoCapture] = None
        self._ctrl_fd: Optional[int] = None
        self.capabilities: Optional[Dict[str, Optional[Dict[str, Any]]]] = None
        self._lock = threading.Lock()

        # ---- 诊断信息 (供日志 / 调试界面 / 实测证据使用) ----
        self.backend_name: str = ""
        self.backend_value: int = 0
        self.last_error: str = ""
        self.open_attempts: List[str] = []
        self._consecutive_read_failures: int = 0
        self._reopen_count: int = 0

    # -- 内部工具 ------------------------------------------------------------
    def _target(self):
        """把 device_id 归一化成 VideoCapture 可接受的形式。"""
        dev = self.device_id
        if isinstance(dev, str) and dev.isdigit():
            return int(dev)
        return dev

    def _ctrl_device_path(self) -> Optional[str]:
        """把 device_id 解析为 /dev/videoN 或原始设备路径。"""
        dev = getattr(self, "device_id", None)
        if isinstance(dev, bool) or dev is None:
            return None
        if isinstance(dev, int):
            return f"/dev/video{dev}"
        if isinstance(dev, str):
            if dev.isdigit():
                return f"/dev/video{int(dev)}"
            return dev or None
        return None

    def _has_v4l2_ctrl(self) -> bool:
        return getattr(self, "_ctrl_fd", None) is not None and fcntl is not None

    def _open_ctrl_fd_locked(self) -> None:
        self._close_ctrl_fd_locked()
        if not IS_LINUX or fcntl is None:
            return
        path = self._ctrl_device_path()
        if not path:
            return
        try:
            self._ctrl_fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            logger.info("无法打开 V4L2 控制节点 %s (%s), 退回 OpenCV 控制", path, exc)
            self._ctrl_fd = None

    def _close_ctrl_fd_locked(self) -> None:
        fd = getattr(self, "_ctrl_fd", None)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
            self._ctrl_fd = None

    def _ioctl_call(self, req: int, fmt: str, *args):
        fd = getattr(self, "_ctrl_fd", None)
        if fd is None or fcntl is None:
            raise OSError(errno.ENOTTY, "V4L2 ioctl unavailable")
        buf = bytearray(struct.pack(fmt, *args))
        ret = fcntl.ioctl(fd, req, buf, True)
        raw = ret if isinstance(ret, (bytes, bytearray)) and len(ret) == len(buf) else buf
        return struct.unpack(fmt, raw)

    def _g_ctrl_raw(self, cid: int) -> Optional[int]:
        try:
            _rid, value = self._ioctl_call(VIDIOC_G_CTRL, _CTRL_FMT, cid, 0)
            return int(value)
        except OSError:
            return None

    def _s_ctrl_raw(self, cid: int, value: int) -> bool:
        try:
            self._ioctl_call(VIDIOC_S_CTRL, _CTRL_FMT, cid, int(value))
            return True
        except OSError:
            return False

    def _query_ctrl_raw(self, cid: int) -> Optional[Dict[str, Any]]:
        fields = self._ioctl_call(
            VIDIOC_QUERYCTRL, _QUERYCTRL_FMT,
            cid, 0, b"", 0, 0, 0, 0, 0, 0, 0,
        )
        flags = int(fields[7])
        if flags & V4L2_CTRL_FLAG_DISABLED:
            return None
        return {
            "min": int(fields[3]),
            "max": int(fields[4]),
            "step": int(fields[5]),
            "default": int(fields[6]),
            "value": self._g_ctrl_raw(cid),
            "inactive": bool(flags & V4L2_CTRL_FLAG_INACTIVE),
        }

    def _get_ctrl_meta(self, name: str) -> Optional[Dict[str, Any]]:
        cid = V4L2_CTRL_IDS.get(name)
        if cid is None or not self._has_v4l2_ctrl():
            return None
        caps = getattr(self, "capabilities", None)
        if isinstance(caps, dict):
            return caps.get(name)
        try:
            return self._query_ctrl_raw(cid)
        except OSError:
            return None

    def _apply_properties(self, cap: cv2.VideoCapture):
        """设置期望的分辨率 / 帧率 / 像素格式; 全部非致命。"""
        if self.fourcc:
            try:
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self.fourcc))
            except Exception:
                pass
        if self.fps:
            try:
                cap.set(cv2.CAP_PROP_FPS, int(self.fps))
            except Exception:
                pass
        try:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(self.width))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(self.height))
        except Exception:
            pass
        # V4L2 默认缓存多帧会造成画面延迟累积, 尽量压到 1 帧
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

    def _probe_frame(self, cap: cv2.VideoCapture) -> bool:
        """打开后立刻读若干帧: 丢弃首帧 (曝光未稳定), 确认真的能出图。"""
        ok_any = False
        for _ in range(max(1, self.warmup_reads)):
            try:
                ok, frame = cap.read()
            except Exception:
                ok, frame = False, None
            if ok and frame is not None and getattr(frame, "size", 0) > 0:
                ok_any = True
        return ok_any

    # -- 生命周期 ------------------------------------------------------------
    def open(self) -> bool:
        with self._lock:
            self._release_locked()
            self.open_attempts = []
            self.last_error = ""
            self.backend_name = ""
            self.backend_value = 0
            self._consecutive_read_failures = 0

            target = self._target()
            candidates = (
                [(self.backend_override, f"CAP#{self.backend_override}")]
                if self.backend_override is not None
                else capture_backend_candidates()
            )

            for api, name in candidates:
                try:
                    cap = cv2.VideoCapture(target, api) if api is not None \
                        else cv2.VideoCapture(target)
                except Exception as e:  # 后端不被支持时 OpenCV 可能直接抛异常
                    self.open_attempts.append(f"{name}: 异常 {type(e).__name__}: {e}")
                    continue

                try:
                    opened = bool(cap.isOpened())
                except Exception:
                    opened = False

                if not opened:
                    self.open_attempts.append(f"{name}: 未打开 (isOpened=False)")
                    try:
                        cap.release()
                    except Exception:
                        pass
                    continue

                self._apply_properties(cap)

                if not self._probe_frame(cap):
                    self.open_attempts.append(f"{name}: 已打开但读不到有效帧")
                    try:
                        cap.release()
                    except Exception:
                        pass
                    continue

                self._cap = cap
                self.backend_name = name
                self.backend_value = api if api is not None else 0
                self._open_ctrl_fd_locked()
                self.probe_controls()

                # 用设备真实生效的分辨率覆盖配置值
                try:
                    real_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    real_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if real_w > 0 and real_h > 0:
                        self.width, self.height = real_w, real_h
                except Exception:
                    pass

                logger.info("摄像头已打开: device=%r backend=%s 分辨率=%dx%d",
                            self.device_id, name, self.width, self.height)
                return True

            if self.device_id is None:
                self.last_error = "未指定摄像头设备"
            elif not self.open_attempts:
                self.last_error = "当前 OpenCV 构建没有可用的 VideoCapture 后端"
            else:
                self.last_error = "; ".join(self.open_attempts)

            logger.warning("摄像头打开失败 device=%r -> %s", self.device_id, self.last_error)
            return False

    def _release_locked(self):
        self._close_ctrl_fd_locked()
        self.capabilities = None
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

    def close(self):
        with self._lock:
            self._release_locked()
            self.backend_name = ""
            self.backend_value = 0

    def is_opened(self) -> bool:
        cap = self._cap
        if cap is None:
            return False
        try:
            return bool(cap.isOpened())
        except Exception:
            return False

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        cap = self._cap
        if cap is None:
            ok, frame = False, None
        else:
            try:
                ok, frame = cap.read()
            except Exception as e:
                ok, frame = False, None
                logger.debug("读取帧异常: %s", e)

        if ok and frame is not None and getattr(frame, "size", 0) > 0:
            self._consecutive_read_failures = 0
            return True, frame

        self._consecutive_read_failures += 1

        # USB 摄像头偶发掉帧/掉线/初始未打开: 达到阈值后自动重试打开, 保持自愈能力
        if self.auto_reopen and self._consecutive_read_failures >= self.max_read_failures:
            self._consecutive_read_failures = 0
            self._reopen_count += 1
            logger.warning("连续读取失败 %d 次, 尝试重新打开摄像头 (第 %d 次重连)",
                           self.max_read_failures, self._reopen_count)
            self.open()

        return False, None

    # -- 诊断 ----------------------------------------------------------------
    @property
    def fps_measured(self) -> float:
        """实时测量读帧帧率 (阻塞约 1 秒), 用于自检与证据采集。"""
        if not self.is_opened():
            return 0.0
        start = time.time()
        count = 0
        while time.time() - start < 1.0:
            ok, _ = self.read()
            if ok:
                count += 1
        dt = time.time() - start
        return count / dt if dt > 0 else 0.0

    # -- 可选控制 (V4L2; 不同摄像头支持程度不同, 失败返回 False) ------------
    def set_exposure(self, exposure_us) -> bool:
        cap = self._cap
        if cap is None:
            return False
        try:
            if exposure_us is None:
                return bool(cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3))       # V4L2: 3 = 自动
            cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)                         # V4L2: 1 = 手动
            # V4L2 exposure_absolute 单位是 100us
            requested = float(exposure_us) / 100.0
            ok = cap.set(cv2.CAP_PROP_EXPOSURE, requested)
            return bool(ok) and cap.get(cv2.CAP_PROP_AUTO_EXPOSURE) == 1 and abs(cap.get(cv2.CAP_PROP_EXPOSURE) - requested) <= 0.5
        except Exception:
            return False
    def get_exposure_us(self):
        cap = self._cap
        if cap is None:
            return None
        try:
            actual = float(cap.get(cv2.CAP_PROP_EXPOSURE))
            return round(actual * 100) if actual > 0 else None
        except Exception:
            return None

    def probe_controls(self) -> Dict[str, Optional[Dict[str, Any]]]:
        """探测 V4L2 控制能力与范围/默认值, 并缓存到 self.capabilities。

        ioctl 不可用 (非 Linux / 控制节点打不开 / 全部 ENOTTY 等) 时把
        self.capabilities 设为 None (未知), 并返回全 None 字典表示不可探测。
        """
        empty: Dict[str, Optional[Dict[str, Any]]] = {name: None for name in V4L2_CTRL_IDS}
        if not self._has_v4l2_ctrl():
            self.capabilities = None
            return empty
        caps: Dict[str, Optional[Dict[str, Any]]] = {}
        saw_device_response = False
        for name, cid in V4L2_CTRL_IDS.items():
            try:
                caps[name] = self._query_ctrl_raw(cid)
                saw_device_response = True
            except OSError as exc:
                if exc.errno not in _UNAVAILABLE_ERRNOS:
                    saw_device_response = True
                caps[name] = None
        if not saw_device_response:
            self.capabilities = None
            return empty
        self.capabilities = caps
        return dict(caps)

    def get_control(self, name: str) -> Optional[int]:
        """按控件逻辑名读取当前 V4L2 整数值; 不支持或不可用返回 None。"""
        cid = V4L2_CTRL_IDS.get(name)
        if cid is None or not self._has_v4l2_ctrl():
            return None
        caps = getattr(self, "capabilities", None)
        if isinstance(caps, dict) and name in caps and caps[name] is None:
            return None
        return self._g_ctrl_raw(cid)

    def set_control(self, name: str, value) -> Tuple[bool, Optional[int]]:
        """按 min/max 夹紧并按 step 对齐后写入 V4L2 控件, 返回 (ok, readback)。"""
        cid = V4L2_CTRL_IDS.get(name)
        if cid is None or value is None or not self._has_v4l2_ctrl():
            return False, None
        meta = self._get_ctrl_meta(name)
        if meta is None:
            return False, None
        target = _clamp_control_value(meta, value)
        if not self._s_ctrl_raw(cid, target):
            return False, self._g_ctrl_raw(cid)
        rb = self._g_ctrl_raw(cid)
        caps = getattr(self, "capabilities", None)
        if isinstance(caps, dict) and rb is not None:
            if isinstance(caps.get(name), dict):
                caps[name]["value"] = rb
            if name == "exposure_auto" and isinstance(caps.get("exposure_absolute"), dict):
                caps["exposure_absolute"]["inactive"] = (rb != 1)
            elif name == "auto_wb" and isinstance(caps.get("wb_temperature"), dict):
                caps["wb_temperature"]["inactive"] = (rb == 1)
        return (rb == target), rb

    def set_gain(self, gain_db) -> Optional[bool]:
        caps = getattr(self, "capabilities", None)
        if isinstance(caps, dict) and "gain" in caps and caps["gain"] is None:
            return None
        if gain_db is None:
            return False
        if self._has_v4l2_ctrl():
            ok, _rb = self.set_control("gain", gain_db)
            return bool(ok)
        cap = self._cap
        if cap is None:
            return False
        try:
            return bool(cap.set(cv2.CAP_PROP_GAIN, float(gain_db)))
        except Exception:
            return False

    def set_white_balance(self, kelvin) -> bool:
        if self._has_v4l2_ctrl():
            caps = getattr(self, "capabilities", None)
            if kelvin is None:
                if isinstance(caps, dict) and "auto_wb" in caps and caps["auto_wb"] is None:
                    return False
                ok, rb = self.set_control("auto_wb", 1)
                return bool(ok and rb == 1)
            meta = self._get_ctrl_meta("wb_temperature")
            if meta is None:
                return False
            auto_meta = self._get_ctrl_meta("auto_wb")
            if auto_meta is not None:
                ok_auto, rb_auto = self.set_control("auto_wb", 0)
                if not (ok_auto and rb_auto == 0):
                    return False
            time.sleep(0.2)
            target = _clamp_control_value(meta, kelvin)
            lo, hi = int(meta["min"]), int(meta["max"])
            step = int(meta.get("step") or 1)
            if step <= 0:
                step = 1
            cur = self.get_control("wb_temperature")
            if cur == target:
                nudge = target + step if target + step <= hi else target - step
                if lo <= nudge <= hi and nudge != target:
                    self.set_control("wb_temperature", nudge)
            ok, rb = self.set_control("wb_temperature", target)
            if ok and rb == target:
                return True
            time.sleep(0.2)
            ok, rb = self.set_control("wb_temperature", target)
            return bool(ok and rb == target)
        cap = self._cap
        if cap is None:
            return False
        try:
            if kelvin is None:
                ok = bool(cap.set(cv2.CAP_PROP_AUTO_WB, 1))
                return ok and cap.get(cv2.CAP_PROP_AUTO_WB) == 1
            ok_auto = bool(cap.set(cv2.CAP_PROP_AUTO_WB, 0))
            if not ok_auto or cap.get(cv2.CAP_PROP_AUTO_WB) != 0:
                return False
            target = float(kelvin)
            ok = bool(cap.set(cv2.CAP_PROP_WB_TEMPERATURE, target))
            rb = float(cap.get(cv2.CAP_PROP_WB_TEMPERATURE))
            return ok and abs(rb - target) <= 0.5
        except Exception:
            return False

    def freeze_white_balance(self, settle_s: float = 1.5) -> Optional[bool]:
        """AWB 收敛冻结: 先开 auto_wb=1 并持续读帧让 ISP 收敛, 再写 auto_wb=0 锁死。

        刻意不写 wb_temperature, 规避部分 UVC 模组 (如 1BCF:2281) 手动色温滞回/偏青 bug。
        不支持 V4L2 auto_wb 控制时返回 None。
        """
        if not self._has_v4l2_ctrl():
            return None
        caps = getattr(self, "capabilities", None)
        if isinstance(caps, dict) and "auto_wb" in caps and caps["auto_wb"] is None:
            return None
        ok_on, rb_on = self.set_control("auto_wb", 1)
        if not (ok_on and rb_on == 1):
            return False
        try:
            dur = float(settle_s)
        except (TypeError, ValueError):
            dur = 1.5
        dur = max(0.0, min(10.0, dur))
        if dur > 0.0:
            deadline = time.monotonic() + dur
            cap = getattr(self, "_cap", None)
            while time.monotonic() < deadline:
                if cap is not None:
                    try:
                        cap.read()
                    except Exception:
                        time.sleep(0.05)
                else:
                    time.sleep(0.05)
        ok_off, rb_off = self.set_control("auto_wb", 0)
        return bool(ok_off and rb_off == 0)

    def get_white_balance_kelvin(self) -> Optional[int]:
        """自动白平衡开启或不支持时返回 None, 否则返回当前色温回读值 (K)。"""
        if self._has_v4l2_ctrl():
            auto_meta = self._get_ctrl_meta("auto_wb")
            if auto_meta is not None and self.get_control("auto_wb") == 1:
                return None
            if self._get_ctrl_meta("wb_temperature") is None:
                return None
            return self.get_control("wb_temperature")
        cap = self._cap
        if cap is None:
            return None
        try:
            if cap.get(cv2.CAP_PROP_AUTO_WB) == 1:
                return None
            val = float(cap.get(cv2.CAP_PROP_WB_TEMPERATURE))
            return int(round(val)) if val > 0 else None
        except Exception:
            return None

    def apply_baseline(self, baseline: Optional[Dict[str, Any]] = None,
                       power_line_hz: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
        """写入画质基线与抗频闪参数; 未配置项写驱动 default, backlight 默认写 0。"""
        results: Dict[str, Dict[str, Any]] = {}
        if not self._has_v4l2_ctrl():
            return results
        cfg = baseline if isinstance(baseline, dict) else {}
        for name in BASELINE_CONTROLS:
            meta = self._get_ctrl_meta(name)
            if meta is None:
                continue
            if name in cfg and cfg[name] is not None:
                req = cfg[name]
            elif name == "backlight_compensation":
                req = 0
            else:
                req = meta["default"]
            ok, rb = self.set_control(name, req)
            results[name] = {"requested": req, "readback": rb, "ok": bool(ok)}
        if power_line_hz is None:
            power_line_hz = cfg.get("power_line_hz", 50)
        pl_meta = self._get_ctrl_meta("power_line_frequency")
        if pl_meta is not None:
            try:
                hz = int(power_line_hz)
            except (TypeError, ValueError):
                hz = -1
            if hz in _POWER_LINE_HZ_TO_MENU:
                menu_val = _POWER_LINE_HZ_TO_MENU[hz]
                ok, rb = self.set_control("power_line_frequency", menu_val)
                results["power_line_frequency"] = {"requested": menu_val, "readback": rb, "ok": bool(ok)}
            else:
                logger.warning("无效 power_line_hz=%r (仅支持 0/50/60), 已跳过", power_line_hz)
                results["power_line_frequency"] = {"requested": power_line_hz, "readback": None, "ok": False}
        return results

    def reset_to_driver_defaults(self) -> Dict[str, Dict[str, Any]]:
        """将全部受支持 V4L2 控件写回驱动 default; 不写任何配置文件。"""
        results: Dict[str, Dict[str, Any]] = {}
        if not self._has_v4l2_ctrl():
            return results
        order = (
            *BASELINE_CONTROLS,
            "power_line_frequency",
            "gain",
            "wb_temperature",
            "auto_wb",
            "exposure_absolute",
            "exposure_auto",
        )
        for name in order:
            meta = self._get_ctrl_meta(name)
            if meta is None:
                continue
            req = meta["default"]
            ok, rb = self.set_control(name, req)
            results[name] = {"requested": req, "readback": rb, "ok": bool(ok)}
        return results

    @property
    def info(self) -> CameraInfo:
        return CameraInfo(kind="uvc", model=str(self.device_id), width=self.width,
                          height=self.height, fps=float(self.fps or 0),
                          extra={"backend": self.backend_name})

    def describe(self) -> str:
        """一行可读的相机状态描述 (日志/界面/证据用)。"""
        if self.is_opened():
            return (f"PhysicalCamera(device={self.device_id!r}, backend={self.backend_name}, "
                    f"size={self.width}x{self.height})")
        return (f"PhysicalCamera(device={self.device_id!r}, 未打开, "
                f"错误: {self.last_error or '未知'})")


