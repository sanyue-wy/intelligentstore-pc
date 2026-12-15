# vision/ 架构

## 1. 职责

把相机画面变成机械臂可执行的 `(x_mm, y_mm)` 目标：取图、检测形状、判定颜色、读信息、多帧融合、按托盘/相机位姿做投影、换算到机械臂坐标，并在发送前做越界拦截。负责视觉自检与比赛门禁、识别结果记录。不负责分盒决策、赛规复核、串口下发和网页路由。

## 2. 在系统中的位置

```
UI/run_competition.py ──scan()──────────────┐
webui/flow_debug.py ──scan()────────────────┤
tools/vision_tool.py ──scan()/detect_now()──┤
                                            ▼
                                   VisionService (service.py)
                                     │ bus.publish
        ┌────────────────────────────┼────────────────────────────┐
        ▼                            ▼                            ▼
 TOPIC_MONITOR_HEARTBEAT     TOPIC_VISION_TARGET          记录线程 → records/scans/
 (moniter 看门狗)             (List[VisionTarget])          raw/ ann/

 VisionService
  ├─ FrameGrabber (cameras/grabber.py) ← create_camera(cfg)
  │    └─ uvc / hikrobot / replay / synthetic
  ├─ CoordinateCalibrator (calibration.py)
  │    └─ tray.py（白色托盘定位、位姿、高度单应）
  └─ detector
       ├─ YoloWorkpieceDetector (yolo_detector.py)
       │    └─ YoloEngine (yolo_engine.py): BPU > ONNX > ultralytics
       └─ WorkpieceDetector (detector.py): HSV 兜底
```

依赖：`cv2`、`numpy`、`MessegeCenter.bus/topics`、`pyserial` 无直接依赖；`YoloEngine` 可选 `hbm_runtime`、`hobot_dnn`、`onnxruntime`、`ultralytics`。被 `UI`、`webui`、`tools/vision_tool.py` 调用。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `interfaces.py` | 4 个 ABC、`VisionTarget` re-export、后端注册表、`create_vision_service()` |
| `service.py` | `VisionService`：生命周期、取图线程协调、scan 多帧融合、心跳、限位过滤、颜色仲裁、记录、后端注册 |
| `config.py` | `VisionConfig`、`load_vision_config()`、环境变量覆盖、`race_mode()` |
| `detector.py` | HSV `WorkpieceDetector`：颜色掩膜、轮廓/几何矩、标注、降采样 |
| `yolo_detector.py` | `YoloWorkpieceDetector`：推理 + GrabCut 精定位 + HSV 颜色投票 + 二维码 + 多帧融合 + 视差投影 |
| `yolo_engine.py` | `YoloEngine`：BPU/ONNX/ultralytics 推理、letterbox、DFL/后处理、NMS、模型自动选择 |
| `calibration.py` | `CoordinateCalibrator`：单应、去畸变、视差、托盘模式、限位、参考点指纹、配置持久化 |
| `tray.py` | 白色托盘检测、`TrayTracker`、刚体求解、残差多项式、位姿估计、高度单应、四角吸附、k1 估计 |
| `gates.py` | 11 项门禁、级别解析、阈值、参考点指纹、CLI |
| `limits.py` | 越界拦截唯一判据：机械臂/托盘/像素三套坐标 |
| `color_calib.py` | 现场 HSV 采样生成 `classes.json` 的 `hsv` 区间 |
| `cameras/grabber.py` | `FrameGrabber`：独立取图线程、帧序号、掉线重连、统计 |
| `cameras/uvc.py` | `PhysicalCamera`、`BaseCamera`、后端探测、设备枚举 |
| `cameras/hikrobot.py` | 海康 MVS 工业相机（未在真实相机验证） |
| `cameras/replay.py` | 图片目录/视频回放 |
| `cameras/synthetic.py` | 无硬件仿真色块画面 |
| `__init__.py` | re-export；`import cv2` 前关闭 OpenCL |
| `test_vision.py` / `test_vision_gates.py` | 基础链路、托盘/透视、门禁/限位测试 |

## 4. 主要流程 / 线程与时序

### 4.1 启动

```
VisionService.start()
  ├─ _enforce_gates()
  │    调试模式：只打印 warn/fail
  │    比赛模式（/tmp/is_competition.lock 存在）：有 fail → 抛异常，进程拒绝启动
  ├─ FrameGrabber(camera_factory, stale_s=camera.stale_s, max_fail=15)
  ├─ on_open → apply_controls() 下发曝光/增益/白平衡
  ├─ grabber.start(wait_first_s=5.0)
  ├─ VisionWorker 线程
  └─ record.enabled → VisionRecorder 线程
```

### 4.2 采集线程

`VisionGrabber` 循环：`camera.read()` → 更新最新帧、`seq`、时间戳、实测 fps。打开失败按 `0.5s → 1s → 2s → 4s → 5s` 退避；连续失败 `max_fail=15` 或超过 `stale_s=2.0` 无新帧则关相机重开。只保留最新帧，不排队。

### 4.3 预览线程（`VisionWorker`）

`wait_frame(seq, 0.5)` 等新帧；首帧后跑一次 `self_check()`。`continuous_detect=True` 时非阻塞抢 `_detect_lock`：`detect_fast()`（无此方法则 `detect()`）→ `annotate()` → 更新 `_latest_*`；有目标时向 `TOPIC_VISION_TARGET` 发布 `targets[0]`。每 1 秒更新 fps、发心跳。抢不到锁直接跳过本帧，不排队。

### 4.4 `scan()`（比赛唯一识别入口）

```
get_fresh_frames(frames=5, timeout_s=3.0, skip=1)
  └─ 无帧 → last_scan={ok:false,error:...}，返回 ([], None)
_detect_lock:
  _update_tray(frames)
  detect_multi(frames, match_px=scan.match_px, min_hit_ratio=scan.min_hit_ratio)
    或 detect(frames[-1])
  _arbitrate_colors(targets)
  annotate(ref, targets)
按 confidence 降序 → target_id=1..N
_filter_limits(targets)  # 越界剔除，写 last_scan_rejects
_latest_targets/_latest_annotated
last_scan = {ok, frames, targets, limit_rejected, grab_ms, detect_ms, rejected, color_conflicts, time}
bus.publish(TOPIC_VISION_TARGET, kept)
_enqueue_record(raw, ann, kept)
```

永不抛异常。识别异常时返回 `([], frames[-1])`。

### 4.5 单帧检测流水线（YOLO 后端）

```
YoloEngine.infer
  → letterbox 到 input_w×input_h（默认 640×640，pad=114）
  → BPU / ONNX / ultralytics 推理
  → DFL/sigmoid 后处理、类无关 NMS（agnostic_nms=True）
  → Detection（原图像素坐标）
_keep 过滤：min_area_px / max_area_px / edge_margin_px / ROI 多边形
_build_target:
  refine=True → GrabCut（大框先缩到约 128px）→ 掩膜质心 + minAreaRect 角度
  颜色：classes.json 的 color > color.source=model 的 model_color > HSV 投票
  HSV 投票：前景掩膜；无掩膜薄壁件取 8%~30% 环带；普通件取中心 50%
  info：classes.json 的 info；decode_qr 为真时按整次 scan 预算解码
  proj_h = proj_h_mm（若有）或 height_mm × parallax_factor（薄壁可用 thin 系数）
  pixel_to_robot(u, v, proj_h)
  label/category/diagnostics 写入 VisionTarget
```

多帧融合 `detect_multi`：逐帧推理；匹配与类别无关，距离阈值 `max(scan.match_px_min, scan.match_ratio × min(框宽, 框高))`；类别按置信度加权投票，位置取中位框；命中帧数 `< ceil(n × min_hit_ratio)` 丢弃；最终在最后一帧精定位。

### 4.6 坐标链

```
像素 (u,v)
  → 去畸变 undistortPoints（有 camera_matrix/dist_coeffs）
  → 托盘模式且有位姿：_img_to_tray(p, height)
       位姿可用 → 高度单应：像素 = K [r1 r2 t + h·n] [x y 1]^T
       位姿不可用 → 径向近似：p' = c + (p - c)·(H - h)/H
     → 托盘 mm
     → 刚体 robot = R·tray + t（1 点用 axes，≥2 点 Kabsch 取镜像/非镜像残差小者）
     → 残差多项式（≥5 点一阶、≥9 点二阶；平均误差不降则自动停用）
  → 非托盘模式：correct_parallax → 单应
机械臂 (x_mm, y_mm)
```

托盘检测：低饱和 + 高亮度（亮度阈值自动 Otsu，下限 90）→ 大核闭运算填洞 → 最大外轮廓 → 去畸变 → 凸包粗四边形 → 每边取贴边点做 Huber 直线拟合 → 相邻边求交得亚像素角点 → 长宽比/面积占比校验。`TrayTracker` 多帧中值，跳变阈值 `jump_px=4.0`，连续 `confirm=3` 帧一致才接受，历史 `history=7`。

固定托盘 `tray.fixed_px` 跳过自动检测，直接用四角；四角可位于壁顶，由 `fixed_z_mm` 指定高度。相机斜看托盘时自动检测的长宽比校验会误报，现场用固定四角。

位姿焦距来源优先级：完整棋盘格 `focal_trusted` > `tray.focal_px` > `cam_height_mm` 反推 > 四角自估（倾角 < 12° 不可靠）。位姿求解失败自动退回平面单应，门禁 `pose` 报出。

### 4.7 门禁与限位

`gate_report()` 每次只读评估 11 项：`ref_points`、`ref_collinear`、`fit_quality`、`residual_poly`、`class_height`、`imaging_locked`、`intrinsics`、`color_imaging`、`robot_limits`、`pose`、`cam_self`。级别：`off|warn|fail`；默认调试 warn、比赛关键项 fail；`calib_config.json` 的 `gates.<id>` 覆盖，`IS_GATE_<ID>` 再覆盖。参考点指纹只由四角、内参、分辨率、`fixed_z_mm`、`axes`、`origin_mm` 六项派生，只比指纹不比时间。

`limits.check_target()` 是 scan、网页「点哪去哪」、`/comm` 手动 MOVE 共用的唯一检查函数。`robot_limits_mm` 是硬拦截；`tray_margin_mm` 默认 `warn`，`drop` 才拦截。未配置即不拦截。

### 4.8 记录

`record.enabled` 时 scan 结果入 `queue.Queue(maxsize=8)`；记录线程写 `record.dir/raw/*.jpg`（质量 95）、`ann/*.jpg`（质量 80）、`ann/*.json`；每 20 组清理超出 `record.keep` 的旧文件。

## 5. 关键设计决策与原因

| 决策 | 原因 |
|---|---|
| `VisionTarget` 只在 `MessegeCenter/topics.py` 定义 | 路由器用 `isinstance` 判载荷，另建类会静默失效 |
| `import cv2` 前设 `OPENCV_OPENCL_RUNTIME=disabled` | RDK X5 容器 OpenCL 上下文坏，`undistortPoints`/`initUndistortRectifyMap` 会无限挂起；BPU 不受影响 |
| 推理只用一把 `_detect_lock` | BPU 模型句柄非线程安全；scan 优先，预览抢不到锁直接跳过 |
| `scan()` 永不抛异常 | 比赛流程不能因一次取图/识别异常中断 |
| 比赛模式唯一判据是锁文件 | 不引入第二套“比赛模式”开关；`UI/run_competition.py` 与 vision 用同一路径 |
| 门禁调试 warn、比赛 fail | 现场调试不被拦住；比赛前把问题变成启动失败 |
| 越界拦截只有一个函数 | 识别结果、网页点选、手动 MOVE 三条路径判据一致 |
| 颜色以 HSV 为权威 | 模型只认形状，换颜色不用重训；模型类名颜色只做冲突检测 |
| 托盘当标定板 | 相机碰歪后不用重做 9 点标定；参考点固定在托盘坐标里 |
| 斜视用高度单应而非径向缩放 | 径向公式只在光轴垂直托盘时成立；斜视高度误差可达数十毫米 |
| 多帧融合半径按目标大小自适应 | 固定 25px 对小件偏大、对大件偏小 |
| 二维码预算按整次 scan | 防止低置信度目标先耗尽预算，高置信度目标没机会解码 |

## 6. 不变量与禁区

- 不改 `VisionTarget` 原 16 个字段名/语义；新增信息只能放 `diagnostics`。
- 不新建第二份 `VisionTarget` 或从别处 re-export。
- 心跳必须保持 1Hz、`module_name="vision"`，否则 moniter 3 秒看门狗误报离线。
- 任何新脚本直接 `import cv2` 前必须设 `OPENCV_OPENCL_RUNTIME=disabled`。
- 不绕过 `limits.check_target()` 发坐标；不绕过 `_enforce_gates()` 启动比赛。
- `YoloEngine.infer()` 不得并发调用；共享实例必须由 `_detect_lock` 保护。
- 托盘坐标约定不能改：原点为画面左上内框角，+x 向右，+y 向下。
- 配置优先级不能反转：环境变量 > 配置文件 > 默认值。
- 相机掉线时 `scan()` 必须返回 `([], None)` 并继续后台重连，不能抛异常。
- `classes.json` 的类别以模型类名为键；不能用 `id` 直接查 `class_meta`。
- 不把 `model_color` 当成最终颜色（`color.source=hsv` 时它只用于冲突检测）。

## 7. 失败模式与处理

| 失败 | 处理 |
|---|---|
| 相机打不开/读帧失败 | `FrameGrabber` 指数退避重开，上限 5 秒；`last_error` 进心跳与自检 |
| 相机长时间无新帧 | 超过 `stale_s=2.0` 判掉线，关闭重开 |
| 模型未就绪 | `YoloWorkpieceDetector` 退回 HSV `_hsv_fallback`，`self_check` 记 `problems` |
| 推理异常 | `_infer()` 捕获，本帧返回 `[]`，不拖垮采集线程 |
| 无帧 scan | `last_scan.ok=False`，返回 `([], None)` |
| 识别异常 scan | 返回 `([], frames[-1])`，日志记录 |
| 目标越界 | 从返回/发布/记录中剔除，写 `last_scan_rejects` 与 WARNING；全部越界时明确日志，不伪装成空盘 |
| 颜色冲突 | 写 `diagnostics`；比赛模式首次压置信度触发一次抖料，再次出现采信 HSV |
| 信息解不出且 `require_info=true` | `info="unknown"`，置信度压到 `0.43` |
| 位姿求解失败 | 退回平面单应，门禁 `pose` 报 fail |
| 门禁自身异常 | 按放行处理，不因门禁故障拒绝启动 |
| 记录目录不可写 | 记录线程退出，识别不受影响 |

## 8. 已知限制与遗留问题

- `HikrobotCamera` 按 MVS SDK 3.x/4.x 接口编写，未在真实相机上验证。
- HSV 降采样 `IS_VISION_SCALE < 0.75` 会明显漏检；默认 `1.0` 关闭。
- 当前 `classes.json` 23 个类别 `height_mm` 全为占位 `30`；`thin_wall`、`info`、`proj_h_mm` 未填写。`require_info` 默认 `false`。
- 斜视托盘用自动检测会因图像长宽比误报，现场应使用 `tray.fixed_px.corners`。
- `color.tray_white_balance` 默认关闭；默认 `white_s_max=45` 时真实增益通常只有约 `[0.94, 1.14]`。
- 预览线程只发布 `targets[0]`，完整列表由 `scan()` 发布。
- `DEFAULT_BACKEND` 与配置默认后端不一致，详见 [`INTERFACE.md`](INTERFACE.md) 第 7 节。
- 仓库内 `calib_config.json` 的内参来源为 `one-shot`；完整棋盘格标定的现场效果未在仓库内验证。
- 旧交接文档中的现场数值（倾角、焦距、四角）会随相机/托盘位置变化，不应写死；以 `calib_config.json` 与门禁输出为准。
