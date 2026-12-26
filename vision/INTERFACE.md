# vision/ 接口契约

视觉模块的唯一契约源是 `vision/interfaces.py`。上层通过 `create_vision_service()` 拿 `VisionServiceBase`，只调用 `scan()` 等门面方法；相机、标定器、检测器是可替换部件。数据类 `VisionTarget` 定义在 `vision/interfaces.py`，为全仓唯一定义处，不得另建一份。

## 1. 对外类 / 函数

### 1.1 后端注册（`vision/interfaces.py`）

| 函数 / 成员 | 签名 | 说明 |
|---|---|---|
| `VisionBackend` | `dataclass(name, display_name, service_factory, camera_factory=None, calibrator_factory=None, detector_factory=None)` | 一个可插拔视觉实现 |
| `register_vision_backend` | `register_vision_backend(backend: VisionBackend, *, replace: bool = True) -> None` | 名称空抛 `ValueError`；`service_factory` 不可调用抛 `TypeError`；重名且 `replace=False` 抛 `ValueError` |
| `list_vision_backends` | `list_vision_backends() -> List[str]` | 已注册名称 |
| `get_vision_backend` | `get_vision_backend(name: Optional[str] = None) -> VisionBackend` | `None` 取 `DEFAULT_BACKEND`；未注册抛 `KeyError` |
| `create_vision_service` | `create_vision_service(bus: Optional[Any] = None, backend: Optional[str] = None, **kwargs) -> VisionServiceBase` | 后端优先级：参数 `backend` > `IS_VISION_BACKEND` > `vision_config.json` 的 `backend` > `DEFAULT_BACKEND` |

`DEFAULT_BACKEND = "hsv_color"`。

内置后端（`vision/service.py` 导入时注册）：

| name | display_name | service_factory | detector_factory |
|---|---|---|---|
| `hsv_color` | HSV 颜色分割 (无模型兜底) | `VisionService(bus)` | `WorkpieceDetector` |
| `yolo` | YOLOv8 (RDK X5 BPU / ONNX) + 颜色 + 精定位 | `VisionService(bus, detector_factory=_yolo_detector)` | `YoloWorkpieceDetector` |

两个后端的 `camera_factory` 都是 `PhysicalCamera`，`calibrator_factory` 都是 `CoordinateCalibrator`。`VisionService` 实际用 `create_camera(cfg)` 建相机，不调用后端的 `camera_factory`。

`VisionCapabilities`（dataclass）：`supports_hsv_tuning: bool = True`、`supports_mask_preview: bool = True`、`requires_physical_camera: bool = False`、`extra: Dict[str, Any]`。

### 1.2 服务门面

`VisionServiceBase`（ABC，`interfaces.py`）：

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `__init__(bus: Optional[Any] = None)` | 保存 `bus`，建 `_lock` |
| `is_running` | `@property -> bool` | 采集/识别线程是否运行 |
| `fps` | `@property -> float` | 识别帧率；未运行 0.0 |
| `capabilities` | `@property -> VisionCapabilities` | 默认全 True |
| `set_camera_source` | `set_camera_source(use_synthetic: bool = True, device_id: int = 0)` | 切换图像源，运行中自动重启 |
| `start` / `stop` | `start()` / `stop()` | `stop` 可重复调用 |
| `get_latest_frame_and_targets` | `() -> Tuple[Optional[np.ndarray], List[VisionTarget]]` | 标注图 + 目标，返回副本 |
| `get_latest_raw_frame` | `() -> Optional[np.ndarray]` | 原图副本；默认实现返回 `None` |
| `get_fresh_frames` | `(n: int = 1, timeout_s: float = 2.0) -> List[np.ndarray]` | 调用之后的新帧 |
| `scan` | `(n_frames: int = 5, skip_frames: int = 1) -> Tuple[List[VisionTarget], Optional[np.ndarray]]` | 比赛唯一识别入口，永不抛异常 |
| `detector` | `@property -> Optional[WorkpieceDetectorBase]` | getter 读 `_detector`；setter 写 `_detector` |

`VisionService`（`service.py`，实现类）：

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `(*, detector_factory=None, continuous_detect: bool = True, config: Optional[VisionConfig] = None)` | 仅限关键字参数；构造 `CoordinateCalibrator` 和检测器 |
| `set_camera_source` | `(use_synthetic: bool = True, device_id=0)` | `use_synthetic=True` 强制 `type=synthetic`；`device_id` 非 0 覆盖 UVC 设备号 |
| `set_camera_config` | `(**overrides)` | 合并 `_cam_cfg`，运行中自动 `stop()`/`start()` |
| `start` | `()` | 先跑门禁；建 `FrameGrabber`，等待首帧最多 5 秒；起 `VisionWorker`、记录线程 |
| `stop` | `()` | 停线程，`join(timeout=2.0)`，停采集 |
| `get_latest_frame_and_targets` | `() -> Tuple[Optional[np.ndarray], List[VisionTarget]]` | 无标注图时返回原图 |
| `get_latest_raw_frame` | `() -> Optional[np.ndarray]` | 原图副本 |
| `get_last_scan_frames` | `() -> Optional[Dict[str, Any]]` | **只读调试用，不参与抓取**；在 `scan()` 内留存 `{"ref","ann","infer","time"}` 浅拷贝 dict（ndarray 按引用，调用方不得修改；`infer` 仅在非比赛且开启推理预览时拷贝保存），无图或异常分支置 `None` |
| `get_fresh_frames` | `(n: int = 1, timeout_s: float = 2.0, skip: int = 0) -> List[np.ndarray]` | 先丢 `skip` 帧 |
| `detect_now` | `(frame: np.ndarray) -> List[VisionTarget]` | 持 `_detect_lock` 单帧检测；异常返回 `[]` |
| `scan` | `(n_frames: Optional[int] = None, skip_frames: Optional[int] = None) -> Tuple[List[VisionTarget], Optional[np.ndarray]]` | 缺省取 `scan.frames=5`、`scan.skip_frames=1`、`scan.timeout_s=3.0` |
| `self_check` | `(log: bool = True) -> Dict[str, Any]` | 相机/模型/类别/标定/ROI/托盘/门禁报告 |
| `gate_report` | `() -> GateReport` | 11 项门禁只读评估 |
| `camera` | `@property` | 当前相机实例或 `None` |
| `camera_connected` | `@property -> bool` | 最近一帧未超过 `stale_s` |
| `record_dir` | `@property -> str` | 相对 `record.dir` 按工程根目录解析 |
| `last_scan` | `Dict[str, Any]` | 上次 scan 的耗时、目标数、拒绝数等 |
| `last_scan_rejects` | `List[Dict[str, Any]]` | 上次 scan 被限位拦下的目标证据 |
| `warnings` | `List[str]` | 启动时配置告警 |

`scan()` 副作用：持 `_detect_lock` 调 `detector.detect_multi()`（不存在则 `detect()`）；按置信度降序重排并写 `target_id=1..N`；用 `CoordinateCalibrator.check_target()` 过滤越界目标；写 `last_scan`；按 `record.enabled` 入队存图。线程安全：识别与预览共用一把推理锁；`scan()` 可在调用线程阻塞至 `scan.timeout_s`。

### 1.3 相机与采集（`vision/cameras/`）

| 类 / 函数 | 签名 | 说明 |
|---|---|---|
| `VisionCamera` | ABC：`open() -> bool`、`close()`、`is_opened() -> bool`、`read() -> Tuple[bool, Optional[np.ndarray]]`、`frame_size -> (w, h)` | `read()` 返回 BGR uint8；可选 `set_exposure(exposure_us)`、`set_gain(gain_db)`（不支持可返回 `None`）、`set_white_balance(kelvin)`，默认 `False`；UVC 另提供 `probe_controls()`、`capabilities`、`get_control()`、`set_control()`、`get_exposure_us()`、`get_white_balance_kelvin()`、`freeze_white_balance(settle_s=1.5)`、`apply_baseline(baseline, power_line_hz=50)`、`reset_to_driver_defaults()` |
| `CameraInfo` | `dataclass(kind="unknown", model="", serial="", width=0, height=0, fps=0.0, extra={})` | 相机描述 |
| `FrameGrabber` | `(camera_factory: Callable[[], VisionCamera], stale_s: float = 2.0, max_fail: int = 15)` | 独立取图线程，只留最新帧 |
| `FrameGrabber.start` | `(wait_first_s: float = 5.0) -> bool` | 期间拿到首帧返回 `True`，失败后台继续重试 |
| `FrameGrabber.stop` | `()` | 停线程并关相机 |
| `FrameGrabber.running` / `fps` / `connected` | `@property` | 线程存活 / 实测帧率 / 最近帧未超 `stale_s` |
| `FrameGrabber.latest` | `() -> (frame 引用, seq, ts)` | 返回内部引用，调用方只读 |
| `FrameGrabber.wait_frame` | `(after_seq: int, timeout_s: float) -> Optional[(frame 副本, seq)]` | 等 `seq > after_seq` |
| `FrameGrabber.fresh_frames` | `(n: int, timeout_s: float, skip: int = 0) -> List[np.ndarray]` | 先丢 `skip` 帧 |
| `FrameGrabber.add_listener` | `(fn: Callable[[np.ndarray, int], None])` | 每帧在采集线程回调 |
| `create_camera` | `(cfg: Dict[str, Any]) -> VisionCamera` | 按 `cfg["type"]` 取工厂；未知类型抛 `KeyError` |
| `register_camera` | `(name: str, factory: CameraFactory)` | 工厂签名 `factory(cfg) -> VisionCamera` |
| `list_cameras` | `() -> List[str]` | 内置 `hikrobot`、`replay`、`synthetic`、`uvc` |
| `apply_controls` | `(cam: VisionCamera, cfg: Dict[str, Any]) -> Dict[str, Any]` | 顺序下发 `apply_baseline`（若有）→ `exposure_us` → `gain_db` → `wb_kelvin`；核心三键取值 `True`/`False`/`"unsupported"`，另附 `baseline` 与 `unsupported` 列表 |

相机实现构造参数：

| 类 | 构造 |
|---|---|
| `PhysicalCamera` | `(device_id=0, width=640, height=480, backend=None, fps=None, fourcc=None, max_read_failures=30, auto_reopen=True, warmup_reads=3)` |
| `SyntheticCamera` | `(width=640, height=480)` |
| `ReplayCamera` | `(path: str, fps=10.0, loop=True, width=0, height=0)`；目录循环 `*.jpg/*.jpeg/*.png/*.bmp`，视频循环播放 |
| `HikrobotCamera` | `(serial="", exposure_us=None, gain_db=None, wb_kelvin=None, timeout_ms=1000, extra_nodes=None, swap_rb=False, **_)` |

### 1.4 坐标标定（`vision/calibration.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `CoordinateCalibrator.__init__` | `(config_path: Optional[str] = None)` | 路径优先级：参数 > `IS_CALIB_CONFIG` > `vision/calib_config.json` |
| `check_frame_size` | `(w: int, h: int) -> Optional[str]` | 与标定分辨率不一致时返回告警文本 |
| `compute_matrix` | `()` | 由 `src_pixels`/`dst_robot_mm` 求单应与逆矩阵 |
| `set_calibration_points` | `(src_pts: List[Tuple[float, float]], dst_pts: List[Tuple[float, float]])` | 少于 4 组或数量不等抛 `ValueError` |
| `correct_parallax` | `(u: float, v: float, height_mm: float) -> (u, v)` | 需 `cam_height_mm > 0` 与光心 |
| `pixel_to_robot` | `(u: float, v: float, height_mm: float = 0.0) -> (x_mm, y_mm)` | 去畸变 → 托盘/单应 → 刚体 → 残差；结果四舍五入 2 位 |
| `robot_to_pixel` | `(x_mm: float, y_mm: float) -> (u, v)` | 逆映射；结果 1 位小数 |
| `check_robot_xy` | `(x_mm: float, y_mm: float) -> LimitVerdict` | 只查机械臂限位 |
| `check_target` | `(target, height_mm: float = 0.0) -> LimitVerdict` | 用目标的像素/托盘/机械臂三套坐标查限位 |
| `limit_notes` | `() -> List[str]` | 自检提示；未配置只提示不报错 |
| `current_ref_points_fp` | `() -> str` | 参考点指纹 sha1 前 12 位 |
| `seal_ref_points` | `(stamp: Optional[str] = None, persist: bool = True) -> dict` | 写 `ref_points_fp`/`ref_points_verified_at` |
| `save_config` | `()` | 写 `calib_config.json` |
| `load_config` | `() -> bool` | 文件不存在返回 `False`，内存保留默认占位标定 |
| `update_tray` | `(frame: Optional[np.ndarray], force: bool = False) -> dict` | 重新检测托盘；固定托盘直接应用四角 |
| `configure_tray` | `(updates: dict) -> dict` | 网页改托盘参数，立即生效；调用方再 `save_config()` |
| `set_tray_ref_points` | `(pixel_pts: List[Tuple[float, float]], robot_pts: List[Tuple[float, float]], keep_manual: bool = True) -> dict` | 像素 + 机械臂坐标 → 托盘参考点，并盖章 |
| `set_intrinsics` | `(camera_matrix, dist_coeffs, persist: bool = False, source: str = "")` | `source` 以 `chessboard` 开头时焦距可信 |
| `tray_roi_px` | `() -> List[List[float]]` | 托盘内框外扩 `roi_margin_mm` 的像素多边形 |
| `pixel_to_tray` | `(u: float, v: float, height_mm: float = 0.0) -> (x_t, y_t)` | 像素 → 托盘 mm |
| `tray_to_pixel` | `(pts_mm) -> np.ndarray` | 托盘 mm → 像素 |
| `tray_overlay_px` | `() -> dict` | 外框、内框、原点、+x/+y 叠加 |

托盘坐标约定：原点为画面左上内框角（托盘底面内壁），`+x` 沿画面向右、长度 `inner_w_mm`，`+y` 沿画面向下、长度 `inner_h_mm`。属性 `tray_mode`、`tray_fixed` 为只读判断。

### 1.5 检测器与推理引擎

抽象基类（`interfaces.py`）：

| ABC | 契约成员 |
|---|---|
| `VisionCalibrator` | `pixel_to_robot(u, v) -> (x_mm, y_mm)`、`robot_to_pixel(x_mm, y_mm) -> (u, v)` |
| `WorkpieceDetectorBase` | `color_ranges: Dict[str, ColorRange]`、`get_color_mask(hsv, color_name) -> np.ndarray`、`update_color_range(color_name, lower, upper)`、`detect(bgr_frame) -> List[VisionTarget]`、`annotate(bgr_frame, targets) -> np.ndarray` |
| `InferenceEngineBase` | `is_ready: bool = False`、`last_error: str = ""`、`class_names: List[str]`、`infer(bgr) -> List[Detection]`、`describe() -> str` |

`WorkpieceDetector`（`detector.py`，HSV 后端）：

| 成员 | 签名 / 值 | 说明 |
|---|---|---|
| `__init__` | `(calibrator: Optional[CoordinateCalibrator] = None, scale: Optional[float] = None)` | `scale` 缺省读 `IS_VISION_SCALE`，非法回退 `1.0` |
| `color_ranges` | `Dict[str, ColorRange]` | 预设红/绿/蓝/黄等 HSV 阈值 |
| `get_color_mask` | `(hsv: np.ndarray, color_name: str) -> np.ndarray` | 返回 uint8 0/255 |
| `update_color_range` | `(color_name, lower, upper, lower2=None, upper2=None)` | 未传第二区间时保留旧值 |
| `detect` | `(bgr_frame: np.ndarray) -> List[VisionTarget]` | 降采样在内部完成并还原坐标 |
| `annotate` | `(bgr_frame: np.ndarray, targets: List[VisionTarget]) -> np.ndarray` | 返回标注图 |

`YoloWorkpieceDetector`（`yolo_detector.py`，继承 `WorkpieceDetector`）：

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `(calibrator: Optional[VisionCalibrator] = None, engine: Optional[InferenceEngineBase] = None, meta_path: Optional[str] = None, refine: Optional[bool] = None, config=None)` | 未传 `engine` 时按配置构造 `YoloEngine`；`meta_path` 缺省 `vision/classes.json` |
| `detect` | `(bgr_frame) -> List[VisionTarget]` | 单帧；引擎不可用自动 `_hsv_fallback` |
| `detect_fast` | `(bgr_frame) -> List[VisionTarget]` | 只推理不精定位，实时预览用 |
| `detect_multi` | `(frames: Sequence[np.ndarray], min_hits: Optional[int] = None, match_px: float = 25.0, min_hit_ratio: float = 0.5) -> (List[VisionTarget], Optional[np.ndarray])` | 多帧融合，返回参考帧 |
| `using_yolo` | `@property -> bool` | 引擎 `is_ready` |
| `set_roi` | `(polygon)` | 传空清除 ROI |
| `engine` | `InferenceEngineBase` | 推理引擎实例 |
| `class_meta` | `Dict[str, dict]` | 以模型类名为键的 `classes.json` 条目 |
| `meta_path` | `str` | 当前类别表路径 |
| `rejected` | `Dict[str, int]` | 最近一次过滤原因计数 |

`YoloEngine`（`yolo_engine.py`）：

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `(model_path=None, class_names=None, conf_thresh=None, iou_thresh=None, agnostic_nms=True, max_det=40, backend=None, class_conf=None)` | 阈值缺省 `0.40`/`0.50`，可被 `IS_YOLO_CONF`/`IS_YOLO_IOU` 覆盖 |
| `infer` | `(bgr: np.ndarray) -> List[Detection]` | 坐标已还原到输入原图并做 NMS；未就绪返回 `[]` |
| `describe` | `() -> str` | 后端、模型名、输入尺寸、pre/infer/post 耗时 |
| `is_ready` / `last_error` / `class_names` / `notice` / `backend` | 属性 | 引擎状态与提示 |
| `resolve_model_path` | `(explicit: Optional[str] = None) -> Optional[str]` | 显式 > `IS_YOLO_MODEL` > `vision/models/` 自动选择 |
| `is_bpu_available` | `() -> bool` | 能否导入 `hbm_runtime` / `hobot_dnn` |

HSV 降采样函数：`sanitize_vision_scale(raw, *, source="参数") -> float`、`resolve_vision_scale(explicit=None) -> float`；常量 `VISION_SCALE_ENV="IS_VISION_SCALE"`、`DEFAULT_VISION_SCALE=1.0`。

### 1.6 数据契约

`VisionTarget`（定义在 `vision/interfaces.py`，全仓唯一定义处）：

| 字段 | 默认值 | 含义 |
|---|---|---|
| `target_id` | `0` | 本次 scan 内序号 |
| `color` | `"red"` | 颜色名 |
| `shape` | `"cube"` | 形状键 |
| `confidence` | `0.95` | 置信度 |
| `u_pixel`, `v_pixel` | `0.0` | 原图像素坐标 |
| `x_mm`, `y_mm` | `0.0` | 机械臂坐标 |
| `class_name` | `""` | 模型类名 |
| `label` | `""` | 大屏中文名 |
| `info` | `""` | 图案/文字/二维码信息 |
| `category` | `""` | `形状|颜色|信息` |
| `bbox` | `()` | `(x1, y1, x2, y2)` 像素 |
| `angle_deg` | `0.0` | 最小外接矩形角度 |
| `hits` | `1` | 多帧融合命中帧数 |
| `timestamp` | 当前时间 | 时间戳 |
| `diagnostics` | `{}` | 旁路诊断，约定键见下 |

`diagnostics` 约定键：`model_color`、`hsv_color`、`color_conflict`、`color_adopted`、`color_conflict_first`、`color_source`、`category_core`、`proj_h_mm`、`parallax_factor`、`qr_decoder`、`qr_ms`、`qr_budget_exhausted`、`info_missing`、`limit_checked`、`limit_ok`、`limit_configured`、`limit_trigger`、`limit_axes`、`wb_reason`、`wb_pixels`、`wb_gain`。

`ColorRange`：`name: str`、`lower: np.ndarray`、`upper: np.ndarray`、`lower2: Optional[np.ndarray] = None`、`upper2: Optional[np.ndarray] = None`。OpenCV 色相范围 0~179。

`Detection`：`cls_id: int`、`name: str`、`conf: float`、`x1/y1/x2/y2: float`；属性 `cx`、`cy`、`w`、`h`。

`CameraInfo` 见 1.3。

## 2. HTTP 接口

无。视觉调试台路由不归本模块，见 [`../webui/INTERFACE.md`](../webui/INTERFACE.md)。

## 3. 消息 topic

无。原消息总线发布与心跳已随消息中心和监控模块一并移除，上层直接调用 `VisionService.scan()` 等接口。

## 4. 配置文件

优先级：环境变量 > 配置文件 > 代码默认值。

### 4.1 `vision/vision_config.json`

| 键 | 默认值 | 说明 |
|---|---|---|
| `backend` | `"yolo"` | `yolo` / `hsv_color` |
| `require_info` | `false` | 信息维度必填；解不出写 `unknown` 并压置信度 |
| `camera.type` | `"uvc"` | `uvc` / `hikrobot` / `replay` / `synthetic` |
| `camera.device` | `0` | UVC 设备号或 `/dev/videoX` |
| `camera.width` / `height` | `640` / `480` | 采集分辨率 |
| `camera.fps` | `30` | 采集帧率 |
| `camera.fourcc` | `"MJPG"` | 像素格式 |
| `camera.serial` | `""` | 工业相机序列号；空取第一台 |
| `camera.path` | `""` | 回放路径 |
| `camera.loop` | `true` | 回放循环 |
| `camera.exposure_us` | `null` | 曝光微秒；`null` 自动 |
| `camera.gain_db` | `null` | 增益 dB；`null` 自动 |
| `camera.wb_kelvin` | `null` | 白平衡色温 K；`null` 自动 |
| `camera.power_line_hz` | `50` | 抗频闪频率（`0`/`50`/`60`）；不进入 `imaging_fp` |
| `camera.baseline` | `{}` | 画质基线字典；空表示驱动默认（`backlight_compensation` 默认 `0`）；不进入 `imaging_fp` |
| `camera.wb_mode` | `"manual"`（仓库配置设 `"auto_freeze"`） | `manual` 写 `wb_kelvin`；`auto_freeze` 先开 `auto_wb=1` 收敛再锁 `auto_wb=0`（规避 `1BCF:2281` 滞回 bug）；不进入 `imaging_fp` |
| `camera.wb_freeze_s` | `1.5` | `auto_freeze` 收敛读帧秒数；不进入 `imaging_fp` |
| `camera.swap_rb` | `false` | 红蓝互换 |
| `camera.stale_s` | `2.0` | 超过该秒数无新帧判掉线 |
| `model.path` | `""` | 空则自动选择 |
| `model.backend` | `""` | `bpu` / `onnx` / `ultralytics` |
| `model.conf` / `iou` | `0.40` / `0.50` | 置信度 / NMS IoU |
| `model.max_det` | `40` | 最大检测数 |
| `model.class_conf` | `{}` | 按类置信度阈值 |
| `detect.refine` | `true` | GrabCut 精定位 |
| `detect.decode_qr` | `true` | 允许二维码解码 |
| `detect.parallax_factor` | `0.6` | 抓取投影高度 = 物体高度 × 该值 |
| `detect.parallax_factor_thin` | `null` | 薄壁件专用系数；`null` 同上 |
| `detect.min_area_px` / `max_area_px` | `250` / `0` | 框面积过滤；`0` 不限制 |
| `detect.roi` | `[]` | 像素多边形 `[[u,v],...]`；空不限制 |
| `detect.edge_margin_px` | `0` | 贴边丢弃距离 |
| `detect.qr_budget_ms` | `500` | 整次 scan 的二维码预算；`0` 不解码 |
| `detect.require_info_conf` | `0.43` | 信息解不出时压到的置信度，须 `< 0.45` |
| `scan.frames` | `5` | 融合帧数 |
| `scan.skip_frames` | `1` | 先丢帧数 |
| `scan.min_hit_ratio` | `0.5` | `min_hits = ceil(frames × min_hit_ratio)` |
| `scan.match_px` | `25` | 旧固定匹配半径；`match_ratio <= 0` 时生效 |
| `scan.match_ratio` | `0.35` | 自适应半径比例 |
| `scan.match_px_min` | `12` | 自适应半径下限 px |
| `scan.timeout_s` | `3.0` | 取帧超时 |
| `record.enabled` | `true` | 每次 scan 存原图/标注图/目标 json |
| `record.dir` | `"records/scans"` | 相对工程根目录 |
| `record.keep` | `300` | 环形保留组数 |
| `color.source` | `"hsv"` | `hsv` / `model` |
| `color.tray_white_balance` | `false` | 托盘白基准归一化 |
| `color.wb_gain_min` / `wb_gain_max` | `0.7` / `1.4` | 增益限幅 |
| `color.wb_min_pixels` | `200` | 白斑最少像素 |
| `color.conflict_ttl_s` | `60.0` | 颜色冲突记忆 TTL |
| `color.conflict_conf` | `0.43` | 比赛模式首次冲突压到的置信度 |

环境变量：`IS_VISION_CONFIG`、`IS_VISION_BACKEND`、`IS_CAM_TYPE`、`IS_CAM_DEVICE`、`IS_CAM_SERIAL`、`IS_CAM_REPLAY`、`IS_CAM_W`、`IS_CAM_H`、`IS_CAM_FPS`、`IS_CAM_FOURCC`、`IS_CAM_EXPOSURE`、`IS_CAM_GAIN`、`IS_CAM_WB`、`IS_CAM_POWER_LINE`、`IS_CAM_WB_MODE`、`IS_CAM_WB_FREEZE_S`、`IS_YOLO_MODEL`、`IS_YOLO_BACKEND`、`IS_YOLO_CONF`、`IS_YOLO_IOU`、`IS_YOLO_IMGSZ`、`IS_PARALLAX_FACTOR`、`IS_PARALLAX_FACTOR_THIN`、`IS_SCAN_FRAMES`、`IS_VISION_RECORD`、`IS_VISION_RECORD_DIR`、`IS_COLOR_SOURCE`、`IS_CONFLICT_TTL_S`、`IS_CONFLICT_CONF`、`IS_TRAY_WB`、`IS_TRAY_WB_GAIN_MIN`、`IS_TRAY_WB_GAIN_MAX`、`IS_TRAY_WB_MIN_PIXELS`、`IS_COMPETITION_LOCK`、`IS_REQUIRE_INFO`、`IS_QR_BUDGET_MS`、`IS_REQUIRE_INFO_CONF`、`IS_MATCH_RATIO`、`IS_MATCH_PX_MIN`、`IS_VISION_SCALE`、`IS_VISION_CLASSES`。

### 4.2 `vision/classes.json`

| 键 | 类型 | 说明 |
|---|---|---|
| `color_names` | `{颜色: 中文名}` | 大屏色名 |
| `class_aliases` | `{源类名: 目标类名}`，可选 | 检测层把源类别归并到目标类别（如 `hemisphere`/`cone`→`sphere`、`triangular_prism`→`tetrahedron`）；模型索引不变 |
| `classes[]` | 数组 | 每项 `id`、`name`、`shape_cn`、`color`、`height_mm`、`model_color` |
| `classes[].thin_wall` | `bool`，可选 | 薄壁/空心件 |
| `classes[].proj_h_mm` | `float`，可选 | 投影平面高度；填了优先于 `height_mm × 系数` |
| `classes[].info` | `str` 或 `{text,qr,template_set,decode_qr}`，可选 | 信息维度声明 |
| `classes[].decode_qr` | `bool`，可选 | 该类是否尝试扫码 |
| `hsv` | 对象 | `white_s_max`、`white_v_min`、`black_v_max`、`hue_bins`、`imaging_fp` |

当前仓库 23 个类别，`height_mm` 均为占位值 `30`；`thin_wall`/`info`/`proj_h_mm` 未填写。

### 4.3 `vision/calib_config.json`

路径优先级：`CoordinateCalibrator(config_path)` > `IS_CALIB_CONFIG` > `vision/calib_config.json`。

| 键 | 默认值 | 说明 |
|---|---|---|
| `src_pixels` / `dst_robot_mm` | 4 点占位 | 点位模式标定点，一一对应 |
| `reproj_error_mm` | `0.0` | 点位模式重投影误差 |
| `camera_matrix` / `dist_coeffs` | 无 | 相机内参/畸变；没有则不去畸变 |
| `cam_height_mm` | `0.0` | 光心到托盘底面竖直高度；`0` 关闭 |
| `principal_px` | 无 | 光心像素；缺省取内参或画面中心 |
| `image_size` | 无 | 标定时分辨率 |
| `tray.enabled` | `false` | 托盘模式 |
| `tray.inner_w_mm` / `inner_h_mm` | `0.0` / `0.0` | 内框尺寸 |
| `tray.rim_mm` / `rim_height_mm` | `0.0` / `0.0` | 外沿 / 壁高 |
| `tray.axes` | `["tray_x","tray_y"]` | 机械臂 +X/+Y 对应托盘方向 |
| `tray.ref_points` | `[]` | `{tray_mm, robot_mm, src}` |
| `tray.residual` | `"auto"` | `auto`/`none` |
| `tray.white_s_max` | `70` | 白色分割饱和度上限 |
| `tray.white_v_min` | `0` | 亮度下限；`0` 自动 Otsu |
| `tray.min_area_ratio` | `0.10` | 托盘最小面积占比 |
| `tray.aspect_tol` | `0.08` | 长宽比容差 |
| `tray.jump_px` / `confirm` / `history` | `4.0` / `3` / `7` | 跳变阈值 / 确认帧 / 历史长度 |
| `tray.redetect_every` | `15` | 每 N 帧复查托盘 |
| `tray.auto_roi` / `roi_margin_mm` | `true` / `6.0` | 自动 ROI / 外扩 |
| `tray.corners_px` | `[]` | 上次锁定角点 |
| `tray.fixed_px` | `{}` | 固定托盘 `corners`/`x,y,w,h`/`x1,y1,x2,y2` + `image_size` |
| `tray.origin_mm` | `null` | 无参考点时的托盘原点 |
| `tray.fixed_z_mm` | `0.0` | 固定四角所在高度 |
| `tray.perspective` | `"auto"` | `auto` / `off` |
| `tray.focal_px` | `null` | 焦距像素 |
| `robot_limits_mm` | `null` | `{x_min,x_max,y_min,y_max}`；`null` 不拦截 |
| `tray_margin_mm` | `null` | 出托边距；`null` 不检查 |
| `tray_margin_action` | `"warn"` | `warn` / `drop` |
| `gates` | `{}` | `{"<门禁id>": "off|warn|fail"}` |
| `gate_thresholds` | `{}` | 门禁阈值覆盖 |
| `ref_points_fp` | 无 | 参考点指纹 |
| `ref_points_verified_at` | 无 | 仅展示 |
| `intrinsics_source` | 无 | `chessboard...` 时焦距可信 |
| `prev_intrinsics` | 无 | 上一版内参备份 |

环境变量：`IS_CALIB_CONFIG`、`IS_CAM_HEIGHT_MM`、`IS_ROBOT_LIMITS="x_min,x_max,y_min,y_max"`、`IS_TRAY_MARGIN_MM`、`IS_TRAY_MARGIN_ACTION`、`IS_GATE_<ID>`、`IS_GATE_TH_<KEY>`。

门禁 id：`ref_points`、`ref_collinear`、`fit_quality`、`residual_poly`、`class_height`、`imaging_locked`、`intrinsics`、`color_imaging`、`robot_limits`、`pose`、`cam_self`。

默认阈值：`min_ref_points=3`、`collinear_area_ratio=0.02`、`collinear_min_angle_deg=5.0`、`fit_scale_lo=0.97`、`fit_scale_hi=1.03`、`fit_mean_err_mm=2.0`、`fit_max_err_mm=4.0`、`class_height_ratio=0.8`、`residual_min_gain_mm=0.05`。

## 5. 命令行

| 命令 | 参数 | 退出码 |
|---|---|---|
| `python3 -m vision.gates --check` | `--calib`、`--vision-config`、`--classes`、`--quiet` | `0` 放行；`1` 有 fail；`2` 参数错误 |
| `python3 -m vision.gates --json` | 同上 | 同上，输出 JSON |
| `python3 -m vision.gates --seal` | `--calib`、`--at` | `0` |

`--check` 只读，不打开相机。`--seal` 会写 `calib_config.json` 的 `ref_points_fp`。

## 6. 契约外但上层在用的属性

| 属性 / 方法 | 实际归属 | 签名 / 类型 | 使用方 |
|---|---|---|---|
| `vision.detector.engine` | `YoloWorkpieceDetector.engine` | `InferenceEngineBase`（通常 `YoloEngine`）；`WorkpieceDetector` 无此属性 | `UI/run_competition.py`、`tools/vision_tool.py`、`VisionService.self_check()` |
| `detect_multi` | `YoloWorkpieceDetector` | `(frames, min_hits=None, match_px=25.0, min_hit_ratio=0.5) -> (targets, frame)` | `VisionService.scan()` 先 `hasattr` 再调用 |
| `detect_fast` | `YoloWorkpieceDetector` | `(bgr_frame) -> List[VisionTarget]` | `VisionService._worker_loop()` 先 `hasattr` 再调用 |
| `using_yolo` | `YoloWorkpieceDetector` | `@property -> bool` | `tools/vision_tool.py` |
| `rejected` | `YoloWorkpieceDetector` | `Dict[str, int]` | `tools/vision_tool.py` |
| `class_meta` / `meta_path` / `hsv_cfg` / `color_cn` | `YoloWorkpieceDetector` | dict / str | `tools/vision_tool.py`、`VisionService.self_check()` |
| `set_roi(polygon)` / `roi` | `YoloWorkpieceDetector` | 方法 / `np.ndarray` | `tools/vision_tool.py`、`VisionService._update_tray()` |
| `require_info` / `require_info_conf` / `color_source` / `wb_enabled` | `YoloWorkpieceDetector` | bool / float / str | 门禁、调试台、`_build_target` |
| `VisionService.calibrator` | `VisionService` | `CoordinateCalibrator` | `gates.build_context()`、`VisionService.self_check()` |
| `VisionService.cfg` / `warnings` / `last_scan` / `last_scan_rejects` | `VisionService` | `VisionConfig` / list / dict / list | `webui`、`tools/vision_tool.py`、复盘 |
| `VisionService.camera` / `camera_connected` / `detect_now` / `self_check` / `gate_report` / `set_camera_config` | `VisionService` | 见 1.2 | `tools/vision_tool.py`、`webui` |
| `CoordinateCalibrator.tray_cfg` / `tray_status` / `tray_pose` / `tray_tracker` / `focal_trusted` / `raw_config` | `CoordinateCalibrator` | 属性 | `gates.py`、`yolo_detector.py`、调试台 |

替换后端时，`engine`、`detect_multi`、`detect_fast` 必须一并实现，否则 `scan()` 退化为单帧 `detect()`，预览也退化为 `detect()`。

## 7. 不一致

| 位置 | `interfaces.py` 契约 | 代码现状 |
|---|---|---|
| 默认后端 | `DEFAULT_BACKEND = "hsv_color"` | `VisionConfig.backend` 默认 `"yolo"`，`vision_config.json` 也是 `"yolo"`；`create_vision_service()` 先读配置，因此实际默认是 `yolo` |
| `VisionServiceBase.scan` | `scan(n_frames: int = 5, skip_frames: int = 1)` | `VisionService.scan(n_frames=None, skip_frames=None)`，缺省值来自 `scan.frames=5`、`scan.skip_frames=1` |
| `VisionServiceBase.get_fresh_frames` | `(n=1, timeout_s=2.0)` | `VisionService.get_fresh_frames(n=1, timeout_s=2.0, skip=0)`，多一个 `skip` |
| `VisionCalibrator.pixel_to_robot` | `(u, v)` 两参数 | `CoordinateCalibrator.pixel_to_robot(u, v, height_mm=0.0)`，检测器按三参数调用 |
| `WorkpieceDetectorBase.update_color_range` | `(color_name, lower, upper)` | `WorkpieceDetector.update_color_range(..., lower2=None, upper2=None)` |
| `VisionServiceBase.start` | 文档称“失败时不向外抛异常” | 比赛模式且门禁有 fail 时 `_enforce_gates()` 抛异常拒绝启动；调试模式只告警 |
| `VisionServiceBase.capabilities` | 默认 `VisionCapabilities()` | `VisionService.capabilities` 返回 `extra={"camera_type","engine"}`，且恒为 `supports_hsv_tuning=True` |
| `VisionServiceBase` 抽象方法集 | 未声明 `camera`、`camera_connected`、`detect_now`、`self_check`、`gate_report`、`set_camera_config` | 实现类提供这些公开成员，上层直接使用 |
| `VisionBackend.camera_factory` | 后端可提供相机工厂 | `VisionService` 实际用 `create_camera(cfg)`，不使用后端的 `camera_factory` |


## 白基准空间地图（2026-12-17）

本节是 `color.wb_spatial` 的新增契约；原有 `/api/wb` 仍只负责旧全局白基准参数。视觉页“相机”内提供空间地图的参数、空盘建图和状态，普通流程复位不得删除地图。

### HTTP 与共享服务

| 路由 | 服务入口 | 语义 |
|---|---|---|
| GET `/api/wb/map` | `VisionService.white_map_status()` | 返回设置、地图摘要、实际生效状态与不可用原因 |
| POST `/api/wb/map/config` | `white_map_config(payload)` | 只更新白名单参数；`save` 区分本次应用与持久化；不接收文件路径 |
| POST `/api/wb/map/build` | `white_map_build(payload)` | 要求 `empty_confirmed=true`；在检测锁下采新鲜原始帧、构建并保存；不调用 Scan 或发布可抓取目标 |
| POST `/api/wb/map/load` | `white_map_load()` | 从可信配置固定路径读取已保存地图；不接受调用者指定路径 |

写接口沿用网页调试台认证；参数错误、忙/不满足前置条件和读取/保存失败必须返回可行动原因，不得以 HTTP 成功冒充建图成功。参数应用和地图采集是不同操作。地图建立/加载失败保留旧图，但旧图仍需通过当前身份校验才可生效。

`white_map_status()` 的状态至少区分 `settings`（当前参数）、`map`（载入地图摘要或空）、`active`、`reason`、`path`。地图摘要包含身份、行列数、采集帧数、有效格数和覆盖率；不能将空间地图显示成一组整盘通道增益。

### 图像与颜色域

- 地图保存每格 BGR 白底参考、HSV 诊断统计和质量；低饱和白色 H 不参与色相差补偿。
- 按托盘底面几何和裁剪图的原图位置读取连续局部增益，只用于 YOLO 后的 HSV 颜色投票；不改变原图、模型输入、精定位和坐标安全链。
- `color_correct_frame(frame)` 返回 `(corrected_frame, metadata)`，让颜色采样与识别使用同一校正域；元数据标记模式和地图身份。不能混用旧地图、原始图和新地图的样本生成同一批颜色阈值。
- 空间模式有效时不叠加旧全局白平衡；空间模式关闭才保留旧 `tray_white_balance` 行为。空间请求启用但地图无效时返回单位增益并明确告警，不静默改走在线全局补偿。
- 纯 `hsv_color` 分割后端不在本次空间颜色投票接入范围，不能显示为已应用空间地图。

### 持久化与失效

设置保存在实际选择的视觉配置 `color.wb_spatial` 中；地图独立为版本化 JSON，相对地图路径以该配置目录解析，不依赖启动工作目录。地图只在显式空盘建图时更新，不在日常 Scan 过程中学习。

地图身份覆盖图像尺寸、底面几何/托盘尺寸、相机成像参数、镜头/畸变和相关标定。身份不匹配或文件损坏时不可生效。光源是否被换掉仍需操作员确认，不能仅靠配置指纹自动证明。网格和取样参数变动需重建；强度变化不要求重采白底，但需核对分类阈值。

默认空间模式关闭。默认参数与现场操作见根目录《调参文档.md》第6.2节。新增离线测试不代表已完成现场颜色准确率或机械臂安全验收。
