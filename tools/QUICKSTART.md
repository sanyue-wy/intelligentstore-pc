# tools/ 快速操作

工程根目录统一用：

```bash
cd "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
```

## 常用操作

### 白基准空间地图（颜色调试）

默认 `./is.sh web` 即可使用，不需要连接机械臂。先锁定曝光/增益/白平衡并清空托盘，在视觉页“相机”内设置空间地图，确认空盘后建立并保存；启用后重新采颜色、生成分类阈值，再比较各位置识别结果。保存参数不等于建图；光源或成像/几何变化后重新核对并重建。地图仅用于 YOLO 后的颜色投票，默认关闭。详细参数、失效原因和回退流程见根目录 [调参文档.md](../调参文档.md) 第6.2节。

### 1. 更换模型的六步流程

网页设置页已移除，请使用 `tools/model_cli.py`，完整步骤与退出码见 [`AI_MODEL_WORKFLOW.md`](AI_MODEL_WORKFLOW.md)。常用命令（`ID` 和 `BACKUP_ID` 替换为实际值）：

```bash
python3 tools/model_cli.py status
python3 tools/model_cli.py convert -- tools/build/incoming/best.pt --candidate-only --calib tools/calib_images
python3 tools/model_cli.py import /path/to/candidate.zip
python3 tools/model_cli.py inspect ID
python3 tools/model_cli.py dataset capture --kind regression --recording <文件名> --labels '["类别A"]'
python3 tools/model_cli.py approve ID --confirm-diff
python3 tools/model_cli.py validate ID
python3 tools/model_cli.py promote ID
./is.sh restart
python3 tools/model_cli.py rollback BACKUP_ID
./is.sh restart
```

如果上线或回滚中断，按 `vision/models/.staging/transaction.json` 中的 `backup_id` 执行 `python3 tools/model_cli.py rollback BACKUP_ID`，恢复后再重启。比赛锁文件存在时，写操作会被底层拒绝。旧 `--deploy` 已停用。

### 2. 先看门禁，不编译不动文件

```bash
./convert.sh --dry-run
./convert.sh --dry-run --assume-cosine 0.98 --assume-consistency 0.8
./convert.sh --onnx-only
```

`--dry-run` 只读打印选图、覆盖和阈值。`--onnx-only` 输出只含 ONNX 的候选。

### 3. 配置笔记本编译机（一次性）

笔记本 Windows 管理员 PowerShell 开 OpenSSH Server；WSL 里装工具链：

```bash
sudo apt update && sudo apt install -y python3-pip
python3 -m pip install --user rdkx5-yolo-mapper
```

板上执行：

```bash
./convert.sh --setup-remote 用户名@笔记本IP
./convert.sh --setup-remote 用户名@笔记本IP --wsl-distro Ubuntu-24.04
./convert.sh --setup-remote 用户名@笔记本IP --install-remote
./convert.sh --setup-remote 用户名@笔记本IP --remote-type linux
./convert.sh --setup-remote 用户名@笔记本IP --remote-init "source ~/miniconda3/bin/activate rdk"
```

`wsl_distro` 必须与笔记本 `wsl -l -v` 的发行版名完全一致。Ubuntu 22.04 / Python 3.10 是历史示例，不是唯一支持要求；当前编译机配置为 Ubuntu-24.04，且已用于本项目编译。关键是该发行版中的 Python 环境能找到 `hb_mapper`。如果更换发行版，请在设置页重新选择实际名称并测试连接。

### 4. 校准图不足（退出码 3）

```bash
python3 tools/vision_tool.py capture --count 60 --out tools/calib_images
./convert.sh
```

每换一轮货物摆放/数量/角度再采一次，覆盖托盘各区域和现场灯光。最多取 200 张，下限 20 张。

### 5. 门禁未通过时

先结合候选报告检查验证图、编译日志和校准集。需要复测时可删除未上线的旧候选，再用同一 `.pt` 重新转换。`--force` 可跳过转换余弦阈值，或用于 `--validate ID --force` 跳过一致率阈值。类别审批、BPU 加载和有效实测始终是上线前提。

### 6. 视觉自检 / 采集 / 测速 / 回归

```bash
python3 tools/vision_tool.py check
python3 tools/vision_tool.py check --images dataset/regression -n 3
python3 tools/vision_tool.py capture --count 60
python3 tools/vision_tool.py bench -n 50
python3 tools/vision_tool.py regress --dir dataset/regression
```

`check --images` 的标注图在 `/tmp/vision_check`；`regress` 的标注图在 `<dir>/_latest`。

### 7. 打开网页调试台

```bash
./is.sh web
```

浏览器直接打开 `http://<X5_IP>:8090`（无需口令，仅限可信调试网络）。比赛程序运行时会拒绝启动；先 `./is.sh race off` 或执行页停止，确需调试加 `--force`。HTTP 接口见 `webui/INTERFACE.md`。

### 8. 镜头畸变 / 内参

```bash
python3 tools/calib_intrinsics.py --make-board tools/calib_board_A4.pdf
python3 tools/calib_intrinsics.py --one 照片.png
python3 tools/calib_intrinsics.py --images tools/chess_images --cols 9 --rows 6 --square 20
```

一键单张校正只需一张平铺棋盘格照片；完整内参需要多角度 15~25 张。结果写 `vision/calib_config.json`，重启视觉程序生效。

### 9. 固定托盘位置

```bash
python3 tools/set_tray_fixed.py --corners 102,64 538,66 537,392 101,390 --mm 240 180 --cam-height 380
python3 tools/set_tray_fixed.py --show
python3 tools/set_tray_fixed.py --off
```

相机斜看必须用 `--corners` 四角（左上、右上、右下、左下）。改完重启视觉程序，调试台绿框应压在托盘内框上。

### 10. 训练

```bash
python3 tools/train.py
python3 tools/convert_model.py runs/detect/train/weights/best.pt
```

`tools/data.yaml` 的 `names` 由转换脚本自动同步，不要手改顺序。

## 验收方法

```bash
cd "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
python3 -m unittest tools.test_convert_model
```

- 期望 `Ran 40 tests ... OK`。
- `./convert.sh --dry-run` 能打印校准图来源、选中张数、每类覆盖、余弦/一致率阈值和判定；退出后 `vision/models/` 文件哈希不变。
- 转换成功：`vision/models/` 出现同前缀的 `.onnx`、`.bin`、`.json`；`vision/classes.json` 类别顺序与新模型一致；旧模型在 `models/old/`。
- `python3 tools/vision_tool.py check` 能打印引擎类型（BPU/ONNX/PT）和每件结果；BPU 正常时推理为十几毫秒。
- `http://<X5_IP>:8090` 能打开，输入口令后能看到实时画面。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 退出码 3，`仍在使用上一版模型` | 余弦/一致率不达标，或校准图不足 | 补现场图重跑；`--cal-type mix`；确认后 `--force` |
| 校准图不足下限 | 默认目录里没有新图 | `vision_tool.py capture --count 60`，或 `--calib` 指定目录 |
| 退出码 4 | 笔记本编译机连不上 | 等笔记本上线再 `./convert.sh`；ONNX 已可用 |
| `WSL_E_DISTRO_NOT_FOUND` | WSL 发行版名写错 | `wsl -l -v` 查名，`--wsl-distro` 重配 |
| 取回 `.bin` 报 `not a gzip file` | 远程 stderr 混入 tar 流 | 代码已分离 stderr；手工 ssh 不要 `2>&1` |
| `--int16` 没效果 | pip 版工具链忽略 `set_all_nodes_int16` | 不要继续试 int16/per-channel |
| bbox 余弦 0.96~0.98 | 阈值 0.99 对 bbox/DFL 偏严，或校准图太旧 | 采新图；`--cal-type mix`；有证据再 `--force` |
| ONNX 对拍一致率 < 95% | 导出补丁/输入尺寸不对 | 停止，把 `.pt` 和输出交维护者 |
| 网页退出码 2 | 比赛程序正在运行 | `./is.sh race off` 或执行页停止；确需调试加 `--force` |
| 网页打不开 | 监听了 `127.0.0.1` 或端口被占 | 用默认 `0.0.0.0`；换 `--port` |
| 采不到图 / 标定失败 | 相机离线、曝光/白平衡未锁 | 检查 `/dev/video0`；相机页锁定后重试 |
| 转换很慢或重复全量转 | `--force` 会全量重转 | 去掉 `--force`；同一 `.pt` 会提示「已是最新」 |

原理与约束见 `tools/ARCHITECTURE.md`；命令行全量参数见 `tools/INTERFACE.md`。
