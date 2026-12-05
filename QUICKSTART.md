# 快速使用

## 1. 三分钟上手

```bash
# 板子上（宿主，工程目录内）
sudo deploy/bpu_doctor.sh                 # 1. 诊断 BPU / 容器（第一次或系统升级后）
sudo ./is.sh migrate                      # 2. 建 ubuntu:22.04 容器并挂载宿主 BPU 库（一次性）
./is.sh web --arm                         # 3. 浏览器 http://<板子IP>:8090 统一调试台
./convert.sh --setup-remote 用户@笔记本IP  # 4. 一次性：笔记本 WSL 作为 BPU 编译机
cp best.pt vision/models/ && ./convert.sh # 5. 换模型：.pt -> ONNX -> BPU .bin
./is.sh precheck                          # 6. 赛前自检
./start_competition.sh                    # 7. 比赛：待机 -> 按启动键；执行页 :8088
```

`./is.sh` 不带参数列出全部命令。调试台口令是启动日志里的 6 位数字，或 `tools/.web_token`。

## 2. 调试台 :8090

```bash
./is.sh web          # 不连下位机
./is.sh web --arm    # 连下位机（标定可点哪去哪 / 流程可真实执行）
```

| 页面 | 能做什么 | 典型操作 |
|---|---|---|
| 视觉调试 `/` | 扫描/Snap、状态自检、托盘内外框与参考点、畸变校正、颜色样本、相机曝光/增益/白平衡、像素↔机械臂坐标、标定板 PDF、回放 | 先锁相机参数 → 畸变校正 → 托盘参数与参考点 → 颜色采样 → 状态页 Scan |
| 流程调试 `/flow` | 扫描 → 规划 → 单步执行一件 → 抖料 → 复位 | 无硬件时用模拟通讯 + 合成相机逐件验证分盒/抓放时序 |
| 通讯调试 `/comm` | 串口枚举/连接/模拟；clear/estop/cancel/permit/grip/z/tray/storage/poll/move；收发报文与 `HostStatus` | 先确认 20Hz 状态帧，再手动发指令 |
| 完整调试 `/run` | 一键跑完整流程（与比赛同一状态机/看门狗，mock + 合成相机） | 观察赛规动作、抖料、失败上限、大屏推送 |
| 设置 `/settings` | 远程编译机配置/探测/安装密钥；模型上传/暂存/删除；转换任务启动/取消/状态；当前模型 | 换模型优先走这里，见第 4 节 |

另有 `/screen`（全屏只读大屏）与 `/screen.png`。

- 比赛程序运行时存在 `/tmp/is_competition.lock`，调试台默认**拒绝启动**；确需并存用 `--force`。
- 调试台是前台进程，异常退出不会自动拉起，重新 `./is.sh web` 即可。

## 3. 现场调参顺序

1. **相机页**：锁曝光、增益、白平衡 → 应用并保存。
2. **畸变页**：A4 棋盘格平铺托盘 → 「一键校正」（单张即可，可叠加 2~3 张）。
3. **托盘页**：填内框 W×H、外沿、壁高、镜头高 → 看绿框/青框/坐标轴是否贴合；加参考点（≥2，9 个最好）。
4. **颜色页**：每种颜色点 2~5 个货物 → 生成。
5. **状态页**：点哪去哪验 9 个位置（平均 ≤2mm）；Scan 看识别结果。
6. 关调试台 → `./is.sh precheck` → `./start_competition.sh`。

每一步的测量方法、验收标准和记录表见 [`调参验收手册.pdf`](调参验收手册.pdf)。

## 4. 换模型

### 网页方式（推荐）

1. `./is.sh web` → 「设置」。
2. 远程编译机：填 `用户名@笔记本IP`、类型、WSL 发行版；「探测」；必要时「安装密钥/安装工具链」。
3. 模型导入：上传 `best.pt` 到暂存区；选择文件 → 启动转换。
4. 看转换任务状态；成功后「当前模型」显示新模型，旧模型归档。
5. `vision/classes.json` 给新类别填 `shape_cn`、`height_mm`，薄壁件加 `thin_wall: true`。
6. 执行页「一键重启」生效。

### 命令行方式

```bash
cp best.pt vision/models/
./convert.sh                 # .pt -> ONNX -> 远程 WSL 编译 .bin -> 板上验证 -> 归档
./convert.sh --dry-run       # 只打印选图/覆盖/判定，不动文件
./convert.sh --onnx-only     # 只导出 ONNX
./convert.sh --force         # 绕过 cosine/一致率门禁（.bin 装不上仍会拦）
./convert.sh --cal-type mix  # 实测最优校准法
```

### 门禁不过时三条出路

```bash
./convert.sh --force        # A. 强制部署 BPU（个人推荐；有临界置信度漂移，靠抖料重扫兜底）
./convert.sh --onnx-only    # B. 只部署 ONNX（CPU 0.5~2s/帧，对 15s 赛规有风险）
mkdir -p tools/build/stash && mv vision/models/best_1121.pt tools/build/stash/   # C. 回退旧模型
```

部署后必做：补 `classes.json` 元数据；颜色页重标 HSV；`python3 tools/vision_tool.py check`；`./is.sh precheck`。

## 5. 比赛当天

1. `is_health.sh` 10 项全绿；物理屏显示比赛大屏。
2. `./is.sh stop` 关闭调试台。
3. `./start_competition.sh` → 待机 → 按 USB/GPIO 启动键 → 双手离开。
4. 执行页 `:8088` 只看 开始/停止本轮/急停/一键重启；`/screen` 全屏只读。
5. 第二轮再按一次启动键，盒子和计数清零。

## 6. 快捷命令

| 命令 | 说明 |
|---|---|
| `./is.sh run` | 前台跑比赛程序（待机 → 启动键），执行页 :8088 |
| `./is.sh race on\|off` | 比赛模式开机自启开/关 |
| `./is.sh precheck` | 赛前自检清单 |
| `./is.sh gates [--seal]` | 视觉门禁 11 项；`--seal` 给参考点盖章 |
| `./is.sh convert [参数]` | 转 `convert.sh` |
| `./is.sh web [--arm]` / `start` | 统一调试台 :8090 |
| `./is.sh shell` / `log` / `stop` / `status` / `restart` | 容器与进程操作 |
| `./is.sh doctor` | BPU / 容器诊断 |
| `./is.sh migrate` | 迁移到 ubuntu:22.04 + 宿主 BPU 挂载 |
| `./convert.sh [pt] [--imgsz H W] [--calib 目录] [--name 前缀] [--compiler auto\|local\|docker\|remote\|none] [--remote 用户@IP] [--wsl-distro 名称] [--deploy 目标] [--no-sync-classes]` | 一键转换；完整参数见 `tools/INTERFACE.md` |
| `./start_competition.sh` | 关调试台 → 视觉门禁 → 守护比赛程序；`EXPECTED_TOTAL=12`、`START_GPIO_PIN=37` 可选 |

更多：调试台接口见 `webui/INTERFACE.md`，现场排障见各模块 `QUICKSTART.md`。
