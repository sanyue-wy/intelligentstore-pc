# tools/ 接口契约

本模块不提供可 import 的公开 API，只有命令行入口和配置文件。契约源文件：`convert_model.py`、`vision_tool.py`、`calib_intrinsics.py`、`set_tray_fixed.py`、`convert_config.json`。运行时视觉/流程/通讯的 HTTP 契约不在这里。

## 1. 对外类 / 函数

无。`tools` 不是包，`convert_model.py` 里的纯函数（`decide(cfg, m)`、`plan_calib(cfg, general, hard_by_class=None)`、`load_gate_cfg(path=None)`、`calib_shortage(cfg, n)`）只被 `tools/test_convert_model.py` 用 `importlib` 按文件路径加载，不属于对外 API。

## 2. HTTP 接口

无。调试台 :8090 的全部 HTTP 路由（视觉、流程、通讯、完整、设置）见 [`../webui/INTERFACE.md`](../webui/INTERFACE.md)。路由分发代码虽然在 `tools/vision_tool.py` 的 `cmd_web()` 内，契约归 `webui/`。

## 3. 消息 topic

无。

## 4. 配置文件

### 4.1 `tools/convert_config.json`

远程编译机配置 + A7 部署门禁阈值。以 `_` 开头的键（`_说明`、`_门禁说明`）是注释，`save_remote_cfg()` 原样保留，代码不读取其值。

| 键 | 类型 | 代码内置默认 | 仓库文件当前值 | 取值范围 / 说明 |
|---|---|---|---|---|
| `remote` | string | `""` | `19149@192.168.52.163` | `用户名@IP`；空 = 未配置远程编译机 |
| `remote_type` | string | `"windows"` | `"windows"` | `windows`（Windows OpenSSH + WSL）\| `linux`（Linux/WSL 内 sshd） |
| `wsl_distro` | string | `""` | `"Ubuntu-22.04"` | Windows 模式下的 WSL 发行版名，必须与 `wsl -l -v` 完全一致；空 = 默认发行版 |
| `remote_dir` | string | `"~/rdk_convert"` | `"~/rdk_convert"` | 笔记本 WSL 内的临时工作目录 |
| `remote_init` | string | `""` | `""` | 编译前执行的命令，如 `source ~/miniconda3/bin/activate rdk` |
| `ssh_port` | int | `22` | `22` | SSH 端口 |
| `calib_max_images` | int | `200` | `200` | 量化校准图上限，`max(1, n)` |
| `calib_min_images` | int | `20` | `20` | 少于该张数拒绝部署，退出码 3 |
| `cosine_min` | float | `0.99` | `0.99` | 所有输出余弦相似度下限 |
| `consistency_min` | float | `0.85` | `0.85` | BPU 与 ONNX 一致率 `hit/tot` 下限 |
| `hard_cases_dir` | string | `"dataset/hard_cases"` | 同左 | 难例目录，子目录名 = 类别名；有则优先用作校准图 |
| `regression_dir` | string | `"dataset/regression"` | 同左 | 回归目录，子目录名 = 类别名；有则跑类别正确率 |

门禁阈值优先级（高到低）：命令行 > 环境变量 > 本文件 > 代码内置默认。

| 环境变量 | 覆盖键 |
|---|---|
| `IS_CALIB_MAX` | `calib_max_images` |
| `IS_CALIB_MIN` | `calib_min_images` |
| `IS_COSINE_MIN` | `cosine_min` |
| `IS_CONSISTENCY_MIN` | `consistency_min` |
| `IS_COMPILE_HOST` | `remote`（`load_remote_cfg()` 读取） |
| `IS_SSH_BATCH=1` | 给 ssh 加 `BatchMode=yes` |

命令行只有三个门禁覆盖：`--calib-max` → `calib_max_images`，`--hard-cases` → `hard_cases_dir`，`--regression` → `regression_dir`。`cosine_min`、`consistency_min`、`calib_min_images` 没有同名命令行参数。

`--setup-remote` 保存时保留所有非 `_` 键，因此门禁阈值不会丢。模型管理 CLI 见下文 `5.7 model_cli.py` 及 `AI_MODEL_WORKFLOW.md`。

### 4.2 关联文件

| 路径 | 写入方 | 读取方 | 内容 |
|---|---|---|---|
| `vision/calib_config.json` | `calib_intrinsics.py`、`set_tray_fixed.py` | `vision` | `camera_matrix`、`dist_coeffs`、`intrinsics_source`、`tray.*`、`cam_height_mm` |
| `vision/calib_config.json.bak` | `set_tray_fixed.py` | 人工 | 写入前备份 |
| `vision/classes.json` / `.bak` | `convert_model.py` `sync_classes()` | `vision` | 类别顺序跟模型；已有中文名/颜色/高度保留，新类补 `shape_cn`/`color`/`height_mm=30` |
| `tools/data.yaml` | `convert_model.py` `sync_classes()` | `train.py` | 只重写 `names:` 段，顺序与模型一致 |
| `tools/.convert_ssh/id_ed25519` | `--setup-remote` | `convert_model.py` | 远程编译 SSH 私钥 |
| `tools/build/<name>_bayese_<w>x<h>_nv12/` | `convert_model.py` | `convert_model.py` | 转换工作区：`model.onnx`、`config.yaml`、`calib_data/`、`bpu_model_output/`、日志 |
| `vision/models/` | `convert_model.py`（判定通过后） | `vision` | `{name}_{w}x{h}.onnx`、`{prefix}.bin`、同名 `.json` 元数据 |
| `vision/models/old/` | `convert_model.py` `retire_old_models()` | 人工 | 非当前 `.pt` 转出的旧 `.bin`/`.onnx` 和更早的 `.pt` |
| `tools/build/incoming/` | 人工 / 外部 | `convert_model.py` | `.pt` 训练权重暂存区，绝不直接进 `vision/models/` |
| `tools/calib_board_A4.pdf` | 仓库自带 / `--make-board` | 打印 | 12×8 内角点 A4 棋盘格 |

## 5. 命令行

### 5.1 `convert.sh`

```bash
./convert.sh [convert_model.py 的全部参数]
```

行为：`cd` 到脚本所在目录；`CONTAINER` 默认 `intelligentstoring`。若当前不在容器内（`/.dockerenv` 不存在）、有 `docker` 且容器正在运行，则 `docker exec ... bash -lc "cd /app && python3 tools/convert_model.py <args>"`；否则直接 `exec python3 tools/convert_model.py "$@"`。参数原样透传。`./is.sh convert ...` 等价于 `./convert.sh ...`。

### 5.2 `convert_model.py`

```bash
python3 tools/convert_model.py [pt] [选项]
```

| 参数 | 类型 / 默认 | 说明 |
|---|---|---|
| `pt` | 位置参数，默认 `""` | `.pt` 路径；板上不填 = `vision/models/` 中 mtime 最新的 `.pt` |
| `--imgsz H W` | 两个 int，默认 `None` | 模型输入高宽；默认按相机比例、长边 640、32 的倍数（640×480 → `480 640`）；必须都是 32 的倍数 |
| `--calib` | string，默认 `""` | 量化校准图目录；不填依次尝试 `tools/calib_images`、视觉配置 `record.dir/raw`、`records/scans/raw` |
| `--calib-max` | int，默认 `None` | 覆盖 `calib_max_images` |
| `--cal-float32` | flag | 校准数据用 float32；默认 uint8 |
| `--name` | string，默认 `""` | 输出模型名前缀；默认取 `.pt` 文件名 |
| `--onnx-only` | flag | 只导出并验证 ONNX，强制 `mode=none` |
| `--force` | flag | 同一 `.pt` 也重新转换；绕过 `cosine_min` / `consistency_min` 门禁 |
| `--compiler` | `auto\|local\|docker\|remote\|none`，默认 `auto` | 编译方式 |
| `--docker-image` | string，默认 `$OE_DOCKER_IMAGE` 或 `openexplorer/ai_toolchain_ubuntu_20_x5_cpu:v1.2.8` | OE Docker 镜像 |
| `--remote` | string，默认 `""` | 覆盖远程编译机 `用户名@IP` |
| `--remote-type` | `""\|windows\|linux`，默认 `""` | 覆盖 `remote_type` |
| `--wsl-distro` | string，默认 `""` | 覆盖 `wsl_distro` |
| `--remote-init` | string，默认 `""` | 远程编译前命令 |
| `--setup-remote [用户名@IP]` | 可选值，默认 `None` | 保存远程编译机配置、生成/复用 SSH 密钥、探测 `hb_mapper` 后退出；不带值用已有配置 |
| `--install-remote` | flag | `--setup-remote` 时自动在笔记本装 `rdkx5-yolo-mapper` |
| `--int16` | flag | YAML 追加 `set_all_nodes_int16`；pip 版工具链会静默忽略 |
| `--per-channel` | flag | YAML 写 `per_channel: True`；当前工具链指标不变 |
| `--cal-type` | `default\|max\|kl\|mix`，默认 `default` | 量化校准算法 |
| `--opt` | string，默认 `O3` | 编译优化等级 |
| `--deploy` | string，默认 `$BOARD` 或 `""` | 电脑上用：`用户@IP:板上工程根目录`，成功后 `scp` 到板子 |
| `--no-sync-classes` | flag | 不同步 `classes.json` / `data.yaml` |
| `--dry-run` | flag | 只读打印门禁判定，不导出、不编译、不动 `vision/models` |
| `--hard-cases` | string，默认 `""` | 覆盖 `hard_cases_dir` |
| `--regression` | string，默认 `""` | 覆盖 `regression_dir` |
| `--no-regression` | flag | 跳过回归正确率 |
| `--assume-cosine V` | float，默认 `None` | 仅 `--dry-run`，用模拟余弦值代替实测 |
| `--assume-consistency V` | float，默认 `None` | 仅 `--dry-run`，用模拟一致率代替实测 |

退出码：

| 码 | 含义 |
|---|---|
| `0` | 成功；含 `--dry-run`、`--setup-remote`、同一 `.pt` 已有最新 `.bin` 直接返回 |
| `1` | 通用失败（`die()`）：找不到 `.pt`、`imgsz` 非 32 倍数、`task != detect`、类别数恰好 64、ONNX 对拍一致率 < 95%、编译失败、无 `.bin`、`scp` 失败等 |
| `2` | argparse 参数错误 |
| `3` | 门禁不通过（`decide()` 返回不部署）或校准图少于 `calib_min_images`；`vision/models` 未改动，打印 `仍在使用上一版模型: <path>` |
| `4` | 远程编译机连不上；ONNX 已落盘，停在 CPU 推理 |

### 5.3 `vision_tool.py`

```bash
python3 tools/vision_tool.py {web|check|capture|bench|regress} [选项]
```

无子命令时打印帮助并返回 0。

通用参数（五个子命令都有）：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--camera` | `""` | `uvc\|hikrobot\|replay\|synthetic`，写 `IS_CAM_TYPE` 覆盖配置 |
| `--replay` | `""` | 回放目录/视频，写 `IS_CAM_REPLAY` |
| `--model` | `""` | 指定模型文件，写 `IS_YOLO_MODEL`（转绝对路径） |
| `--backend` | `""` | `yolo\|hsv_color` |

| 子命令 | 专属参数 | 行为 |
|---|---|---|
| `web` | `--port 8090`、`--host $IS_WEB_HOST`（默认 `0.0.0.0`）、`--no-auth`（已废弃，无作用）、`--arm`、`--snap-dir tools/calib_images`、`--cam-height 0`、`--force`、`--regress-dir dataset/regression` | 启动 :8090 无口令调试台（POST 强制同源校验，仅限可信调试网络）。比赛锁 `/tmp/is_competition.lock` 对应进程存活且无 `--force` 时拒绝启动，退出码 2。HTTP 路由见 `../webui/INTERFACE.md` |
| `check` | `--images ""`、`-n 3` | 无 `--images`：自检 + 连续 `n` 次 `scan()`；有 `--images`：逐张识别，标注图写 `/tmp/vision_check` |
| `capture` | `--out tools/calib_images`、`--interval 1.0`、`--count 100` | 每 `interval` 秒取一张新帧存 JPEG（质量 95），文件名 `YYYYmmdd_HHMMSS_%04d.jpg` |
| `bench` | `-n 50` | 预热 3 次后测纯推理均值/P95，再测 3 次 `scan()` 平均耗时 |
| `regress` | `--dir <ROOT>/dataset/regression` | 对目录内 `.jpg` 重新识别，与同名 `.json` 归档结果并排打印，标注图写 `<dir>/_latest` |

退出码：`0` 正常；`2` 比赛程序运行中启动 `web` 且未加 `--force`，或 argparse 参数错误。

### 5.4 `calib_intrinsics.py`

| 参数 | 默认 | 说明 |
|---|---|---|
| `--one IMG [IMG ...]` | 无 | 一键单张/多张畸变校正（k1/k2），结果写 `vision/calib_config.json` |
| `--make-board PDF` | 无 | 生成 A4 棋盘格 PDF（12×8 内角点，方格 20mm） |
| `--images` | `tools/chess_images` | 完整内参标定的图片目录 |
| `--cols` | `9` | 内角点列数 |
| `--rows` | `6` | 内角点行数 |
| `--square` | `20.0` | 方格边长 mm |

无参数时走完整内参标定。失败时 `raise SystemExit(<错误字符串>)`，进程退出码 1。写入 `camera_matrix`、`dist_coeffs`、`intrinsics_source`，旧内参备份在 `prev_intrinsics`。

### 5.5 `set_tray_fixed.py`

| 参数 | 默认 | 说明 |
|---|---|---|
| `--x` / `--y` | 无 | 内框左上角像素 |
| `--w` / `--h` | 无 | 内框宽高像素 |
| `--x2` / `--y2` | 无 | 内框右下角像素，代替 `--w`/`--h` |
| `--corners u,v u,v u,v u,v` | 无 | 四角像素：左上、右上、右下、左下；斜视必须用四角 |
| `--mm W H` | 无 | 托盘内框实际尺寸 mm（左右、上下） |
| `--image-size W H` | 配置 `image_size` 或 `640 480` | 量取像素时的画面分辨率 |
| `--origin-mm X0 Y0` | 无 | 托盘原点在内框左上角的位置 mm；有 `ref_points` 时不生效 |
| `--axes +X +Y` | `tray_x tray_y` | 输出轴对应托盘方向：`tray_x -tray_x tray_y -tray_y` |
| `--z-mm` | 无 | 四角离托盘底面高度 mm（点壁顶内沿时 = 壁高） |
| `--cam-height` | 无 | 镜头到托盘底面高度 mm，写 `cam_height_mm` |
| `--clear-refs` | flag | 清空旧参考点 |
| `--off` | flag | 删除 `tray.fixed_px`，恢复自动检测 |
| `--show` | flag | 打印当前托盘固定配置并返回 0 |

写入 `vision/calib_config.json`，旧文件备份为 `.bak`。矩形只适合相机正对；梯形画面用 `--corners`。改完需重启视觉程序。

### 5.6 `train.py`

无命令行参数。固定超参：`yolov8s.pt`、`imgsz=640`、`epochs=200`、`batch=16`、`patience=50`、`hsv_h=0.0`、`hsv_s=0.35`、`hsv_v=0.35`、`degrees=180`、`translate=0.1`、`scale=0.3`、`shear=0.0`、`perspective=0.0005`、`flipud=0.5`、`fliplr=0.5`、`mosaic=1.0`、`close_mosaic=20`、`mixup=0.0`、`cos_lr=True`、`seed=0`。数据配置 `tools/data.yaml`。结束打印 `model.val()` 和下一步转换命令。

### 5.7 `model_cli.py`

AI 与命令行专用模型管理薄 CLI。除 `convert` 子命令外，所有子命令仅向 stdout 输出单个 JSON 对象（底层输出重定向至 stderr）。完整工作流与退出码见 [`AI_MODEL_WORKFLOW.md`](AI_MODEL_WORKFLOW.md)。

| 子命令 | 说明 |
|---|---|
| `status` | 只读汇总现役模型、备份、候选、数据集统计、编译配置、比赛锁与板端环境 |
| `import <zip>` | 校验并导入候选 ZIP 包 |
| `inspect <cid>` | 查看类别、差异 `diff`、`revision` 与状态 |
| `approve <cid> --confirm-diff [--classes-json P] [--reviewer N]` | 保存类别（可选）并带 `revision` 批准 |
| `validate <cid> [--force]` | 子进程调用 `convert_model.py --validate`（门禁失败退出码 `3`） |
| `promote <cid>` | 原子上线已验证候选并备份现役模型（无 `--force`） |
| `rollback <backup_id>` | 回滚到指定备份 |
| `delete <cid>` | 删除未上线候选 |
| `dataset stats` | 查看回归/难例集统计与扫描记录文件名 |
| `dataset capture --kind regression\|hard_cases (--recording NAME \| --image PATH) [--labels JSON] [--candidate CID]` | 无相机推理预览与可选 YOLO 标注保存 |
| `convert -- <args...>` | 透传调用 `convert_model.py`（唯一非 JSON 子命令，自动设 `IS_SSH_BATCH=1`） |

## 6. 契约外但上层在用的属性

| 路径 | 使用方 | 说明 |
|---|---|---|
| `tools/build/incoming/` | `convert_model.py` / 人工 | `.pt` 训练权重暂存区；不直接写 `vision/models/` |
| `tools/.convert_ssh/id_ed25519` | `convert_model.py` | 远程编译机密钥目录 `SSH_DIR` |
| `tools/calib_board_A4.pdf` | 打印 | 一键校正用棋盘格 |

## 7. 不一致

无（tools 没有 `interfaces.py`）。实现现状：`default_image_dirs()` 依次尝试 `tools/calib_images`、视觉配置 `record.dir/raw`、`records/scans/raw`；命令行只有 `--calib-max`、`--hard-cases`、`--regression` 覆盖对应阈值；`verify_bin()` 取 `--calib` 图前 10 张、`verify_onnx()` 取前 8 张；单测共 40 个。
