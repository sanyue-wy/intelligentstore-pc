# tools/ 架构

## 1. 职责

提供比赛之外的离线工具链：把训练好的 YOLOv8 `.pt` 转成 RDK X5 BPU `.bin` 并做部署门禁，提供视觉调试台命令行入口、自检/采集/测速/回归，标定相机内参与固定托盘，以及在 PC/云上训练模型。不负责运行时分拣流程、视觉算法实现和 HTTP 路由契约（路由归 `webui/`），也不在比赛程序运行时改模型。

## 2. 在系统中的位置

```
PC / 云                         RDK X5 板子 / intelligentstoring 容器
┌──────────────┐                ┌────────────────────────────────────────────┐
│ tools/train.py│──best.pt──────▶│ vision/models/*.pt                         │
│ tools/data.yaml│               │        │ ./convert.sh                     │
└──────────────┘                │        ▼                                   │
                                │ tools/convert_model.py                     │
┌──────────────┐  ssh/wsl       │   ├─ ultralytics 导出 6 头 ONNX            │
│ 笔记本 x86   │◀───────────────│   ├─ 对拍、校准、门禁判定                  │
│ hb_mapper    │──.bin/log─────▶│   └─ 判定通过才写 vision/models            │
└──────────────┘                │        │                                   │
                                │        ▼                                   │
                                │ vision/yolo_engine  ──▶ 运行时推理          │
                                │                                            │
┌──────────────┐                │ tools/vision_tool.py                       │
│ 浏览器 :8090 │◀──HTTP─────────│   web / check / capture / bench / regress  │
└──────────────┘                │        │                                   │
                                │        ▼                                   │
                                │ vision.create_vision_service()             │
                                │                                            │
┌──────────────┐                │ tools/calib_intrinsics.py                  │
│ 打印棋盘格   │──照片─────────▶│ tools/set_tray_fixed.py                    │
└──────────────┘                │        │                                   │
                                │        ▼                                   │
                                │ vision/calib_config.json                   │
                                └────────────────────────────────────────────┘
```

依赖：`ultralytics`、`torch`、`onnx`、`onnxsim`、`opencv`、`numpy`、`hb_mapper`（仅 x86 编译机）、`ssh`。被 `convert.sh`、`is.sh`、`webui/settings.py`、`vision` 配置读取方使用。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `convert_model.py` | 9 步转换流水线、A7 门禁纯函数、远程编译、部署与归档 |
| `convert_config.json` | 远程编译机配置 + 门禁阈值；`_` 开头为注释 |
| `test_convert_model.py` | 门禁/选图/配置/不落盘行为的纯逻辑单测（40 个） |
| `vision_tool.py` | `web` / `check` / `capture` / `bench` / `regress` 五个子命令；`web` 内含 HTTP 路由分发（契约见 `webui/INTERFACE.md`） |
| `calib_intrinsics.py` | 棋盘格完整内参标定 + 一键单张畸变校正 + 生成 A4 棋盘格 PDF |
| `set_tray_fixed.py` | 把托盘内框像素位置/四角/原点/轴向写入 `vision/calib_config.json` |
| `train.py` | YOLOv8 训练固定超参，数据来自 `tools/data.yaml` |
| `data.yaml` | 训练数据路径与 `names:`；`names` 由转换脚本自动重写 |
| `calib_board_A4.pdf` | 12×8 内角点棋盘格，一键校正用 |
| `build/` | 转换工作区与 `incoming/` 上传暂存区 |
| `.convert_ssh/` | 远程编译 SSH 密钥 |
| `.web_token` | 网页调试台口令 |

## 4. 主要流程 / 状态机 / 线程与时序

### 4.1 `convert_model.py` 转换流水线

`TOTAL_STEPS = 9`，每步失败即停：

```
解析参数
 ├─ --setup-remote -> cmd_setup_remote() -> 退出
 ├─ 定位 .pt：显式路径；否则 models/ 中 mtime 最新
 ├─ 板上且 .pt 不在 models/ -> 复制进 models/
 ├─ 计算 sha16、输入尺寸（默认长边 640、32 倍数）
 ├─ 计算产物名：{name}_{w}x{h}.onnx、{name}_bayese_{w}x{h}_nv12.bin
 ├─ 工作区 tools/build/{prefix}/
 ├─ load_gate_cfg() + 命令行覆盖
 ├─ --dry-run -> 只读选图/读日志/decide()/打印 -> 退出
 ├─ 已有同 sha 的 .bin 且无 --force 且无 --deploy -> "已是最新" 退出
 ├─ 决定编译方式
 ├─ reuse = 同 sha 的 ONNX 已存在且工作区有 model.onnx 且无 --force
 ├─ [reuse=false] step1 读类别；step2 导出 ONNX；step3 对拍；
 │                step4/5 只打印，类别同步与写盘推迟
 ├─ step6 生成校准数据（少于 calib_min_images -> 退出 3）
 ├─ step7 编译（local/docker/remote）
 ├─ step8 解析余弦相似度；有 regression_dir 时跑回归
 ├─ step9 板上且 BPU 可用时 verify_bin() 得一致率
 ├─ decide() -> print_decision()
 ├─ 判定通过 -> apply_decision()：归档旧模型、写 ONNX/.bin/元数据、同步类别
 └─ --deploy -> scp 到板子
```

关键约束：step4/5 不写 `vision/models`；`decide()` 是纯函数，不读文件、不联网、不看硬件。

### 4.2 编译方式选择

```
mode = --compiler
auto:
  非 ARM 且 which(hb_mapper) -> local
  非 ARM 且 which(docker)    -> docker
  已配置 remote               -> remote
  否则                        -> none
--onnx-only -> mode = none
```

`ON_BOARD = platform.machine() in (aarch64, arm64)`。`local` / `docker` 调 `hb_mapper`；`remote` 走 SSH；`none` 只出 ONNX。

### 4.3 远程编译（笔记本）

`remote_argv()` 组装：

```
windows: ssh <host> wsl [-d <distro>] -e bash -lc "<cmd>"
linux:   ssh <host> bash -lc "<cmd>"
```

ssh 固定选项：`ControlMaster=auto`、`ControlPath=/tmp/.cvt_ssh_%r@%h_%p`、`ControlPersist=600`、`StrictHostKeyChecking=accept-new`、`ConnectTimeout=8`、`ServerAliveInterval=15`；`IS_SSH_BATCH=1` 加 `BatchMode=yes`；有 `tools/.convert_ssh/id_ed25519` 则 `-i`。

时序：探测 `hb_mapper` → tar.gz 上传 `model.onnx`、`config.yaml`、`calib_data/` → 远端执行 `HB_CMDS` → tar 取回 `bpu_model_output/` 和 `*.log`。上传/取回超时 600s，探测默认 25s（setup 时 60s）。

### 4.4 部署原子性

```
decide(cfg, m) 纯判定
  ├─ onnx_ok=False -> 不部署
  ├─ has_bin=False -> 只部署 ONNX（无 reasons 时 deploy=True）
  ├─ bpu_load_ok=False -> 不部署（--force 也不豁免）
  ├─ cosine < cosine_min -> --force 记 note，否则不部署
  └─ consistency < consistency_min -> --force 记 note，否则不部署
```

`apply_decision()` 只在 `deploy=True` 且非 dry-run 时执行：`retire_old_models()` 把非当前 sha 的 `.bin`/`.onnx` 和更早 `.pt` 移到 `models/old/`，再写新 ONNX、`.bin`、同名 `.json` 元数据。任何失败路径都不动 `vision/models`。

### 4.5 `vision_tool.py web`

```
cmd_web()
 ├─ _competition_running(): 读 /tmp/is_competition.lock 的 pid，os.kill(pid, 0)
 │    为真且无 --force -> 打印原因，exit 2
 ├─ build_service(): 设 IS_CAM_TYPE/IS_CAM_REPLAY/IS_YOLO_MODEL，
 │    create_vision_service() -> start()
 ├─ _web_token(): IS_WEB_TOKEN > tools/.web_token > 生成 6 位数字
 ├─ --arm: create_comm_client() -> connect(None)；失败只告警
 ├─ 加载 UI.run_report 的 RUNS_DIR / list_runs
 └─ ThreadingHTTPServer 提供 :8090；路由与页面在 webui/ 契约
```

机械臂「点哪去哪」用进程内锁，同时只允许一个请求；坏请求回 400/500，不终止服务。

### 4.6 标定写入

`calib_intrinsics.py --one`：自动识别棋盘格尺寸（`BOARD_SIZES`），求径向畸变 k1/k2，写 `camera_matrix`、`dist_coeffs`、`intrinsics_source`。完整模式用 `--cols/--rows/--square` 多图标定，`RMS < 0.5px` 为好。

`set_tray_fixed.py`：写 `tray.fixed_px`（`image_size` + 四角/矩形）、`tray.enabled=True`、`tray.inner_w_mm/inner_h_mm`、可选 `origin_mm`、`axes`、`fixed_z_mm`、`cam_height_mm`；写前备份 `.bak`。有 `ref_points` 时 `origin_mm` 不生效。改完重启视觉程序生效。

### 4.7 单测加载方式

`tools` 不是包，`test_convert_model.py` 用 `importlib.util.spec_from_file_location` 按文件路径加载 `convert_model.py`，不执行 `hb_mapper`、不联网、不碰真实 `vision/models`；不部署场景用临时目录 + 哈希快照证明文件未变。

## 5. 关键设计决策与原因

| 决策 | 原因 |
|---|---|
| 门禁判定通过前不碰 `vision/models` | 避免「旧模型已移走、新模型未部署」的空档；失败时继续用上一版 |
| 阈值放 `convert_config.json` + 环境变量 | 现场调参不改代码；单测可注入临时配置 |
| 远程 x86 编译 | `hb_mapper` 只有 x86_64；`rdkx5-yolo-mapper` 只提供 manylinux x86_64 wheel，ARM X5 无法本地编译 |
| 导出 6 头 NHWC ONNX | 与地瓜官方 Model Zoo 的 `Detect_forward` 一致：每个 stride 输出 `cls(1,H,W,nc)` + `bbox(1,H,W,64)` |
| 校准图优先取 `dataset/hard_cases` | 难例覆盖每类，量化误差更可控 |
| 训练只认形状、`hsv_h=0` | 颜色交给 HSV 判定；色相增强会把红/橙、蓝/浅蓝互相增强成对方 |
| 一键单张畸变校正 | 平面棋盘格单图即可求 k1/k2；焦距/主点固定，像素去畸变只依赖 k/f²，不需要精确方格尺寸 |
| 托盘支持四角 + `--cam-height` | 相机斜看时托盘在画面里是梯形，矩形模型不成立 |
| `--force` 只绕过余弦/一致率 | `.bin` 装不上、ONNX 对拍不过属于硬错误，不能强制上线 |

## 6. 不变量与禁区

1. 判定不通过或 `--dry-run` 时，`vision/models/` 下不写、不覆盖、不移动任何文件。
2. 类别同步（`classes.json` / `data.yaml`）必须发生在判定通过之后，避免「类别已换、模型未部署」。
3. `imgsz` 高宽都必须是 32 的倍数；类别数恰好 64 时拒绝转换（cls 与 bbox 的 64 通道无法区分）。
4. `--force` 不豁免 `.bin` 加载失败和 ONNX 对拍失败。
5. 远程取回二进制流时 stderr 必须与 stdout 分开（`capture=True` 用 `stderr=PIPE`），绝不能 `2>&1`。
6. 远程命令字符串不能含双引号和 `$`（要穿过 Windows cmd 与远端 shell 两层解析）。
7. Windows 模式 `wsl_distro` 必须与笔记本 `wsl -l -v` 完全一致。
8. `vision_tool.py` / `calib_intrinsics.py` 必须在 `import cv2` 前设置 `OPENCV_OPENCL_RUNTIME=disabled`；RDK X5 容器 OpenCL 上下文不可用，`undistortPoints` 会挂起。
9. `tools` 不是包；不要靠 `import tools.convert_model` 加载。
10. 上传的 `.pt` 只进 `tools/build/incoming/`，不直接进 `vision/models/`。
11. `classes.json`、`data.yaml` 的类别顺序必须跟模型走。
12. HTTP 路由契约只写在 `webui/INTERFACE.md`，本模块不重复定义。

## 7. 失败模式与处理

| 现象 | 原因 | 处理 |
|---|---|---|
| 退出码 3，`仍在使用上一版模型` | 余弦/一致率/ONNX 对拍不达标，或校准图不足 | 补现场图；换 `--cal-type mix`；确认数据后 `--force` |
| 退出码 4 | 远程编译机连不上 | 等笔记本上线重跑 `./convert.sh`；ONNX 已可用 |
| `WSL_E_DISTRO_NOT_FOUND` | `wsl_distro` 与笔记本发行版名不符 | `wsl -l -v` 查准确名称，`--wsl-distro <名>` 重配 |
| `not a gzip file` / 取回失败 | 远程 stderr 混入二进制流 | 代码已分离 stderr；手工调试不要 `2>&1` |
| 远程命令报 `ls 不是内部或外部命令` | Windows cmd 剥掉了引号 | 板侧脚本已避免双引号/`$`；手工测试用外单内双 |
| `--int16` 日志显示优化参数为空 | pip 版 `rdkx5-yolo-mapper` 静默忽略 `set_all_nodes_int16` | 不要在该工具链上继续尝试 int16/per-channel |
| bbox 余弦低、cls 高 | 0.99 对 bbox/DFL 原始输出过严；校准图不代表新模型 | 采新图、`--cal-type mix`；有证据时 `--force` |
| ONNX 对拍一致率 < 95% | 导出补丁或输入尺寸不对 | 停止，保留 `.pt` 和输出交维护者 |
| `vision_tool.py web` 退出 2 | 比赛程序正在运行 | `./is.sh race off` 或执行页停止；确需调试加 `--force` |
| 网页打不开 | `--host 127.0.0.1` 或端口被占 | 用默认 `0.0.0.0`；换 `--port` |
| 忘记网页口令 | 口令在启动日志/文件 | `cat tools/.web_token`，或 `IS_WEB_TOKEN=xxxx ./is.sh web` |
| 采不到图/标定失败 | 相机离线或曝光/白平衡未锁 | 检查 `/dev/video0`；调试台相机页锁定参数 |

## 8. 已知限制与遗留问题

1. `verify_bin()` 只取 `images[:10]`、`verify_onnx()` 只取 `images[:8]`；`images` 是 `--calib` 指定图，未指定时取默认图目录第一处。旧扫描图不挪走，验证会一直用旧图。
2. `cosine_min=0.99` 对 YOLOv8 int8 的 bbox/DFL 原始输出偏严；0.96~0.98 是常见水平。
3. pip 版工具链忽略 `set_all_nodes_int16`，`per_channel` 被接受但指标不变。
4. `--force` 会全量重转，耗时约 15~20 分钟（ARM 导出 + 上传 + 远端量化编译 + 取回 + 板上验证）。
5. 远程编译依赖笔记本在线；笔记本是 DHCP，换网络后要改 `remote`。
6. `tools/build/` 只增不减，没有自动清理；候选模型留在工作区供排查。
7. `vision_tool.py` 同时承载 CLI 和 :8090 路由分发，文件较大；路由契约已迁到 `webui/`，代码尚未拆分。
8. `convert_model.py` 的 docstring/报错仍指向旧 `tools/GUIDE.md`。
9. 训练数据要求：每类至少 150 个实例，覆盖朝向/倒伏/贴边/相邻；验证集必须来自另一次重新摆放，不能从同一批连拍随机切。
10. 相机离线时无法采图、重标颜色和验证参考点。
