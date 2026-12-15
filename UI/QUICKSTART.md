# UI/ 快速操作

比赛流程的启动、执行页、启动键、自检与复盘。原理见 `ARCHITECTURE.md`，签名见 `INTERFACE.md`。

## 常用操作

### 1. 无硬件联调一轮

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
ALLOW_MOCK=1 USE_SYNTHETIC_CAM=1 START_SOURCES=auto EXPECTED_TOTAL=3 ONESHOT=1 \
  python3 UI/run_competition.py
```

仿真下位机 + 仿真相机，`auto` 源 `START_DELAY_S=1` 秒后自动开始，3 件后退出。

### 2. 比赛启动（真机）

```bash
./start_competition.sh
```

脚本行为：关闭 `:8090` 调试台与调试工作台 → 视觉门禁（有比赛锁时不过就退出非零）→ 守护 `UI/run_competition.py`。启动后进入待机，执行页 `http://<X5_IP>:8088`。

### 3. 开机自启 / 关闭

```bash
./is.sh race on      # systemd 自启，开机进入待机
./is.sh race off     # 关闭，回到调试
./is.sh race         # 看服务状态
```

### 4. 比赛当天流程

1. 调试结束，`./start_competition.sh` 或 `./is.sh race on`，确认执行页状态为「待机」、自检无红项。
2. 裁判下令后，按装置上的启动键（USB 单键 / GPIO），或点执行页「开始」。
3. 双手离开设备。运行中只有「急停」「停止本轮」可用。
4. 完成后大屏停在最终结果；再按一次启动键开始下一轮（盒映射与计数自动清零）。
5. 结束用 `./is.sh stop`。

### 5. 启动键配置

| 来源 | 配置 |
|---|---|
| 执行页「开始」 | 默认开启（`START_SOURCES` 含 `web`） |
| USB 单键 / 小键盘 | 插上即可；`START_KEY_CODES=28,57,96` 只认回车/空格/小键盘回车 |
| X5 40pin GPIO | `START_GPIO_PIN=37`，按下接地，内部上拉，`50ms` 消抖 |
| 终端回车 | 有 TTY 时（调试） |
| 自动开始 | `START_SOURCES=auto`，等 `START_DELAY_S`（默认 1s） |

只认待机后的第一次触发；`arm()` 后 `0.3s` 内不响应。

### 6. 赛前自检

```bash
./is.sh precheck          # 容器内跑 python3 UI/precheck.py
```

执行页待机时自动刷新，也可点「刷新自检」。检查相机、BPU、模型、标定、下位机、大屏、启动键、磁盘。

### 7. 看执行页

`http://<X5_IP>:8088`

- 状态、计时、件数、自检清单、最近识别画面、大屏预览、每件结果、各盒内容与告警、流程/错误日志。
- 按钮：开始（仅待机/已完成）、停止本轮、急停、一键重启、刷新自检。
- `/screen` 是投到装置屏的全屏只读页，只显示序号/名称/图片/总数。

### 8. 复盘

每轮目录 `records/runs/<YYYYmmdd_HHMMSS>/`，含 `report.json`、每件截图、每次识别的原图/标注图。保留最近 `IS_RUNS_KEEP=30` 轮。

```bash
ls records/runs
python3 -c "import json;d=json.load(open('records/runs/<时间>/report.json'));print(d['result'],d['total_done'],d['elapsed_s'])"
```

### 9. 大屏手动测试

```bash
python3 -m UI.display_ui      # 推送 1~5 号示例到 :8756，每 1.2s 一条
```

## 验收方法

```bash
python3 -m unittest UI.test_ui
```

预期全部 `OK`。覆盖：盒容量与命名、重叠/低置信度评估、`blocked` 永久跳过、同位置失败计数、`GOTO_SLOT` 无 ACK 放弃、启动键只触发一次。

现场验收：

- 执行页 `/api/state` 返回 `state=standby`，`precheck_ok=true`。
- 按启动键后 `state=running`，`total_done` 递增。
- 大屏逐件显示序号/名称/图片/总数，显示完才抓下一件。
- 「急停」立即下发并结束本轮；「一键重启」约 10 秒回到待机。
- `/screen` 无任何按钮或调试控件。
- 复盘 `report.json` 的 `result`、`total_done`、`slots` 与实际一致。
- `MessegeCenter` 账本：无动作/显示 `12s` 记 `idle_warn`，`15s` 记 `idle_15s`。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 执行页打不开 | 端口被占 / `IS_RUN_PAGE_PORT=0` | 换端口 `IS_RUN_PAGE_PORT=8089`，或确认未关闭 |
| 「开始」无反应 | 未待机 / `START_SOURCES` 不含 `web` / `arm` 后不足 0.3s | 看 `state` 与 `start_sources`；稍等再按 |
| USB 键无反应 | 设备未透传 / 键码不匹配 | 容器 `--privileged`；检查 `START_KEY_CODES` |
| GPIO 键无反应 | 引脚号错 / 接线 / `Hobot.GPIO` 不可用 | 对 BOARD 编号；确认按下接地；看启动日志 |
| 下位机未连接 | USB/电源/串口名 | 查 `STM_PORT`，脚本每 3s 重试；联调可 `ALLOW_MOCK=1` |
| 大屏不刷新 | `:8756` 服务未起 | 启动 `x5_remote_server.py --bigscreen :0`，或查 `X5_SCREEN_ENDPOINT` |
| 自检「标定」红 | 重投影误差 > 2mm / 未标定 | 回 `vision/` 重新标定 |
| 自检「启动键」黄 | 无物理按键 | 接 USB 键或 GPIO；仍可用执行页开始 |
| 单件超时 | 下位机/夹爪/标定异常 | 看 `SORT_TIMEOUT_S=12` 与执行页错误；急停后排查 |
| 频繁抓空 | 目标坐标偏 / 夹爪 | 看 `grip_fail` 与截图；先停比赛再标定 |
| 储物盘转位无 ACK | 串口/下位机 | 本件自动放弃（`slot_fail`），不抓取；查通讯 |
| 结束「剩余货物无法抓取」 | 剩余件都在反复失败位置 | 人工挪动货物后重开一轮 |
| 结束「失败过多」 | 连续 8 次或累计 20 次失败 | 查下位机、标定、夹爪 |
| 一键重启循环 | 启动即崩溃 / 门禁未过 | 看 `/var/log/intelligentstoring/competition.log` |
| 比赛模式门禁失败 | 残留 `/tmp/is_competition.lock` 且门禁不过 | 确认无比赛进程后删锁，或先过视觉门禁 |
