# deploy/ 接口契约

RDK X5 宿主上的容器、BPU 挂载、systemd、日志与运维脚本。对外接口是 shell 命令、systemd 单元、端口和环境变量；没有 Python 类。

## 1. 对外类 / 函数

无。

## 2. HTTP 接口

本目录不实现 HTTP。对外端口：

| 端口 | 服务 | 启动方 |
|---|---|---|
| 8090 | 统一网页调试台（视觉/流程/通讯/完整/设置） | `./is.sh web` |
| 8088 | 比赛执行页 + `/screen` 全屏大屏 | `./start_competition.sh` |
| 8756 | 大屏 HTTP 推送（`x5_remote_server.py`，不在本仓库） | 系统既有 `x5_remote.service` |

## 3. 消息 topic

无。

## 4. 配置文件 / 单元

### 4.1 systemd 单元

| 单元 | 安装位置 | 作用 |
|---|---|---|
| `intelligentstoring.service` | 系统 systemd | `Type=oneshot` + `RemainAfterExit=yes`；`ExecStartPre=is_boot_guard.sh`，`ExecStart=provision_intelligentstoring.sh`；失败 `Restart=on-failure`、`RestartSec=60`、`TimeoutStartSec=900` |
| `intelligentstoring-competition.service` | 系统 systemd | 比赛模式开机自启（待机等启动键）；`./is.sh race on/off` 启停 |
| `x5_bigscreen.service` | 系统既有 | 物理屏 `:0` 显示比赛大屏 |
| `x5_remote.service` | 系统既有 | `:8756` 大屏推送 + `Xvfb :99` |
| `logrotate.timer` | 系统既有 | 每天轮转 `/var/log/intelligentstoring/*.log`；单文件超 5 MB 也轮转 |

`intelligentstoring.service` 的 `Documentation=file:/usr/local/share/doc/intelligentstoring/QUICKSTART.md`（宿主安装路径；仓库内对应 `deploy/QUICKSTART.md`）。

### 4.2 容器

- 名称：`intelligentstoring`（`CONTAINER` 可覆盖）。
- 镜像：`ubuntu:22.04`，Python 3.10，与宿主一致。
- 启动参数：`--privileged --network host`。
- 挂载：`$HOST_DIR:/app`、`/dev:/dev`、`/tmp/.X11-unix`、`/root/.Xauthority`（只读）、`$LOG_DIR:$LOG_DIR`、BPU 库 `/opt/hostbpu/{py,lib}`（只读，由 `bpu_bridge.sh` 生成）。
- 日志目录：`/var/log/intelligentstoring/`。

### 4.3 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `CONTAINER` | `intelligentstoring` | 容器名 |
| `HOST_DIR` | 工程目录 | 挂载到 `/app` 的宿主路径 |
| `EXPECTED_TOTAL` | 空 | 已知货物数，达到即结束 |
| `START_GPIO_PIN` | `37` | GPIO 启动键引脚 |
| `STM_PORT` | 空 | 指定下位机串口 |
| `ALLOW_MOCK` | 空 | `1` 允许仿真 |
| `USE_SYNTHETIC_CAM` | 空 | `1` 用合成相机 |
| `LOG_DIR` | `/var/log/intelligentstoring` | 宿主日志目录 |

### 4.4 生成文件

| 文件 | 生成方 | 说明 |
|---|---|---|
| `deploy/.bpu_bridge.args` | `bpu_bridge.sh` | `docker run` 的 BPU 挂载参数；不存在时 provision 不含 BPU 挂载 |

## 5. 命令行

### 5.1 `./is.sh`（宿主，工程目录）

| 子命令 | 作用 |
|---|---|
| `run` | 前台运行比赛程序（待机 → 启动键），执行页 `:8088` |
| `race on\|off` | 比赛模式开机自启开/关 |
| `precheck` | 赛前自检（`UI/precheck.py`） |
| `gates [--seal]` | 视觉门禁 11 项；`--seal` 给当前参考点盖章 |
| `convert [参数]` | 转 `convert.sh` |
| `web` / `start [--arm]` | 统一调试台 `:8090`；`--arm` 连下位机 |
| `shell` / `log` / `stop` / `status` / `restart` | 容器与进程操作 |
| `doctor` | BPU/容器诊断（`deploy/bpu_doctor.sh`） |
| `migrate` | `bpu_bridge.sh` + `provision --recreate` |

### 5.2 `deploy/provision_intelligentstoring.sh`

| 选项 | 作用 |
|---|---|
| `--recreate` | 旧容器改名为 `<名字>_old_<时间>` 保留，按新镜像 + BPU 挂载重建 |
| `--check-only` | 只检查不修改 |
| `--force-apt` | 检测通过也重跑 apt |
| `--no-export` | 不安装 torch/ultralytics（板上一键转换需要） |
| `--quiet` | 少输出（systemd 用） |
| `-h` / `--help` | 打印用法 |

退出码：`0` 依赖齐备或已补齐；`1` 失败。

### 5.3 `deploy/is_health.sh`

`is_health.sh [--json|--quiet]`：只读健康检查。人类可读 / 机器可读 / 只列失败项。

### 5.4 其他脚本

| 脚本 | 用法 |
|---|---|
| `deploy/bpu_doctor.sh` | `sudo deploy/bpu_doctor.sh`，输出 BPU/容器诊断 |
| `deploy/bpu_bridge.sh` | 宿主探测 BPU 库，生成 `deploy/.bpu_bridge.args`；失败 `1` |
| `deploy/is_boot_guard.sh` | 开机等待 docker / `:0`，锁 framebuffer、关 DPMS；可单独运行诊断；失败 `1` |
| `start_competition.sh` | 关闭调试台 → 视觉门禁 → 守护运行 `UI/run_competition.py`；退出码 75 触发自动重启 |
| `convert.sh` | 转模型，参数见 `tools/INTERFACE.md` |

## 6. 契约外但上层在用的属性

- `deploy/.bpu_bridge.args` 被 provision 读取；删除后容器无 BPU 挂载。
- `/usr/local/sbin/{is_boot_guard.sh,provision_intelligentstoring.sh}` 是 systemd 的固定安装路径。
- `/var/log/intelligentstoring/competition.log` 是现场排障的主要日志。

## 7. 不一致

- 仓库内已收录并最小修补 `deploy/x5_remote/x5_remote_server.py`（支持 `cmd="frame"` 整帧 PNG 写入 `/tmp/x5_screen_frame.png`，`/api/state` 增加 `frame`、`frame_ts` 字段，收到 `cmd="show"` 时 `frame` 置 `false` 保持兼容），但没有自动覆盖宿主 `/root/rkx5_remote/x5_remote_server.py` 或安装 `x5_bigscreen.service` / `x5_remote.service` / `logrotate.timer` 的脚本；需按 `deploy/QUICKSTART.md` 第 7 节人工备份覆盖与重启服务。
- `provision_intelligentstoring.sh` 没有把 `deploy/QUICKSTART.md` 复制到 `/usr/local/share/doc/intelligentstoring/`；`Documentation=` 指向的宿主路径需人工放置。
- 文档旧称「统一调试台四节」；设置页合入后为五节（视觉/流程/通讯/完整/设置）。
