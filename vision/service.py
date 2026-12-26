"""
视觉服务 VisionService —— 上层系统唯一的视觉门面 (契约见 vision/interfaces.py)。

线程结构:
    VisionGrabber  (cameras/grabber.py)  持续取图, 只保留最新帧, 掉线自动重连
    VisionWorker   (本文件)              预览识别 (continuous_detect=True 时)
    scan()         调用方线程            按需多帧融合识别 (比赛流程唯一识别入口)

推理互斥: BPU 模型句柄非线程安全, 预览识别与 scan() 共用一把锁;
         scan 进行时预览识别直接跳过本帧, 不排队、不拖慢 scan。
稳定性:   scan()/get_*() 永不抛异常; 相机掉线时 scan 返回 ([], None) 并在日志说明原因,
         后台继续重连, 相机恢复后下一次 scan 自动可用。
复盘:     record.enabled 时每次 scan 保存 原图/标注图/目标 json 到 record.dir (环形, 保留 keep 组),
         赛后可直接用 replay 相机回放这些原图复现问题, 也可作为补充训练数据。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import queue
import threading
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

from .calibration import CoordinateCalibrator
from .cameras import FrameGrabber, PhysicalCamera, apply_controls, create_camera
from .config import (
    VisionConfig, competition_lock_path, load_vision_config, race_mode,
)
from .detector import WorkpieceDetector
from .white_reference import DEFAULT_SETTINGS, WhiteReferenceMap, validate_settings
from .interfaces import (
    VisionBackend, VisionCapabilities, VisionServiceBase, VisionTarget, register_vision_backend,
)

logger = logging.getLogger(__name__)


def _limits():
    """延迟取 A2 的限位模块 (vision.limits): 函数级导入, 避免装配期的循环依赖。"""
    from . import limits as limitsmod
    return limitsmod


class VisionService(VisionServiceBase):

    PICK_PROOF_MAX_AGE_S = 2.0
    TRAY_EVENT_HOLD_S = 30.0   # 托盘位移事件在自检里保留的秒数

    def __init__(self, *, detector_factory=None,
                 continuous_detect: bool = True, config: Optional[VisionConfig] = None):
        super().__init__()
        self.cfg = config or load_vision_config()
        self.calibrator = CoordinateCalibrator()
        self._pick_issuer = uuid.uuid4().hex
        self._pick_epoch = 0
        self._last_tray_packet = None
        self.detector = self._make_detector(detector_factory)
        if hasattr(self.detector, "set_tray_test"):
            self.detector.set_tray_test(self._test_tray_point, self._tray_test_unavailable)
        self.continuous_detect = continuous_detect

        self._cam_cfg: Dict[str, Any] = dict(self.cfg.camera)
        self._grabber: Optional[FrameGrabber] = None
        self._running = False
        self._worker: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._detect_lock = threading.Lock()
        self._preview_hold = threading.Event()
        self._white_map_lock = threading.RLock()
        self._white_map = None
        self._white_binding = None
        self._white_error = ""
        self._white_controls = {"requested": {}, "applied": {}}
        self.camera_capabilities: Optional[Dict[str, Any]] = None
        self.camera_baseline: Optional[Dict[str, Any]] = None
        self.detector._spatial_color_corrector = self._spatial_color_correct
        try:
            path = self._white_path()
            if os.path.isfile(path):
                self._white_map = WhiteReferenceMap.load(path)
        except Exception as exc:
            self._white_error = str(exc)
            logger.warning("空间白参考加载失败 (保持单位增益): %s", exc)

        self._latest_annotated: Optional[np.ndarray] = None
        self._latest_targets: List[VisionTarget] = []
        self._last_scan_frames: Optional[Dict[str, Any]] = None
        self._fps = 0.0
        self.last_scan: Dict[str, Any] = {}
        # A2: 上一次 scan 被限位拦下的目标 (列表, 供调试台/复盘取证据); scan() 返回结构不变
        self.last_scan_rejects: List[Dict[str, Any]] = []
        # 本帧「检测门禁」拒绝明细 (硬丢/长宽比/面积等), 与 A2 越界拦截的 last_scan_rejects 分开
        self.last_scan_det_rejects: List[Dict[str, Any]] = []
        self._infer_preview_enabled = False
        self.warnings: List[str] = list(self.cfg.warnings)   # 启动时的配置告警, 不再追加运行期事件
        self._tray_event: tuple = (0.0, "")

        # A1: 颜色冲突记忆 (键 = shape|model_color|hsv_color, 不用位置), 值 = 首次出现时间
        self._color_conflict_mem: Dict[str, float] = {}
        self._rec_q: "queue.Queue" = queue.Queue(maxsize=8)
        self._rec_thread: Optional[threading.Thread] = None
        self._rec_n = 0

    # ======================================================== 白托盘空间颜色参考
    def _white_settings(self):
        return validate_settings(dict(self.cfg.color.get("wb_spatial", {})))

    def _white_path(self, settings=None):
        settings = settings or self._white_settings()
        path = settings["path"]
        if not os.path.isabs(path):
            source = self.cfg.source
            if not source or source == "(默认值)":
                from .config import DEFAULT_CONFIG_PATH
                source = DEFAULT_CONFIG_PATH
            path = os.path.join(os.path.dirname(os.path.abspath(source)), path)
        return os.path.abspath(path)

    _CORE_CONTROL_KEYS = ("exposure_us", "gain_db", "wb_kelvin")
    _CONTROL_CAP_MAP = {
        "exposure_us": "exposure_absolute",
        "gain_db": "gain",
        "wb_kelvin": "wb_temperature",
    }

    def _control_unsupported(self, key: str) -> bool:
        """仅当能力表为 dict 且对应项明确为 None 时返回 True; 未知(None)返回 False。"""
        caps = getattr(self, "camera_capabilities", None)
        cap_name = self._CONTROL_CAP_MAP.get(key)
        if not isinstance(caps, dict) or cap_name is None:
            return False
        return cap_name in caps and caps[cap_name] is None

    def _white_camera_opened(self, cam, cfg):
        # 配置值不是硬件成功证明；驱动不支持/拒绝的控制必须对调试台可见。
        # applied 只保留三个核心键，避免 baseline 读回值进入白基准地图绑定 context。
        result = apply_controls(cam, cfg)
        caps = getattr(cam, "capabilities", None)
        self.camera_capabilities = caps if isinstance(caps, dict) else None
        self.camera_baseline = result.get("baseline") if isinstance(result, dict) else None
        applied = {
            k: ("unsupported" if self._control_unsupported(k) else (result.get(k) if isinstance(result, dict) else None))
            for k in self._CORE_CONTROL_KEYS
        }
        self._white_controls = {
            "requested": {k: cfg.get(k) for k in self._CORE_CONTROL_KEYS},
            "applied": applied,
        }

    def white_map_camera_controls_applied(self, values, results):
        """Record actual camera-write outcomes; never treat requested values as success."""
        if not isinstance(values, dict) or not isinstance(results, dict):
            raise ValueError("camera control values/results must be objects")
        with self._white_map_lock:
            requested = dict(self._white_controls.get("requested", {}))
            applied = dict(self._white_controls.get("applied", {}))
            for key in self._CORE_CONTROL_KEYS:
                if key in values:
                    requested[key] = values[key]
                    if self._control_unsupported(key):
                        applied[key] = "unsupported"
                    else:
                        applied[key] = results.get(key) is True
            self._white_controls = {"requested": requested, "applied": applied}
            if values:
                self._white_control_revision = getattr(self, "_white_control_revision", 0) + 1

    # Public alias retained for callers that report controls after applying them.
    record_camera_controls = white_map_camera_controls_applied

    @staticmethod
    def _white_json(value):
        if isinstance(value, np.ndarray):
            return value.tolist()
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, dict):
            return {str(k): VisionService._white_json(v) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return [VisionService._white_json(v) for v in value]
        return value

    def _white_snapshot(self, image_shape):
        """同一原图底面quad与成像/镜头/映射签名；绝不拿壁顶tracker四角代替。"""
        grabber = self._grabber
        if grabber is None or not grabber.connected or grabber.camera is None:
            raise RuntimeError("camera_unavailable")
        controls = self._white_controls
        for key in self._CORE_CONTROL_KEYS:
            if self._control_unsupported(key):
                continue
            value = self._cam_cfg.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not np.isfinite(value):
                raise RuntimeError("camera_controls_unlocked: " + key)
            if controls.get("requested", {}).get(key) != value or controls.get("applied", {}).get(key) is not True:
                raise RuntimeError("camera_control_not_applied: " + key)
        cal = self.calibrator
        with cal._lock:
            if not cal.is_calibrated or not cal.tray_mode or cal.tray_H is None:
                raise RuntimeError("tray_calibration_required")
            if cal.check_frame_size(int(image_shape[1]), int(image_shape[0])):
                raise RuntimeError("calibration_image_size_mismatch")
            w, h = float(cal.tray_cfg["width_mm"]), float(cal.tray_cfg["height_mm"])
            if not np.isfinite(w) or not np.isfinite(h) or min(w, h) <= 0:
                raise RuntimeError("tray_size_invalid")
            corners = cal.tray_to_pixel([[0, 0], [w, 0], [w, h], [0, h]])
            if corners.shape != (4, 2) or not np.isfinite(corners).all():
                raise RuntimeError("tray_floor_projection_invalid")
            geometry = {"tray_size_mm": [w, h], "tray_config": cal.tray_cfg,
                        "camera_matrix": cal.camera_matrix, "dist_coeffs": cal.dist_coeffs,
                        "image_size": cal.image_size, "tray_H": cal.tray_H,
                        "tray_pose": cal.tray_pose, "mapping": "tray_floor_raw_pixels_v1"}
            geometry = self._white_json(geometry)
        camera = grabber.camera
        identity = {"backend": type(camera).__module__ + "." + type(camera).__name__}
        for key in ("serial", "device", "device_id"):
            value = getattr(camera, key, None)
            if isinstance(value, (str, int, float)):
                identity[key] = value
        context = {"camera": dict(self._cam_cfg), "camera_identity": identity,
                   "controls": controls, "geometry": geometry}
        return corners, self._white_json(context)

    def _white_source_token(self):
        grabber = self._grabber
        return (grabber, grabber.camera, int(grabber.observation_generation),
                getattr(self, "_white_control_revision", 0))

    def _white_backend_reason(self):
        detector = self.detector
        if not callable(getattr(detector, "_spatial_enabled", None)) or not callable(getattr(detector, "_vote_color", None)):
            return "spatial_backend_unsupported: requires YOLO color voting"
        ready = getattr(detector, "_engine_ready", None)
        if not callable(ready) or not ready():
            return "spatial_backend_unavailable: YOLO engine is not ready; HSV segmentation is uncorrected"
        if getattr(detector, "color_source", "hsv") != "hsv":
            return "spatial_color_source_unsupported: select hsv color voting"
        return ""

    def _white_state(self, image_shape=None):
        settings = self._white_settings()
        result = {"ok": True, "settings": settings, "path": self._white_path(settings),
                  "active": False, "map": self._white_map.summary() if self._white_map else None,
                  "camera_controls": self._white_json(self._white_controls),
                  "last_error": self._white_error}
        if not settings["enabled"]:
            result["reason"] = "disabled"
        elif self._white_backend_reason():
            result["reason"] = self._white_backend_reason()
        elif self._white_map is None:
            result["reason"] = "map_missing"
        else:
            try:
                if image_shape is None:
                    raw = self.get_latest_raw_frame()
                    if raw is None:
                        raise RuntimeError("camera_frame_unavailable")
                    image_shape = raw.shape
                corners, context = self._white_snapshot(image_shape)
                if not self._white_map.compatible(image_shape, corners, context, settings):
                    raise RuntimeError("map_incompatible: camera/geometry/sampling changed; rebuild or reload")
                binding = self._white_source_token()
                if self._white_binding is None:
                    # 启动加载的地图首次验证后绑定本进程采集代际；代际不进持久化摄影签名。
                    self._white_binding = binding
                elif self._white_binding != binding:
                    raise RuntimeError("map_source_generation_changed: reload or rebuild")
                result.update(active=True, reason="ready")
            except (ValueError, RuntimeError, TypeError) as exc:
                result["reason"] = str(exc)
        return result

    def white_map_status(self):
        with self._white_map_lock:
            return self._white_state()

    def _persist_white_settings(self, settings):
        source = self.cfg.source
        if not source or source == "(默认值)":
            from .config import DEFAULT_CONFIG_PATH
            source = DEFAULT_CONFIG_PATH
        source = os.path.abspath(source)
        # 只合并这个字段；不可用cfg.as_dict覆盖磁盘里其他模块/未识别字段。
        with open(source, "r", encoding="utf-8") as stream:
            data = json.load(stream)
        if not isinstance(data, dict) or not isinstance(data.get("color", {}), dict):
            raise ValueError("配置根节点/color必须是对象")
        data.setdefault("color", {})["wb_spatial"] = settings
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=os.path.dirname(source),
                                             prefix=".white-config-", suffix=".json", delete=False) as stream:
                tmp = stream.name
                json.dump(data, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, source)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def white_map_config(self, payload):
        if not isinstance(payload, dict):
            raise ValueError("配置必须是对象")
        payload = dict(payload)
        save = payload.pop("save", False)
        if not isinstance(save, bool):
            raise ValueError("save必须是布尔值")
        if "settings" in payload:
            if len(payload) != 1 or not isinstance(payload["settings"], dict):
                raise ValueError("settings必须是对象，不能混用顶层设置")
            payload = dict(payload["settings"])
        allowed = set(DEFAULT_SETTINGS) - {"path"}
        if set(payload) - allowed:
            raise ValueError("不支持的空间设置: " + ", ".join(sorted(set(payload) - allowed)))
        with self._detect_lock, self._white_map_lock:
            settings = validate_settings(dict(self._white_settings(), **payload))
            # 持久化失败不改运行态，更不能误报saved。
            if save:
                try:
                    self._persist_white_settings(settings)
                except OSError as exc:
                    raise RuntimeError("white_map_config_save_failed: " + str(exc)) from exc
            self.cfg.color["wb_spatial"] = settings
            if hasattr(self.detector, "cfg"):
                self.detector.cfg.color["wb_spatial"] = settings
            return dict(self._white_state(), saved=save)

    def white_map_load(self):
        with self._detect_lock, self._white_map_lock:
            try:
                settings = self._white_settings()
                candidate = WhiteReferenceMap.load(self._white_path(settings))
                raw = self.get_latest_raw_frame()
                if raw is None:
                    raise RuntimeError("camera_frame_unavailable")
                corners, context = self._white_snapshot(raw.shape)
                if not candidate.compatible(raw.shape, corners, context, settings):
                    raise RuntimeError("map_incompatible: camera/geometry/sampling changed")
                self._white_map = candidate
                self._white_binding = self._white_source_token()
                self._white_error = ""
                return dict(self._white_state(raw.shape), loaded=True)
            except Exception as exc:
                self._white_error = str(exc)
                raise RuntimeError("white_map_load_failed: " + str(exc)) from exc

    def white_map_build(self, payload):
        if not isinstance(payload, dict) or payload.get("empty_confirmed") is not True:
            raise ValueError("必须先清空托盘并显式确认empty_confirmed=true")
        if set(payload) - {"empty_confirmed", "timeout_s"}:
            raise ValueError("不支持的建图参数")
        timeout = payload.get("timeout_s")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not np.isfinite(timeout) or not 1 <= timeout <= 120):
            raise ValueError("timeout_s必须是1..120秒的有限数值")
        if not self._detect_lock.acquire(blocking=False):
            raise RuntimeError("vision_busy: scan/build in progress")
        try:
            with self._white_map_lock:
                settings = self._white_settings()
                backend_reason = self._white_backend_reason()
                if backend_reason:
                    raise RuntimeError(backend_reason)
                raw = self.get_latest_raw_frame()
                if raw is None:
                    raise RuntimeError("camera_frame_unavailable")
                corners, context = self._white_snapshot(raw.shape)
                grabber = self._grabber
                source_token = self._white_source_token()
                # 帧数多于普通scan，按帧率留足预算；不用scan，不发目标/抓取凭据。
                fps = self._cam_cfg.get("fps", 30)
                fps = float(fps) if isinstance(fps, (int, float)) and np.isfinite(fps) and fps > 0 else 30.0
                timeout = float(timeout) if timeout is not None else max(10.0, settings["frames"] * 3.0 / fps + 3.0)
                _, baseline_seq, _ = grabber.latest()
                capture_started = time.monotonic()
                observations = grabber.fresh_observations(settings["frames"], timeout, 0)
                if len(observations) != settings["frames"]:
                    raise RuntimeError("white_map_capture_timeout: insufficient fresh frames")
                frames, previous = [], baseline_seq
                for frame, seq, stamp, generation in observations:
                    if seq <= previous or not np.isfinite(stamp) or stamp < capture_started:
                        raise RuntimeError("white_map_capture_not_fresh")
                    if generation != source_token[2] or frame.shape != raw.shape:
                        raise RuntimeError("white_map_capture_camera_changed")
                    previous = seq
                    frames.append(frame)
                candidate = WhiteReferenceMap.build(frames, corners, settings, context)
                # 保持同一几何/相机快照直到原子保存+激活；失败仍保留旧map。
                with self.calibrator.tray_authorization_lock, self.calibrator._lock:
                    current_corners, current_context = self._white_snapshot(raw.shape)
                    if self._white_source_token() != source_token or not candidate.compatible(raw.shape, current_corners,
                                                                               current_context, settings):
                        raise RuntimeError("white_map_capture_configuration_changed")
                    os.makedirs(os.path.dirname(self._white_path(settings)), exist_ok=True)
                    candidate.save(self._white_path(settings))
                    self._white_map = candidate
                    self._white_binding = source_token
                    self._white_error = ""
                return dict(self._white_state(raw.shape), built=True, saved=True)
        except Exception as exc:
            self._white_error = str(exc)
            if isinstance(exc, ValueError):
                raise
            raise RuntimeError("white_map_build_failed: " + str(exc)) from exc
        finally:
            self._detect_lock.release()

    def _spatial_color_correct(self, frame, origin=(0, 0), image_shape=None):
        with self._white_map_lock:
            state = self._white_state(image_shape if image_shape is not None else frame.shape)
            metadata = {"mode": "spatial" if state["active"] else "identity",
                        "map_id": state["map"].get("id") if state["active"] else None,
                        "reason": state["reason"], "active": state["active"]}
            if not state["active"]:
                return frame.copy(), metadata
            settings = state["settings"]
            corrected = self._white_map.apply(frame, origin=origin, strength=settings["strength"],
                                              gain_min=settings["gain_min"], gain_max=settings["gain_max"])
            return corrected, metadata

    def color_correct_frame(self, frame):
        """颜色采样与YOLO投票唯一校正域；原图/模型输入/精定位保持原始像素。"""
        if frame is None or not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3:
            raise ValueError("需要BGR图像")
        if self._white_settings()["enabled"]:
            return self._spatial_color_correct(frame, image_shape=frame.shape)
        detector = self.detector
        corrected = detector._apply_wb(frame) if hasattr(detector, "_apply_wb") else frame
        enabled = bool(getattr(detector, "wb_enabled", False))
        return corrected.copy(), {"mode": "global" if enabled else "identity", "map_id": None,
                                   "reason": "legacy_global" if enabled else "disabled"}

    # ================================================================== A2/A3 装配
    def _make_detector(self, detector_factory=None):
        """构造识别器。

        A3 验收要能"用 /tmp 里的全达标配置放行"而**不动仓库现场文件**, 所以这里支持
        IS_VISION_CLASSES 指向另一份 classes.json (meta_path)。yolo 后端接受 meta_path;
        不接受该参数的工厂退回原样构造 (行为与基线一致), 只是类别表仍用默认路径。
        """
        factory = detector_factory or WorkpieceDetector
        meta = os.environ.get("IS_VISION_CLASSES") or None
        params = inspect.signature(factory).parameters
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs = {"config": self.cfg} if "config" in params or accepts_kwargs else {}
        if meta and ("meta_path" in params or accepts_kwargs):
            kwargs["meta_path"] = meta
        elif meta:
            logger.warning("该识别器工厂不接受 meta_path, IS_VISION_CLASSES 仅用于门禁判据: %s", meta)
        return factory(self.calibrator, **kwargs)

    def _tray_test_unavailable(self):
        cal = self.calibrator
        with cal._lock:
            if not cal.tray_mode or cal.tray_H is None:
                return "tray_not_located"
            if cal.tray_pose is None:
                return "tray_pose_unavailable"
        return ""

    def _test_tray_point(self, u, v, height_mm):
        cal = self.calibrator
        # 同一标定快照内检查位姿与反投影, 不使用径向回退冒充三维位姿。
        with cal._lock:
            reason = self._tray_test_unavailable()
            if reason:
                raise ValueError(reason)
            camera_h = float(cal.tray_pose["height_mm"])
            if not np.isfinite(height_mm) or height_mm < 0 or height_mm >= camera_h:
                raise ValueError("height_not_below_camera")
            x, y = cal.pixel_to_tray(u, v, height_mm)
            w, h = float(cal.tray_cfg["inner_w_mm"]), float(cal.tray_cfg["inner_h_mm"])
            margin = self.detector.keep_margin_mm
            return {"inside": -margin <= x <= w + margin and -margin <= y <= h + margin,
                    "x_mm": x, "y_mm": y}

    # ================================================================== 状态
    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def fps(self) -> float:
        if self.continuous_detect:
            return self._fps
        return self._grabber.fps if self._grabber else 0.0

    @property
    def camera(self):
        """当前打开的相机实例 (可能为 None: 未启动或正在重连)。"""
        return self._grabber.camera if self._grabber else None

    @property
    def camera_connected(self) -> bool:
        return bool(self._grabber and self._grabber.connected)

    @property
    def capabilities(self) -> VisionCapabilities:
        return VisionCapabilities(
            supports_hsv_tuning=True, supports_mask_preview=True,
            requires_physical_camera=False,
            extra={"camera_type": self._cam_cfg.get("type"),
                   "engine": getattr(getattr(self.detector, "engine", None), "backend", "hsv")})

    # ================================================================== 生命周期
    def set_camera_source(self, use_synthetic: bool = True, device_id=0):
        """
        use_synthetic=True  -> 仿真相机
        use_synthetic=False -> vision_config.json 里配置的相机 (uvc / hikrobot / replay)
                               device_id 非 0 时覆盖 UVC 设备号 (兼容旧调用)
        """
        was = self._running
        if was:
            self.stop()
        cfg = dict(self.cfg.camera)
        if use_synthetic:
            cfg["type"] = "synthetic"
        elif cfg.get("type") == "uvc" and device_id not in (0, "0", None):
            cfg["device"] = device_id
        self._revoke_pick("tray_camera_changed")
        with self._white_map_lock:
            self._cam_cfg = cfg
            self._white_controls = {"requested": {}, "applied": {}}
            self.camera_capabilities = None
            self.camera_baseline = None
        if was:
            self.start()

    def set_camera_config(self, **overrides):
        """调试工具用: 直接改相机配置 (type/path/exposure_us ...), 运行中会自动重启采集。"""
        was = self._running
        if was:
            self.stop()
        self._revoke_pick("tray_camera_changed")
        with self._white_map_lock:
            self._cam_cfg.update(overrides)
            self._white_controls = {"requested": {}, "applied": {}}
            self.camera_capabilities = None
            self.camera_baseline = None
        if was:
            self.start()

    def start(self):
        if self._running:
            return
        self._enforce_gates()          # A3: 比赛模式 + fail 级门禁 -> 抛异常拒绝启动 (无锁放行)
        cfg = dict(self._cam_cfg)
        self._grabber = FrameGrabber(lambda: create_camera(cfg), stale_s=float(cfg.get("stale_s", 2.0)))
        self._grabber.observation_lock = self.calibrator.tray_authorization_lock
        self._grabber.on_open = lambda cam: self._white_camera_opened(cam, cfg)
        self._stop.clear()
        self._running = True
        got = self._grabber.start(wait_first_s=5.0)
        if not got:
            logger.error("视觉: 5 秒内未取到图像 (%s), 后台继续重试", self._grabber.last_error or "无图")
        self._worker = threading.Thread(target=self._worker_loop, name="VisionWorker", daemon=True)
        self._worker.start()
        if self.cfg.record.get("enabled") and self._rec_thread is None:
            self._rec_thread = threading.Thread(target=self._record_loop, name="VisionRecorder", daemon=True)
            self._rec_thread.start()

    def stop(self):
        with self.calibrator.tray_authorization_lock:
            self._running = False
            self._revoke_pick("tray_camera_stopped")
        self._stop.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=2.0)
        self._worker = None
        if self._grabber:
            self._grabber.stop()

    # ================================================================== 查询
    def get_latest_frame_and_targets(self) -> Tuple[Optional[np.ndarray], List[VisionTarget]]:
        with self._lock:
            ann, ts = self._latest_annotated, list(self._latest_targets)
        if ann is None and self._grabber:            # 预览识别关闭时给原图
            f, _, _ = self._grabber.latest()
            ann = f
        return (ann.copy() if ann is not None else None), ts

    def get_latest_raw_frame(self) -> Optional[np.ndarray]:
        if not self._grabber:
            return None
        f, _, _ = self._grabber.latest()
        return f.copy() if f is not None else None

    def get_last_scan_frames(self) -> Optional[Dict[str, Any]]:
        """只读调试快照: 最近一次 scan() 的参考帧/标注图/推理图 (浅拷贝 dict, ndarray 按引用)。"""
        with self._lock:
            if self._last_scan_frames is None:
                return None
            return dict(self._last_scan_frames)

    # ------------------------------------------------------------ 推理输入图预览 (只读)
    def set_infer_preview_enabled(self, enabled: bool) -> bool:
        """打开/关闭「推理输入图」只读预览。比赛模式下强制关闭并返回 False。"""
        from .config import race_mode
        on = bool(enabled) and not race_mode()
        self._infer_preview_enabled = on
        det = self.detector
        if hasattr(det, "save_infer_preview"):
            det.save_infer_preview = on
            if not on:
                det.last_infer_frame = None
        return on

    def get_latest_infer_frame(self) -> Optional[np.ndarray]:
        """最近一帧送引擎的图 (按引用, 不要原地修改)。比赛模式下恒为 None。"""
        from .config import race_mode
        if race_mode() or not self._infer_preview_enabled:
            return None
        return getattr(self.detector, "last_infer_frame", None)

    def get_fresh_frames(self, n: int = 1, timeout_s: float = 2.0, skip: int = 0) -> List[np.ndarray]:
        if not self._grabber:
            return []
        return self._grabber.fresh_frames(n, timeout_s, skip=skip)

    def _revoke_pick(self, reason: str):
        cal = self.calibrator
        with cal.tray_authorization_lock:
            self._pick_epoch += 1
            self._last_tray_packet = None
            cal.invalidate_tray_authorization(reason)
            return self._pick_epoch

    def _check_pick(self, target, require_deadline=True):
        if getattr(target, "auto_pick_allowed", False) is not True:
            return False, getattr(target, "auto_pick_reason", "") or "vision_target_pending"
        cal = self.calibrator
        proof = (target.diagnostics or {}).get("tray_authorization")
        if not isinstance(proof, dict) or proof.get("issuer") != self._pick_issuer:
            return False, "tray_authorization_missing"
        grabber = self._grabber
        if not self._running or grabber is None:
            return False, "tray_camera_stopped"
        if (proof.get("epoch") != self._pick_epoch or
                proof.get("revision") != cal.tray_authorization_revision):
            return False, cal.tray_status.get("authorization_reason") or "tray_authorization_revoked"
        now = time.monotonic()
        current = self._last_tray_packet
        if (not cal.tray_status.get("verified") or current is None or
                current[1] != grabber.observation_generation or
                proof.get("camera_generation") != current[1] or
                not grabber.observation_time or now - grabber.observation_time >= grabber.stale_s):
            return False, cal.tray_status.get("authorization_reason") or "tray_observation_lost"
        deadline = proof.get("deadline")
        if not isinstance(deadline, (int, float)):
            return False, "tray_authorization_expired"
        if require_deadline:
            # 非 PERMIT 指令 (MOVE/储物盘转位等) 下发前检查扫描授权与实时观察是否过期。
            # PERMIT 紧跟同一任务的已下发 MOVE: 此时机械臂已遮挡相机, 不再要求现场重验托盘
            # 或原始 deadline, 但上面的 revision/epoch/相机代际校验仍生效。
            if now - current[0] >= self.PICK_PROOF_MAX_AGE_S:
                return False, "tray_authorization_expired"
            if not now < deadline:
                return False, "tray_authorization_expired"
        return True, ""

    def begin_preview_hold(self) -> None:
        """自动抓取期间暂停预览识别的托盘复核: 机械臂会遮挡相机, 避免误判位移并吊销授权。"""
        self._preview_hold.set()

    def end_preview_hold(self) -> None:
        self._preview_hold.clear()

    def validate_auto_pick(self, target) -> Tuple[bool, str]:
        with self.calibrator.tray_authorization_lock:
            return self._check_pick(target)

    @contextmanager
    def auto_pick_write_guard(self, target, *, permit=False):
        """Hold across the transport write only. ACK/settle/stop use their own paths.

        PERMIT follows an already-dispatched MOVE for the same task: it still requires a
        live, unrevoked tray observation, but not the original target-scan deadline.
        """
        with self.calibrator.tray_authorization_lock:
            yield self._check_pick(target, require_deadline=not permit)

    def _stamp_pick(self, targets, evidence, reason):
        cal = self.calibrator
        with cal.tray_authorization_lock:
            for target in targets:
                if not target.diagnostics:
                    target.diagnostics = {}
                target.diagnostics.pop("tray_authorization", None)
                if evidence is None or evidence["revision"] != cal.tray_authorization_revision:
                    # Keep explicit edge/fallback causes; an unavailable polygon inherits its cause.
                    if target.auto_pick_allowed or target.auto_pick_reason in ("", "roi_unavailable"):
                        target.auto_pick_reason = reason or cal.tray_status.get("authorization_reason") or "tray_authorization_revoked"
                    target.auto_pick_allowed = False
                    continue
                if target.auto_pick_allowed is True:
                    now = time.monotonic()
                    proof = dict(evidence)
                    # 取图+识别耗时不占用授权时限: 以目标生成时刻为起点重新计时。
                    proof["deadline"] = now + self.PICK_PROOF_MAX_AGE_S
                    target.diagnostics["tray_authorization"] = proof
                    self._last_tray_packet = (now, proof["camera_generation"])
                    ok, failure = self._check_pick(target)
                    if not ok:
                        target.auto_pick_allowed = False
                        target.auto_pick_reason = failure
                        target.diagnostics.pop("tray_authorization", None)

    def detect_now(self, frame: np.ndarray) -> List[VisionTarget]:
        try:
            with self._detect_lock:
                _, reason = self._update_tray([frame], force=False)
                targets = self.detector.detect(frame)
                self._guard_backend_targets(targets)
                self._stamp_pick(targets, None, reason or "tray_frame_provenance_missing")
                return targets
        except Exception:
            logger.exception("detect_now 异常")
            return []

    def _guard_backend_targets(self, targets):
        """HSV 等只返回质心的后端无法证明检测框在托盘内。"""
        if not self.calibrator.tray_mode and self.cfg.detect.get("roi_test") != "conservative":
            return
        for target in targets:
            if (target.diagnostics or {}).get("roi_test", {}).get("mode") != "conservative":
                target.auto_pick_allowed = False
                target.auto_pick_reason = "tray_membership_unverified_backend"

    # ================================================================== 比赛识别
    def scan(self, n_frames: Optional[int] = None, skip_frames: Optional[int] = None
             ) -> Tuple[List[VisionTarget], Optional[np.ndarray]]:
        """
        取 n 帧新图做多帧融合识别。永不抛异常; 相机无图时返回 ([], None)。
        返回/预览包含 auto_pick_allowed=False 的待确认候选；调用方不得自动抓取它们。
        """
        sc = self.cfg.scan
        n = int(n_frames or sc.get("frames", 5))
        skip = int(sc.get("skip_frames", 1) if skip_frames is None else skip_frames)
        t0 = time.perf_counter()
        scan_epoch = self._revoke_pick("tray_new_scan")
        grabber = self._grabber
        timeout = float(sc.get("timeout_s", 3.0))
        capture = getattr(grabber, "fresh_observations", None)
        if capture is None:
            frames = self.get_fresh_frames(n, timeout_s=timeout, skip=skip)
            packets = []
        else:
            packets = capture(n, timeout_s=timeout, skip=skip)
            frames = [r[0] for r in packets]
        t1 = time.perf_counter()
        if not frames:
            msg = self._grabber.last_error if self._grabber else "视觉服务未启动"
            logger.error("scan: 没有取到新图像 (%s)", msg or "相机无图")
            with self._lock:
                self._last_scan_frames = None
            self.last_scan_det_rejects = []
            self.last_scan = {"ok": False, "error": msg or "no_frame", "det_rejects": [],
                              "time": time.time()}
            return [], None
        n_conf = 0
        det_rejects: List[Dict[str, Any]] = []
        infer: Optional[np.ndarray] = None
        try:
            with self._detect_lock:
                evidence, reason = self._update_tray(frames, packets=packets, grabber=grabber,
                                                      scan_epoch=scan_epoch)
                det = self.detector
                if hasattr(det, "detect_multi"):
                    targets, ref = det.detect_multi(frames, match_px=float(sc.get("match_px", 25)),
                                                    min_hit_ratio=float(sc.get("min_hit_ratio", 0.5)))
                else:
                    ref = frames[-1]
                    targets = det.detect(ref)
                raw_infer = (getattr(det, "last_infer_frame", None)
                             if (self._infer_preview_enabled and not race_mode()) else None)
                infer = raw_infer.copy() if raw_infer is not None else None
                self._guard_backend_targets(targets)
                if self.calibrator.tray_mode or self.cfg.detect.get("roi_test") == "conservative":
                    self._stamp_pick(targets, evidence, reason)
                det_rejects = list(getattr(det, "det_rejects", []) or [])
                n_conf = self._arbitrate_colors(targets)     # A1: 颜色冲突仲裁 (先于绘制, 画面才能标出)
                ann = det.annotate(ref, targets) if ref is not None else None
        except Exception:
            logger.exception("scan: 识别异常, 本次按无目标处理")
            with self._lock:
                self._last_scan_frames = None
            self.last_scan_det_rejects = []
            return [], frames[-1]
        t2 = time.perf_counter()
        targets.sort(key=lambda t: -t.confidence)
        for i, t in enumerate(targets):
            t.target_id = i + 1
        # ---- A2: 发送前越界拦截 —— 越界目标不进返回/发布/记录, 只在日志与 last_scan_rejects 留证
        # 待确认候选仅供显示/复盘，不以不可靠的毫米坐标做动作过滤，更不发布到动作消息。
        pending = [t for t in targets if not getattr(t, "auto_pick_allowed", True)]
        actionable = [t for t in targets if getattr(t, "auto_pick_allowed", True)]
        kept, rejects = self._filter_limits(actionable)
        visible = kept + pending
        if ann is not None and rejects:
            self._mark_rejects(ann, rejects)
        with self._lock:
            self._latest_targets = list(visible)
            self._latest_annotated = ann
            self._last_scan_frames = {
                "ref": ref,
                "ann": ann,
                "infer": infer,
                "time": time.time(),
            }
        self.last_scan_det_rejects = det_rejects
        self.last_scan = {"ok": True, "frames": len(frames), "targets": len(visible),
                          "actionable_targets": len(kept), "pending_targets": len(pending),
                          "limit_rejected": len(rejects),
                          "grab_ms": round((t1 - t0) * 1e3, 1), "detect_ms": round((t2 - t1) * 1e3, 1),
                          "rejected": dict(getattr(self.detector, "rejected", {}) or {}),
                          "det_rejects": det_rejects,
                          "color_conflicts": n_conf,
                          "time": time.time()}
        logger.info("scan: %d 帧 -> %d 件 (取图 %.0f ms, 识别 %.0f ms) %s",
                    len(frames), len(kept), (t1 - t0) * 1e3, (t2 - t1) * 1e3,
                    self.last_scan["rejected"] or "")
        self._enqueue_record(ref, ann, visible)
        return visible, ref

    # ================================================================== A2 发送前越界拦截
    def _filter_limits(self, targets: List[VisionTarget]):
        """
        逐目标调用 limits.check_target (与网页「点哪去哪」/ `/comm` MOVE 同一个检查函数),
        越界目标从返回序列里剔除并写 WARNING 事件 (像素/托盘/机械臂三套坐标)。

        文字刻意与 UI 的"空盘"路径 (托盘无可识别货物, 抖料后重扫) 区分开, 否则
        "全部越界" 会被上层误判成空盘。未配置 robot_limits_mm 时不拦截 (与基线一致)。

        返回 (kept, rejects): rejects = [(target, LimitVerdict), ...]
        """
        self.last_scan_rejects = []
        kept: List[VisionTarget] = []
        rejects = []
        for t in targets:
            try:
                v = self.calibrator.check_target(t)
            except Exception:
                logger.exception("限位检查异常, 目标按放行处理 (不影响识别)")
                v = None
            diag = getattr(t, "diagnostics", None)
            if not isinstance(diag, dict):
                diag = None
            if v is not None and not v.ok:
                rejects.append((t, v))
                logger.warning("%s", _limits().format_reject(t, v))
                rec = {"target_id": int(getattr(t, "target_id", 0) or 0),
                       "label": t.label or t.class_name, "u": round(t.u_pixel, 1), "v": round(t.v_pixel, 1),
                       "x_mm": round(t.x_mm, 2), "y_mm": round(t.y_mm, 2),
                       "trigger": v.trigger, "axes": list(v.axes), "reason": v.reason}
                rec.update({k: v.detail.get(k) for k in
                            ("tray_xy", "tray_limits_mm", "robot_limits_mm", "tray_margin_mm")})
                self.last_scan_rejects.append(rec)
                if diag is not None:
                    diag.update({"limit_checked": True, "limit_ok": False,
                                 "limit_trigger": v.trigger, "limit_axes": list(v.axes),
                                 "limit_reason": v.reason})
                continue
            if v is not None:
                for w in v.warnings:
                    logger.warning("%s: %s", "视觉限位提示", w)
            if diag is not None:
                # 与 A1 的颜色诊断合并, 不覆盖 (diagnostics 是 dict)
                diag.update({"limit_checked": True, "limit_ok": True,
                             "limit_configured": bool(v.detail.get("robot_limits_configured")) if v else False,
                             "limit_trigger": "", "limit_axes": []})
            kept.append(t)
        if rejects and not kept:
            logger.warning("%s", _limits().format_rejected_all(len(rejects), self.last_scan_rejects))
        return kept, rejects

    def _mark_rejects(self, ann: np.ndarray, rejects) -> None:
        """调试台画面上把被拦目标标红 (只改展示用的标注图, 不影响识别结果)。"""
        try:
            for t, _v in rejects:
                bb = tuple(getattr(t, "bbox", ()) or ())
                if len(bb) == 4:
                    x1, y1, x2, y2 = [int(round(float(c))) for c in bb]
                    cv2.rectangle(ann, (x1, y1), (x2, y2), (0, 0, 255), 3)
                    cv2.putText(ann, "LIMIT", (x1, max(12, y1 - 6)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)
        except Exception:
            logger.exception("标注被拦目标异常 (不影响 scan)")

    # ================================================================== A1 颜色仲裁
    def _arbitrate_colors(self, targets: List[VisionTarget]) -> int:
        """模型类名颜色 (model_color) 与 HSV 投票 (hsv_color) 冲突的告警/记忆/仲裁。

        - 一律 WARNING + 写 t.diagnostics (model_color/hsv_color/color_conflict/color_source);
        - 比赛模式 (config.race_mode()): 同一冲突组合键 shape|model_color|hsv_color
          (**不用位置作键** —— 抖料会把货物挪走) 首次出现 -> 置信度压到 color.conflict_conf
          (默认 0.43, < COMMIT_CONF 0.45) 触发一次抖料重扫, 该键记入记忆; 再次出现 ->
          采信 HSV (颜色/category/label 同步重算); 每个键最多压一次;
        - 记忆 TTL = color.conflict_ttl_s (默认 60s), 每次 scan 清理过期项;
        - 调试模式只告警 + diagnostics, 不压置信度; 不影响其他目标与 scan() 返回结构。
        返回本次冲突目标数 (写入 last_scan, 便于复盘统计)。
        """
        col = getattr(self.cfg, "color", {}) or {}
        ttl = float(col.get("conflict_ttl_s", 60) or 60)
        push_conf = float(col.get("conflict_conf", 0.43))
        now = time.time()
        mem = self._color_conflict_mem
        for k in [x for x, ts in mem.items() if now - ts > ttl]:
            mem.pop(k, None)
        racing = race_mode()
        conflicts = 0
        for t in targets:
            diag = t.diagnostics if isinstance(getattr(t, "diagnostics", None), dict) else None
            if diag is None:
                continue
            mc, hc = diag.get("model_color"), diag.get("hsv_color")
            if not mc or not hc or mc == hc:
                continue
            conflicts += 1
            diag["color_conflict"] = True
            key = f"{t.shape}|{mc}|{hc}"
            logger.warning("颜色冲突: 类=%s shape=%s 类名色=%s HSV=%s 模式=%s 键=%s",
                           t.class_name, t.shape, mc, hc, "比赛" if racing else "调试", key)
            if not racing:
                continue                        # 调试台: 只告警 + diagnostics
            if key in mem:                      # 同一组合再次出现 -> 采信 HSV
                if t.color != hc:
                    t.color = hc
                    t.category = f"{t.shape}|{hc}|{t.info}"
                    t.label = self._label_for(t, hc)
                diag["color_adopted"] = "hsv"
            else:                               # 首次 -> 抖料一次 (每键最多压一次)
                mem[key] = now
                diag["color_conflict_first"] = True
                if t.confidence >= push_conf:
                    t.confidence = round(push_conf - 0.01, 3)
        return conflicts

    def _label_for(self, t: VisionTarget, color: str) -> str:
        """按 detector 的确定性规则重算显示名 (与 _build_target 完全一致)。"""
        from .yolo_detector import display_label_for   # 函数级导入, 避免装配期循环依赖
        meta = (getattr(self.detector, "class_meta", {}) or {}).get(t.class_name, {})
        cn = getattr(self.detector, "color_cn", {}) or {}
        return display_label_for(meta, color, cn, t.shape or "")

    # ================================================================== A3 门禁
    def gate_report(self):
        """
        A3 只读接口: 当前配置的 11 项门禁 (级别 = race_mode() 决定缺省 + calib_config.json
        的 gates 显式覆盖 + IS_GATE_<ID> 环境变量)。不修改任何状态。
        """
        from . import gates as gatesmod
        race = race_mode()
        ctx = gatesmod.build_context(service=self, race=race)
        return gatesmod.evaluate(ctx, race=race, gates_cfg=self.calibrator.gates_cfg)

    def _enforce_gates(self) -> Optional[Any]:
        """
        A3: 比赛模式 (锁文件存在, config.race_mode()) 且有 fail 级门禁 -> logger.error 打印
        全部失败项并抛异常, 让调用进程以非零退出码结束; 无锁 (调试) 只提示, 放行。
        门禁本身不判"是不是比赛" —— 唯一判据就是锁文件, 见 vision/config.py。
        """
        try:
            rep = self.gate_report()
        except Exception:
            logger.exception("视觉门禁检查异常 (按放行处理, 不因门禁自身故障拒绝启动)")
            return None
        if rep.ok:
            for ln in rep.lines():
                logger.info("%s", ln)
            return rep
        for ln in rep.lines():
            logger.warning("%s", ln)
        if not rep.race:
            logger.warning("调试模式 (无锁文件 %s): 上面这些门禁项只提示, 不阻止启动",
                           competition_lock_path())
            return rep
        msg = ("比赛模式 (存在锁文件 %s) 视觉门禁不通过, 拒绝启动:\n  " % competition_lock_path()
               + "\n  ".join(it.line() for it in rep.fails)
               + "\n请先处理上面各项 (现场标定/成像锁定/限位配置), 或删掉锁文件按调试模式启动。")
        logger.error("%s", msg)
        raise RuntimeError(msg)

    # ================================================================== 自检
    def self_check(self, log: bool = True) -> Dict[str, Any]:
        """一次性检查 相机/模型/类别/标定/ROI, 返回报告 (log=True 时写日志)。"""
        rep: Dict[str, Any] = {"ok": True, "problems": [], "hints": [], "config": self.cfg.source}
        g = self._grabber
        frame = g.latest()[0] if g else None
        cam = g.camera if g else None
        rep["camera"] = {"type": self._cam_cfg.get("type"), "connected": bool(g and g.connected),
                         "fps": round(g.fps, 1) if g else 0.0,
                         "desc": cam.describe() if cam else (g.last_error if g else ""),
                         "reconnects": g.reconnects if g else 0,
                         "capabilities": getattr(self, "camera_capabilities", None),
                         "baseline": getattr(self, "camera_baseline", None)}
        if frame is None:
            rep["problems"].append("相机无图像")
        eng = getattr(self.detector, "engine", None)
        if eng is not None:
            rep["engine"] = {"ready": bool(getattr(eng, "is_ready", False)), "desc": eng.describe(),
                             "classes": list(getattr(eng, "class_names", []))}
            if getattr(eng, "notice", ""):
                rep["problems"].append(eng.notice)
            if not rep["engine"]["ready"]:
                rep["problems"].append(f"YOLO 未就绪, 已退回 HSV: {getattr(eng, 'last_error', '')}")
            meta = getattr(self.detector, "class_meta", {})
            miss = [c for c in rep["engine"]["classes"] if c not in meta]
            if miss:
                rep["problems"].append(f"classes.json 缺少类别 {miss}")
        else:
            rep["engine"] = {"ready": False, "desc": "HSV 颜色检测 (未启用 YOLO 后端)"}
        cal = self.calibrator
        cfg_found = os.path.exists(cal.config_path)
        rep["calibration"] = {"calibrated": cal.is_calibrated, "config_found": cfg_found,
                              "points": int(len(cal.src_pixels)),
                              "reproj_error_mm": round(cal.reproj_error_mm, 2),
                              "undistort": cal.camera_matrix is not None,
                              "cam_height_mm": cal.cam_height_mm}
        # 托盘模式下 "未标定" 的真实原因是没有参考点/origin_mm, 由下面 tray 段给出可操作提示, 这里不重复报
        if not cfg_found:
            rep["problems"].append(f"没有标定文件 {cal.config_path}, 正在用默认占位标定, 坐标不可信")
        elif not cal.is_calibrated and not cal.tray_mode:
            rep["problems"].append("标定文件里没有有效标定点, 坐标不可信 (重新标定)")
        elif cal.reproj_error_mm > 2.0:
            rep["problems"].append(f"标定重投影误差 {cal.reproj_error_mm:.1f}mm 偏大, 建议重标")
        if frame is not None:
            w = cal.check_frame_size(frame.shape[1], frame.shape[0])
            if w:
                rep["problems"].append(w)
        if cal.tray_mode:
            if frame is not None and not cal.tray_tracker.locked_live:
                # 与 scan/预览串行: 不持检测锁会和正在用坐标的 scan 交错
                if self._detect_lock.acquire(timeout=3.0):
                    try:
                        self._update_tray([frame])
                    finally:
                        self._detect_lock.release()
            ts = dict(cal.tray_status)
            rep["tray"] = ts
            if not ts.get("ok"):
                rep["problems"].append(f"托盘未定位: {ts.get('msg') or '无画面'}")
            elif not ts.get("live"):
                rep["problems"].append("托盘角点来自上次保存, 本次还没在实时画面里锁定")
            if ts.get("warn"):
                rep["problems"].append(ts["warn"])
            persp = ts.get("perspective") or {}
            if persp.get("msg") and persp.get("method") != "pose":
                rep["problems"].append(
                    f"透视位姿没启用, 已退回"
                    f"{'径向视差' if persp.get('method') == 'radial' else '平面单应'}校正 "
                    f"(相机斜看时高度视差会有偏差): {persp['msg']}")
            if not ts.get("ref_points") and cal.tray_cfg.get("origin_mm") is None:
                rep["problems"].append(
                    "托盘模式没有参考点 (tray.ref_points) 也没有 origin_mm: 机械臂坐标只差一个平移, 不可信。"
                    "下一步: 打开调试台 http://<板子IP>:8090 → 托盘页 → 加参考点 "
                    "(尺子量 2~9 个固定点的托盘坐标 + 机械臂坐标; 接了下位机时用 ./is.sh web --arm, "
                    "点画面会自动读机械臂当前坐标), 或直接填 origin_mm")
            if cal.camera_matrix is None or cal.dist_coeffs is None:
                rep["hints"].append(
                    "未做畸变校正 (calib_config.json 没有 camera_matrix / dist_coeffs): 广角镜头边缘会偏, "
                    "四角与参考点可能对不上。建议: 调试台 → 畸变页 →「一键校正」"
                    "(打印 tools/calib_board_A4.pdf 平铺在托盘上拍一张; 没有打印机可用托盘页的直边估计)")
        rep["roi"] = bool(getattr(self.detector, "roi", None) is not None)
        if hasattr(self.detector, "roi_test_status"):
            rep["roi_test"] = self.detector.roi_test_status()
            mode = rep["roi_test"]["mode"]
            reason = rep["roi_test"]["fallback_reason"]
            if reason:
                message = "托盘内框不可用，检测结果仅供确认" if mode == "conservative" else "高度补偿 ROI 回退像素中心"
                rep["problems"].append(f"{message}: {reason}")
            if mode == "tray_mm":
                rep["hints"].append("框中心/高度平面反投影是近似落点; 实测 height_mm 并回放贴壁难例后再启用现场运行")
        # ---- A2: 限位未配置提示 (WARN 级: 只进 problems 列表, 不改任何退出码) ----
        for note in cal.limit_notes():
            if note not in rep["problems"]:
                rep["problems"].append(note)
        # ---- A3: 门禁并入 problems (每项含当前值与建议; 缺省级别随 race_mode() 变化) ----
        try:
            from . import gates as gatesmod
            gr = self.gate_report()
            rep["gates"] = {"race": bool(gr.race), "ok": bool(gr.ok),
                            "fails": [it.id for it in gr.fails], "warns": [it.id for it in gr.warns],
                            "thresholds": gr.thresholds,
                            "items": [it.as_dict() if hasattr(it, "as_dict") else dict(it.__dict__)
                                      for it in gr.items]}
            for it in gr.items:
                if it.level not in ("warn", "fail"):
                    continue
                if it.id == "robot_limits" and cal.robot_limits_mm is None:
                    continue                    # 已由上面的限位提示覆盖, 不重复报
                line = "%s: %s" % (gatesmod.GATE_LABEL.get(it.id, it.id), it.text)
                if line not in rep["problems"]:
                    rep["problems"].append(line)
        except Exception:
            logger.exception("门禁并入自检失败 (自检其余部分照旧)")
        rep["problems"] += self.warnings
        ev_t, ev = self._tray_event
        if ev and time.time() - ev_t < self.TRAY_EVENT_HOLD_S:
            rep["problems"].append(ev)       # 最近的托盘位移只提示一段时间, 不让自检永久 ok=False
        if ev:
            rep.setdefault("tray", {})["last_event"] = ev
        rep["ok"] = not rep["problems"]
        lvl = logging.INFO if rep["ok"] else logging.WARNING
        if log:
            logger.log(lvl, "视觉自检: 相机=%s | 引擎=%s | 标定=%s 点/%.2fmm | 问题=%s",
                       rep["camera"]["desc"], rep["engine"]["desc"], rep["calibration"]["points"],
                       cal.reproj_error_mm, rep["problems"] or "无")
        return rep

    # ================================================================== 后台
    def _worker_loop(self):
        seq = 0
        n_win, t_win = 0, time.time()
        checked = False
        while not self._stop.is_set():
            g = self._grabber
            r = g.wait_observation(seq, 0.5) if g else None
            now = time.time()
            if r is not None:
                frame, seq = r[:2]
                if not checked:
                    checked = True
                    try:
                        self.self_check()
                    except Exception:
                        logger.exception("自检异常")
                if (self.continuous_detect and not self._preview_hold.is_set()
                        and self._detect_lock.acquire(blocking=False)):
                    try:
                        evidence, reason = self._update_tray([frame], force=False, packets=[r], grabber=g)
                        det = self.detector
                        targets = det.detect_fast(frame) if hasattr(det, "detect_fast") else det.detect(frame)
                        self._guard_backend_targets(targets)
                        if self.calibrator.tray_mode or self.cfg.detect.get("roi_test") == "conservative":
                            self._stamp_pick(targets, evidence, reason)
                        ann = det.annotate(frame, targets)
                    except Exception:
                        logger.exception("预览识别异常")
                        targets, ann = [], frame
                    finally:
                        self._detect_lock.release()
                    with self._lock:
                        self._latest_targets, self._latest_annotated = targets, ann
                    n_win += 1
            if now - t_win >= 1.0:
                self._fps = n_win / (now - t_win)
                n_win, t_win = 0, now

    def _update_tray(self, frames, force: bool = True, *, packets=(), grabber=None,
                     scan_epoch=None):
        """托盘模式: 用新帧刷新托盘定位; 未手动设 ROI 时把托盘内框设为 ROI。调用方持有 _detect_lock。"""
        cal = self.calibrator
        set_live_roi = getattr(self.detector, "set_live_tray_roi", None)
        if set_live_roi is not None:
            set_live_roi([])
        if not getattr(cal, "tray_mode", False):
            # 托盘模式关闭 (或标定被重置成无托盘): 清掉旧推理掩膜, 让 detector 回退 self.roi
            if getattr(self.detector, "_infer_mask_poly", None) is not None \
                    and hasattr(self.detector, "set_infer_mask_poly"):
                self.detector.set_infer_mask_poly([])
            return None, "tray_mode_disabled"
        if not frames:
            self._revoke_pick("tray_observation_missing")
            return None, "tray_observation_missing"
        try:
            epoch = self._pick_epoch if scan_epoch is None else scan_epoch
            reason = ""
            with cal._lock:
                revision = cal.tray_authorization_revision
                before = None if cal.tray_H is None else cal.tray_H.copy()
                for f in frames:
                    st = cal.update_tray(f, force=force)
                    if not st.get("verified"):
                        reason = reason or st.get("authorization_reason") or "tray_observation_unverified"
                if len(frames) > 1 and revision != cal.tray_authorization_revision:
                    reason = reason or "tray_mapping_changed_during_scan"
                revision = cal.tray_authorization_revision
            ev = cal.tray_status.pop("event", "")
            if ev:
                # 只保留最新一条 (文字带位移数值, 追加到 warnings 会去重失效、自检永远不过)
                self._tray_event = (time.time(), ev)
                logger.warning("视觉: %s", ev)
            if set_live_roi is not None and self.cfg.detect.get("roi_test") == "conservative":
                with cal._lock:
                    if not reason and cal.tray_status.get("verified"):
                        set_live_roi(cal.tray_roi_px(expand=False))
            changed = cal.tray_H is not None and (before is None or not np.allclose(before, cal.tray_H))
            if changed and cal.tray_cfg.get("auto_roi", True) and not self.cfg.detect.get("roi") \
                    and hasattr(self.detector, "set_roi"):
                self.detector.set_roi(cal.tray_roi_px())
            # Recompute even if H is unchanged: pose and mask parameters can change independently.
            self._refresh_infer_mask()
            with cal.tray_authorization_lock:
                if not packets or len(packets) != len(frames) or grabber is not self._grabber:
                    return None, reason or "tray_frame_provenance_missing"
                if epoch != self._pick_epoch or revision != cal.tray_authorization_revision:
                    return None, reason or "tray_authorization_revoked"
                generation = grabber.observation_generation
                if not self._running or any(r[3] != generation for r in packets):
                    return None, reason or "tray_camera_changed"
                if cal.tray_status.get("verified"):
                    self._last_tray_packet = (packets[-1][2], generation)
                if reason:
                    return None, reason
                # deadline 在 _stamp_pick 按目标生成时刻重设; 这里给一个基于当前时刻的默认值。
                return {"issuer": self._pick_issuer, "epoch": epoch, "revision": revision,
                        "camera_generation": generation,
                        "deadline": time.monotonic() + self.PICK_PROOF_MAX_AGE_S}, ""
        except Exception:
            self._revoke_pick("tray_observation_error")
            logger.exception("托盘定位异常")
            return None, "tray_observation_error"

    def _refresh_infer_mask(self):
        """把托盘几何投影成推理掩膜多边形, 单独注入 detector (不动中心点判定 self.roi)。"""
        det = self.detector
        if not hasattr(det, "set_infer_mask_poly"):
            return
        poly = []
        try:
            cal = self.calibrator
            if hasattr(cal, "infer_mask_poly_px"):
                max_h = det.max_class_height_mm() if hasattr(det, "max_class_height_mm") else None
                poly = cal.infer_mask_poly_px(max_h)
        except Exception:
            logger.exception("推理掩膜生成失败 (本次回退 ROI)")
            poly = []
        det.set_infer_mask_poly(poly)

    # ------------------------------------------------------------------ 记录
    @property
    def record_dir(self) -> str:
        d = self.cfg.record.get("dir", "records/scans")
        return d if os.path.isabs(d) else os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), d)

    def _enqueue_record(self, raw, ann, targets):
        if not self.cfg.record.get("enabled") or raw is None:
            return
        try:
            self._rec_q.put_nowait((time.time(), raw, ann, [asdict(t) for t in targets]))
        except queue.Full:
            pass

    def _record_loop(self):
        d = self.record_dir
        keep = int(self.cfg.record.get("keep", 300))
        try:
            os.makedirs(os.path.join(d, "raw"), exist_ok=True)
            os.makedirs(os.path.join(d, "ann"), exist_ok=True)
        except Exception as e:
            logger.warning("记录目录不可用 %s: %s", d, e)
            return
        while True:
            ts, raw, ann, tj = self._rec_q.get()
            name = time.strftime("%Y%m%d_%H%M%S", time.localtime(ts)) + f"_{int(ts * 1000) % 1000:03d}"
            try:
                cv2.imwrite(os.path.join(d, "raw", name + ".jpg"), raw, [cv2.IMWRITE_JPEG_QUALITY, 95])
                if ann is not None:
                    cv2.imwrite(os.path.join(d, "ann", name + ".jpg"), ann, [cv2.IMWRITE_JPEG_QUALITY, 80])
                with open(os.path.join(d, "ann", name + ".json"), "w", encoding="utf-8") as f:
                    json.dump(tj, f, ensure_ascii=False, default=str)
                self._rec_n += 1
                if self._rec_n % 20 == 0:
                    raws = sorted(os.listdir(os.path.join(d, "raw")))
                    for old in raws[:-keep] if len(raws) > keep else []:
                        base = os.path.splitext(old)[0]
                        for p in (os.path.join(d, "raw", old), os.path.join(d, "ann", base + ".jpg"),
                                  os.path.join(d, "ann", base + ".json")):
                            try:
                                os.remove(p)
                            except OSError:
                                pass
            except Exception as e:
                logger.debug("记录失败: %s", e)


# ==============================================================================
# 后端注册
# ==============================================================================

def _yolo_detector(calibrator, config=None, meta_path=None):
    from .yolo_detector import YoloWorkpieceDetector
    return YoloWorkpieceDetector(calibrator, config=config, meta_path=meta_path)


def _yolo_service(**kw):
    return VisionService(detector_factory=_yolo_detector, **kw)


def _hsv_service(**kw):
    return VisionService(**kw)


register_vision_backend(VisionBackend(
    name="hsv_color", display_name="HSV 颜色分割 (无模型兜底)",
    service_factory=_hsv_service, camera_factory=lambda **kw: PhysicalCamera(**kw),
    calibrator_factory=CoordinateCalibrator, detector_factory=WorkpieceDetector))

register_vision_backend(VisionBackend(
    name="yolo", display_name="YOLOv8 (RDK X5 BPU / ONNX) + 颜色 + 精定位",
    service_factory=_yolo_service, camera_factory=lambda **kw: PhysicalCamera(**kw),
    calibrator_factory=CoordinateCalibrator, detector_factory=_yolo_detector))
