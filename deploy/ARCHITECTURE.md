# deploy/ 架构

## 1. 职责

在 RDK X5 宿主上保证「容器活着、依赖齐备、BPU 可用、开机就绪、日志可轮转」。不启动业务程序（调试台/比赛程序由 `is.sh` 或比赛服务启动）。

## 2. 在系统中的位置

```
systemd
 ├─ intelligentstoring.service
 │    ├─ ExecStartPre: is_boot_guard.sh   (等 docker / :0，锁屏)
 │    └─ ExecStart: provision_intelligentstoring.sh
 │         ├─ bpu_bridge.sh → deploy/.bpu_bridge.args
 │         └─ docker run/start intelligentstoring (ubuntu:22.04 + 宿主 BPU 库)
 │              └─ /app = 宿主工程目录
 ├─ intelligentstoring-competition.service → start_competition.sh → UI/run_competition.py
 ├─ x5_bigscreen.service (系统既有) → 物理屏大屏
 └─ x5_remote.service (系统既有) → :8756
```

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `provision_intelligentstoring.sh` | 幂等恢复容器与依赖；`--recreate/--check-only/--force-apt/--no-export/--quiet` |
| `bpu_bridge.sh` | 宿主探测 `hobot_dnn` / `hbm_runtime` / `Hobot.GPIO` 及依赖库，生成挂载参数 |
| `bpu_doctor.sh` | 只读诊断 BPU、容器、挂载、导入 |
| `is_boot_guard.sh` | 等 docker（≤120s）与物理屏 `:0`（≤180s）；锁 framebuffer、关 DPMS |
| `is_health.sh` | 运行时健康检查（10 项），`--json` / `--quiet` |
| `intelligentstoring.service` | 容器保活 + 依赖自愈（oneshot + RemainAfterExit） |
| `intelligentstoring-competition.service` | 比赛模式开机自启 |
| `logrotate-intelligentstoring` | 日志轮转规则 |

## 4. 主要流程

### 4.1 开机

```
is_boot_guard.sh
  ├─ 等 docker.socket（最多 120s）
  ├─ 等物理屏 :0（最多 180s）
  ├─ 锁 framebuffer、关闭 DPMS/自动黑屏
  └─ 退出 0
provision_intelligentstoring.sh
  ├─ 容器 Running → 只检查依赖
  ├─ 容器 Exited  → docker start
  └─ 容器不存在  → bpu_bridge 参数 + docker run（--privileged --network host + 挂载）
       └─ 容器内 apt/pip 补齐依赖（幂等）
```

`Type=oneshot` + `RemainAfterExit=yes` 让 systemd 真实捕获准备脚本退出码；失败每 60s 重试。

### 4.2 调试 / 比赛

- 调试：`./is.sh web --arm` 在容器内前台跑 `tools/vision_tool.py web`，宿主浏览器访问 `:8090`。
- 比赛：`./start_competition.sh` 先停调试台 → 跑视觉门禁（比赛锁存在时不过即退出）→ 守护 `UI/run_competition.py`；执行页 `:8088`；退出码 75 表示「一键重启」。

### 4.3 日志

程序日志写 `/var/log/intelligentstoring/`；宿主 `logrotate.timer` 每天轮转，单文件超 5 MB 也轮转。`journalctl -u intelligentstoring` 看服务日志。

## 5. 关键设计决策

- **不 `docker build`**：板上 BuildKit 已损坏、legacy builder 会 OOM；改为 `docker pull ubuntu:22.04` + 容器内装依赖。
- **BPU 库只读挂载**：宿主库为 Python 3.10 编译，容器也用 3.10；避免 CPU 推理。
- **oneshot 服务**：准备脚本退出码可被 systemd 真实捕获，不像 forking 被 `exit 0` 掩盖。
- **物理屏只显示比赛大屏**：调试走网页，二者可同时存在。
- **幂等**：provision 跑多少遍结果一致，适合开机自愈。

## 6. 不变量与禁区

- 不要 `docker build`；不要 `docker commit`。
- 不要删除容器挂载：`/app`、`/dev`、`/tmp/.X11-unix`、`/root/.Xauthority`、日志目录、`/opt/hostbpu`。
- 不要 `git clean -fdx`：会删除 `vision/calib_config.json`、`vision/models/`、`tools/.web_token`、`records/`、`deploy/.bpu_bridge.args`。
- 比赛期间不要开调试台（占 CPU、相机、串口，且赛规禁止遥控入口）。
- `intelligentstoring.service` 的 `KillMode=process` 不要改成默认，避免停止服务时连带杀容器。

## 7. 失败模式与处理

| 现象 | 处理 |
|---|---|
| 容器不存在 / `import cv2` 失败 | `sudo deploy/provision_intelligentstoring.sh`（幂等） |
| BPU 不可用 | `sudo deploy/bpu_doctor.sh`；`sudo ./is.sh migrate` 重新生成挂载 |
| 物理屏黑屏 / 自动黑屏 | `sudo deploy/is_boot_guard.sh` |
| 调试台打不开 | `./is.sh status`；`./is.sh stop` 后重开；查端口占用 |
| 日志写满磁盘 | `is_health.sh`；`logrotate -vf /etc/logrotate.d/intelligentstoring`；`journalctl --vacuum-size=200M` |
| 依赖安装失败（断网开机） | 服务 60s 重试；联网后自动补齐 |
| 比赛程序崩溃 | `start_competition.sh` 守护自动拉起；正常退出不拉起 |

## 8. 已知限制与遗留

- `x5_remote.service` 空载时持续占用约 6.5% 单核（`x5_remote_server.py` 每秒重绘大屏），属另一套交付物，未修。
- 仓库不包含 `x5_bigscreen.service`、`x5_remote.service`、`logrotate.timer` 的安装脚本。
- 旧容器回退需手动 `docker rename`；`--recreate` 只保留旧容器，不自动删除。
- `Documentation=` 指向的宿主文档路径需人工放置。
