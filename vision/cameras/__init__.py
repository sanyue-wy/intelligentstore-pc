"""
相机抽象层: 注册表 + 工厂。

内置:
    "uvc"        USB/UVC 摄像头 (OpenCV V4L2)          cameras/uvc.py
    "hikrobot"   海康 MVS 工业相机 (GigE / USB3)        cameras/hikrobot.py
    "replay"     图片目录 / 视频回放 (离线调试)          cameras/replay.py
    "synthetic"  仿真色块画面 (无硬件联调)              cameras/synthetic.py

换相机 = 改 vision_config.json 的 camera.type (或环境变量 IS_CAM_TYPE), 代码不动。
接入新品牌 (大恒 / Basler / MindVision ...):
    class MyCam(VisionCamera): ...                     # 实现 open/close/is_opened/read
    register_camera("mycam", lambda cfg: MyCam(**cfg))  # cfg 是 camera 配置字典
"""
from __future__ import annotations

import inspect
import logging
from typing import Any, Callable, Dict, List

from ..interfaces import VisionCamera
from .grabber import FrameGrabber
from .replay import ReplayCamera
from .synthetic import SyntheticCamera
from .uvc import PhysicalCamera, list_video_devices

logger = logging.getLogger(__name__)

CameraFactory = Callable[[Dict[str, Any]], VisionCamera]
_REGISTRY: Dict[str, CameraFactory] = {}


def register_camera(name: str, factory: CameraFactory):
    _REGISTRY[name.lower()] = factory


def list_cameras() -> List[str]:
    return sorted(_REGISTRY)


def create_camera(cfg: Dict[str, Any]) -> VisionCamera:
    """按配置字典创建相机 (不打开)。cfg["type"] 选择实现, 其余键传给实现。"""
    kind = str(cfg.get("type", "uvc")).lower()
    if kind not in _REGISTRY:
        raise KeyError(f"未知相机类型 {kind!r}, 可选: {list_cameras()}")
    cam = _REGISTRY[kind](cfg)
    return cam


def apply_controls(cam: VisionCamera, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """打开后下发画质基线与曝光/增益/白平衡 (未配置的项保持相机默认)。

    返回值:
        核心键 exposure_us/gain_db/wb_kelvin 取 True / False / "unsupported";
        另附 "baseline" 子字典和 "unsupported" 列表 (调用方不得把附加键混入核心 applied)。
    """
    baseline_res: Dict[str, Any] = {}
    baseline_fn = getattr(cam, "apply_baseline", None)
    if callable(baseline_fn):
        baseline_cfg = cfg.get("baseline") if isinstance(cfg.get("baseline"), dict) else {}
        pl_hz = cfg.get("power_line_hz")
        if pl_hz is None:
            pl_hz = 50
        try:
            params = inspect.signature(baseline_fn).parameters
            accepts_pl = "power_line_hz" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if accepts_pl:
                got = baseline_fn(baseline_cfg, power_line_hz=pl_hz)
            else:
                got = baseline_fn(baseline_cfg)
            if isinstance(got, dict):
                baseline_res = got
        except Exception as exc:
            logger.warning("相机画质基线应用失败: %s", exc)

    res: Dict[str, Any] = {}
    unsupported: List[str] = []
    wb_mode = str(cfg.get("wb_mode") or "manual").strip().lower()
    freeze_fn = getattr(cam, "freeze_white_balance", None)

    for key, fn in (("exposure_us", cam.set_exposure), ("gain_db", cam.set_gain),
                    ("wb_kelvin", cam.set_white_balance)):
        if key == "wb_kelvin" and wb_mode == "auto_freeze" and callable(freeze_fn):
            settle_s = cfg.get("wb_freeze_s")
            if settle_s is None:
                settle_s = 1.5
            try:
                raw = freeze_fn(settle_s=settle_s)
            except Exception:
                raw = False
            if raw is None:
                res[key] = "unsupported"
                unsupported.append(key)
                logger.info("相机不支持 AWB 冻结 (已跳过): wb_mode=auto_freeze")
            else:
                res[key] = bool(raw)
                if not res[key]:
                    logger.warning("相机 AWB 冻结失败: settle_s=%s", settle_s)
            continue
        if cfg.get(key) is not None:
            try:
                raw = fn(cfg[key])
            except Exception:
                raw = False
            if raw is None:
                res[key] = "unsupported"
                unsupported.append(key)
                logger.info("相机不支持控制项 (已跳过): %s=%s", key, cfg[key])
            else:
                res[key] = bool(raw)
                if not res[key]:
                    logger.warning("相机不支持或设置失败: %s=%s", key, cfg[key])
    res["baseline"] = baseline_res
    res["unsupported"] = unsupported
    return res


def _uvc(cfg):
    return PhysicalCamera(device_id=cfg.get("device", 0), width=int(cfg.get("width", 640)),
                          height=int(cfg.get("height", 480)), fps=cfg.get("fps") or None,
                          fourcc=cfg.get("fourcc") or None, auto_reopen=False)


def _hik(cfg):
    from .hikrobot import HikrobotCamera
    return HikrobotCamera(**{k: v for k, v in cfg.items() if k != "type"})


def _replay(cfg):
    return ReplayCamera(path=cfg.get("path", ""), fps=float(cfg.get("fps") or 10),
                        loop=bool(cfg.get("loop", True)))   # 回放保持原图尺寸, 不拉伸


def _synthetic(cfg):
    return SyntheticCamera(width=int(cfg.get("width", 640)), height=int(cfg.get("height", 480)))


register_camera("uvc", _uvc)
register_camera("hikrobot", _hik)
register_camera("replay", _replay)
register_camera("synthetic", _synthetic)

__all__ = ["FrameGrabber", "PhysicalCamera", "SyntheticCamera", "ReplayCamera",
           "register_camera", "list_cameras", "create_camera", "apply_controls",
           "list_video_devices"]
