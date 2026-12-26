# vision/ 快速操作

原理与坐标链见 [`ARCHITECTURE.md`](ARCHITECTURE.md)；签名与配置键见 [`INTERFACE.md`](INTERFACE.md)。

贴边高物体漏检的定位、毫米 ROI 启用与现场验收见 [`HEIGHT_AWARE_ROI.md`](HEIGHT_AWARE_ROI.md)。

## 常用操作

### 1. 无硬件联调

```bash
cd "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
python3 - <<'PY'
from vision import create_vision_service
svc = create_vision_service(backend="hsv_color", continuous_detect=False)
svc.set_camera_source(use_synthetic=True)
svc.start()
targets, frame = svc.scan()
print("targets:", [(t.label, t.x_mm, t.y_mm, t.confidence) for t in targets])
print("frame:", None if frame is None else frame.shape)
svc.stop()
PY
```

### 2. 接真实相机做自检

```bash
export IS_CAM_TYPE=uvc IS_CAM_DEVICE=0
python3 - <<'PY'
from vision import create_vision_service
svc = create_vision_service()
svc.start()
rep = svc.self_check()
print("connected:", rep["camera"]["connected"], "fps:", round(svc.fps, 1))
print("problems:", rep["problems"])
svc.stop()
PY
```

`IS_CAM_TYPE` 可换 `hikrobot` / `replay` / `synthetic`；回放用 `IS_CAM_REPLAY=/path/to/images`。

### 3. 打开网页调试台

```bash
./is.sh web --arm        # 浏览器 http://<板子IP>:8090
```

- 比赛程序运行（`:8088`）时调试台默认拒绝打开相机/串口；现场标定先停比赛程序。
- 视觉页标签（7 个）：状态 / 托盘/标定 / 畸变 / 相机 / 颜色 / 大屏 / 复盘。
- 路由明细见 [`../webui/INTERFACE.md`](../webui/INTERFACE.md)。

### 4. 现场调参顺序

| 步骤 | 操作 | 合格线 |
|---|---|---|
| 1 | 相机页锁定曝光、增益（若模组支持）、白平衡（`1BCF:2281` 推荐 `AWB 收敛冻结` 模式，避免 `wb_temperature` 滞回偏青）→ `应用并保存`；核对“请求/实际”回读与抗频闪（50Hz） | 支持项不再为 `null` 且回读一致；修改曝光/增益/白平衡会使 `imaging_fp` 失配，需重做颜色标定 |
| 2 | 畸变页：A4 棋盘格平铺托盘（压平、别反光）→ `一键校正`；可换位置「再拍一张叠加」2~3 张 | 格线变直；格线误差 ≤ 0.3px 时工具会提示无需校正 |
| 3 | 托盘页：启用托盘模式，填内框 W/H、外沿、壁高、镜头高、axes | 绿框/青框贴实物，误差 ≤ 2 px |
| 4 | 斜视或自动检测不稳时：填 `fixed_px.corners` 四个角 | 青框压在内沿；状态栏出现位姿/焦距 |
| 5 | 托盘/标定：在「画面点选标定」中至少 2 个参考点，建议 9 个；点击画面加机械臂坐标（手动 ROI 在底部折叠栏） | `fit_quality` 平均 ≤ 2 mm、最大 ≤ 4 mm |
| 6 | 盖章参考点 | `python3 -m vision.gates --seal` |
| 7 | 颜色页：逐色采样 → `生成颜色区间` | 采样在锁定曝光之后完成 |
| 8 | 状态页：勾「点哪去哪」，先填抓取高 0 验平面，再填 `height_mm × 0.6` 验高度 | 平均 ≤ 2 mm、最大 ≤ 4 mm |
| 9 | 识别测试：`Scan (比赛同款)` 连续 10 次 | 目标类别、颜色、坐标稳定 |

### 5. 跑门禁

```bash
python3 -m vision.gates --check     # 0=放行 1=有 fail 2=参数错误
python3 -m vision.gates --json
python3 -m vision.gates --seal      # 确认参考点，写 ref_points_fp
```

当前仓库跑 `--check` 预期有若干 warn（高度占位、成像未锁定等），要的是分项报告齐全。

### 6. 换模型

```bash
./convert.sh
```

模型选择规则：`model.path` > `IS_YOLO_MODEL` > `vision/models/` 最新 `.pt` 对应的 `.bin` > `.onnx`。转换门禁与参数见 [`../tools/QUICKSTART.md`](../tools/QUICKSTART.md)。

## 验收方法

```bash
python3 -m unittest vision.test_vision vision.test_vision_gates
```

- 全部 `OK`（当前基线 115 个测试）。
- 合成相机 `scan()` 能返回目标，坐标是有限数值。
- 真实相机：`self_check()["camera"]["connected"] == True`，`fps > 0`，`self_check()["problems"]` 为空或不含相机项。
- `python3 -m vision.gates --check` 能打印 11 个分项；比赛模式下不允许带 fail 启动。
- 点位验收：平均误差 ≤ 2 mm、最大 ≤ 4 mm；托盘叠加误差 ≤ 2 px。
- 放已知高度货物，`抓取高` 填 `height_mm × 0.6`，夹爪对准货物顶面中心。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| `scan()` 返回 `([], None)` | 相机无图/未启动 | 看 `self_check()["camera"]`、`last_scan["error"]`；确认 `camera.type`、设备号、`/dev/video*` |
| 相机频繁掉线 | USB 供电/线缆/分辨率过高 | 降 `camera.width/height/fps`；看 `reconnects` 与 `last_error` |
| 识别框全空、`engine.last_error` 非空 | YOLO 未就绪 | 检查 `model.path`、`vision/models/` 的 `.bin/.onnx`、BPU 库；确认已退回 HSV 还是完全无检测 |
| 模型在跑但抓取点偏几毫米 | 高度投影系数不对 | 量 `classes.json` 的 `height_mm`；必要时填 `proj_h_mm`；重验「点哪去哪」 |
| 颜色红/蓝、黄/橙漂移 | 自动曝光/白平衡 | 相机页锁定三项并 `应用并保存`，然后重做颜色采样 |
| 托盘框乱跳或报长宽比错误 | 相机斜看托盘、反光、未贴黑边 | 用 `tray.fixed_px.corners` 固定四角；外围贴黑边 |
| 坐标整体偏移 | 分辨率/相机/托盘动过，或参考点过期 | `self_check()` 看 `check_frame_size` 告警；重锁托盘、重点参考点并 `--seal` |
| 全部目标被丢弃 | 机械臂限位拦截 | 搜日志 `视觉限位拦截`；检查 `robot_limits_mm` / `IS_ROBOT_LIMITS`；这不是空盘 |
| 比赛模式启动直接退出 | 门禁有 fail | 先跑 `python3 -m vision.gates --check`，按失败项处理；确认不是误开锁文件 |
| 调试台点「一键校正」卡死 | OpenCV OpenCL 挂起 | 确认 `vision/__init__.py` 的 `OPENCV_OPENCL_RUNTIME=disabled` 已生效；新脚本 import cv2 前也要设 |
| 测试卡在畸变校正 | 同上 | 同上；`cv2.ocl.setUseOpenCL(False)` 是运行时兜底 |
