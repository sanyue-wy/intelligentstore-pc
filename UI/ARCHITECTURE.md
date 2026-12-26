# UI/ 架构

## 1. 职责

比赛流程模块：开机进入待机，等一键启动，然后循环「扫描 → 选件 → 分盒 → 下位机闭环抓放 → 大屏显示」，直到完成、停止、急停或失败上限。同时提供比赛执行页 `:8088`、赛前自检、复盘落盘。

不做：视觉识别与坐标解算（`vision/`）、串口协议（`communication/`）、调试台 `:8090`（`webui/` + `tools/vision_tool.py`）。执行页不含任何手动控制机械臂或改参数的功能。

## 2. 在系统中的位置

```
start_competition.sh / intelligentstoring-competition.service
        │
        ▼
UI/run_competition.py  CompetitionApp
   ├─ vision.create_vision_service()        → vision/
   ├─ communication.create_comm_client()    → communication/
   ├─ UI/planner.py       SorterPlanner     类别→盒映射 + 选件
   ├─ UI/controller.py    CompetitionController → communication/（GOTO_SLOT + 闭环任务）
   ├─ UI/display_ui.py    CompetitionUI
   │     └─ UI/remote_screen_client.py      → :8756 /api/screen
   ├─ UI/start_trigger.py StartTrigger      USB / GPIO / web / enter / auto
   ├─ UI/precheck.py      run_precheck
   ├─ UI/run_report.py    RunReport         → records/runs/
   └─ UI/run_page.py      RunPage           → 浏览器 :8088
```

数据流：

```
相机帧 ──vision.scan()──► List[VisionTarget]
                              │
                     planner.pick_next / assess
                              │ (x_mm, y_mm, slot)
                     controller.sort_one ──► 下位机 ──► SortResult
                              │ success
                display_ui.show_grid (4×7 PNG) ──► :8756 cmd="frame" (物理屏)
                              │               └─► /tmp/is_screen_frame.png + last_frame_png (:8088/:8090 镜像)
                              │ flush(1.0)
                     run_report.item ──► report.json
```

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `run_competition.py` | `CompetitionApp`：生命周期、待机/运行状态机、每件闭环、动作看门狗、失败上限、执行页数据源 |
| `planner.py` | `SorterPlanner`：类别永久映射到盒、容量告警、`assess` 风险评估、`pick_next` 打分、`display_name` |
| `controller.py` | `CompetitionController`：`GOTO_SLOT` + `execute_sorting_task_ex` 闭环、`last_motion`、`shake_tray` |
| `screen_grid.py` | `GridModel` + `render_grid`：纯 Python + PIL 的 4×7 大屏状态模型与渲染器 |
| `display_ui.py` | `CompetitionUI`（`show_grid` / `render` / 兼容旧 `update_status` + `render_screen`）：整帧推送、`flush`、执行页预览 |
| `remote_screen_client.py` | `ScreenClient`：后台队列推送 `:8756`，失败静默 |
| `start_trigger.py` | `StartTrigger`：`arm/fire/wait`，USB evdev、Hobot.GPIO、终端、auto |
| `run_page.py` | `RunPage`：`:8088` HTTP 服务与页面 |
| `run_report.py` | `RunReport`：`records/runs/<时间>/report.json`、截图、`race/*` 发布 |
| `precheck.py` | 赛前自检清单与命令行入口 |
| `interfaces.py` | 契约：`SortResult`、`SortingClientLike`、`PlannerBase/ControllerBase/ScreenBase` |
| `test_ui.py` | 规划、失败上限、启动键、颜色标定单测 |

## 4. 主要流程 / 状态机 / 线程与时序

### 4.1 状态机

```
checking ──boot 成功──► standby ──fire("web"/key/gpio/enter/auto)──► running
   │                      ▲                                           │
   │ boot 失败             │ 一轮结束（非 ONESHOT）                     ├─► finished
   └──► error ◄────────────┴───────────────────────────────────────────┘
                              restart ──exit 75──► start_competition.sh 拉起
```

- `checking`：启动中。
- `standby`：自检完成，等 `trigger.arm()` 后第一次触发。
- `running`：`run_round()` 内循环。
- `finished`：上一轮结果保留在大屏，再按启动键进入下一轮（盒映射与计数清零）。
- `error`：下位机未连接，每 3 秒重试。
- `restarting`：执行页「一键重启」，退出码 75。

### 4.2 每轮循环（`run_round`）

```
while not stop_round:
    EXPECTED_TOTAL 达到 → break
    距 last_motion > IDLE_GUARD_S(9s) → shake_tray（赛规 15s 无动作保护）
    scan(SCAN_FRAMES)（或使用 prefetched）
    无目标 → 抖料，最多 MAX_EMPTY_SHAKES(2) 次
    pick_next(skip=fail_spots, blocked=blocked, blocked_radius_px=25)
        None → 抖料，最多 MAX_BLOCKED_SHAKES(2) 次，仍 None 结束「剩余货物无法抓取」
    assess：
        低置信度/重叠 且 uncertain < MAX_UNCERTAIN_RETRY(2) → 抖料重扫
        仍不建议 → 告警后硬抓
    slot_for(target)（永久映射）
    controller.sort_one(..., on_stage=prefetch 回调)
    success → total_done++、mark_done、update_status、flush(1.0)
    grip_fail → 记 fail_spots，换一件
    fatal(estop) → 结束「急停」
    slot_fail → 不计入该位置失败
    失败上限：MAX_CONSEC_FAILS(8) / MAX_ROUND_FAILS(20) → 结束「失败过多」
```

### 4.3 线程

| 线程 | 来源 | 作用 |
|---|---|---|
| 主线程 | `main()` | `boot` + `run` 状态机 + `run_round` |
| `StartKey` | `StartTrigger.start()` | 读 `/dev/input/event*`，`select` |
| `StartGPIO` | `StartTrigger.start()` | 轮询 GPIO，`0.01s` 周期、`50ms` 消抖 |
| `StartEnter` | `StartTrigger.start()` | `stdin.readline()` |
| `RunPage` | `RunPage.start()` | `ThreadingHTTPServer`，每请求一线程 |
| `ScreenClient` worker | `ScreenClient.__init__` | 消费队列，POST `:8756` |
| prefetch | `run_round` 内 | `PREFETCH_STAGE` 命中时后台 `vision.scan`，`join(timeout=4.0)` |

### 4.4 关键超时与节拍

| 值 | 位置 | 含义 |
|---|---|---|
| `IDLE_GUARD_S = 9.0` | `run_competition.py` | 动作看门狗；超过则抖料 |
| `SORT_TIMEOUT_S = 12.0` | `controller.py` | 单件任务超时 |
| `flush(1.0)` | `run_round` | 等大屏推送完成 |
| `MAX_FAILS_BEFORE_SHAKE = 3` | `run_competition.py` | 连续失败位置数达到则抖料 |
| `SPOT_RADIUS_PX = 25.0` | `run_competition.py` | 同位置失败判定半径 |
| `skip_radius_px = 15.0` | `planner.pick_next` | 暂避半径 |
| `blocked_radius_px = 25.0` | `run_round` | 永久跳过半径 |
| `0.3s` | `StartTrigger.fire` | `arm` 后最小触发间隔 |
| `50ms` | `StartTrigger` GPIO | 消抖 |
| `1.5s × 3` | `_connect` | 串口重试 |
| `FINAL_HOLD_S = 3` | `run` | 一轮结束后保持大屏 |
| `10s` | `ScreenClient.available` | 大屏最近成功窗口 |
| `0.4s` | `ScreenClient._run` | 队列取超时 |
| `30` | `RunReport._prune` | 保留复盘轮数 |

### 4.5 锁与共享状态

- `SorterPlanner._lock`（`RLock`）：主线程写映射，执行页线程读 `slots_summary()`。
- `StartTrigger._lock`：`arm` 与 `fire` 互斥，保证只触发一次。
- `ScreenClient._q`（`Queue(maxsize=8)`）：只保留最新一条。
- `CompetitionApp.state_dict()` 被 web 线程读取，未加锁；只读快照，容忍瞬时不一致。
- 比赛锁文件 `/tmp/is_competition.lock`：`boot()` 成功后写入 pid；视觉门禁与调试台据此判断比赛运行。

## 5. 关键设计决策与原因

| 决策 | 原因 |
|---|---|
| 类别首次出现即分配盒并永久记住 | 中途重扫不能换盒，否则同类分到不同盒直接丢分 |
| 每抓一件都重新扫描 | 抓取会碰动其它件，旧坐标不可靠 |
| `skip` 暂避、`blocked` 永久跳过 | 抓失败先换一件；同一位置反复失败视为不可达 |
| `assess` 低置信度/重叠先抖料重扫 | 分错盒比慢更亏 |
| `GOTO_SLOT` 无 ACK 补发一次后放弃本件 | 盘未到位就抓放会放错盒；`GOTO_SLOT` 绝对槽位，重发无副作用 |
| 用 `execute_sorting_task_ex` 而非手动 `send_move` | 固件任务本身包含取件、PERMIT、夹取、放置、归位 |
| 大屏 `update_status` 后 `flush(1.0)` | 赛规要求显示完本件信息才分拣下一件 |
| 动作看门狗 9s 抖料 | 赛规 15s 无动作判负，留余量 |
| 失败上限三组（位置/连续/累计） | 防止卡在不可达位置无限循环，也防止抖料掩盖 15s 判负 |
| 一键启动只认待机后第一次触发 | 防止运行中误按导致重启 |
| 大屏推送后台线程 + 静默降级 | 大屏服务不可达不能拖住比赛 |
| 执行页只读 + 四个动作 | 比赛运行中不能有遥控入口 |

## 6. 不变量与禁区

1. 目录名保持 `UI/`，不要改名。
2. 大屏只显示「序号 / 货物名称 / 图片 / 分拣成功总数量」，不得加调试或操作控件。
3. 执行页不得增加手动控制机械臂、改参数、发原始命令的功能。
4. 单件 `sort_one` 默认 `12s`，必须小于赛规 `15s`；动作看门狗保持 `9s`。
5. `slot_for` 对同一 `category` 整轮必须返回同一槽位；不要按出现顺序重排。
6. 协议槽位是 `0~5`（`send_storage_slot(slot % 6)`），执行页与复盘显示是 `1~6`；转换只在 `controller` 和 `item` 两处。
7. 成功一件后先 `update_status` 再 `flush(1.0)`，顺序不能反。
8. `StartTrigger.fire` 在未 `arm` 或距 `arm` 不足 `0.3s` 时必须返回 `False`。
9. `ScreenClient` 的任何网络失败不得向调用方抛异常。
10. `RunReport` 的总线发布失败不得中断比赛。
11. 比赛锁路径固定 `/tmp/is_competition.lock`；`tools/vision_tool.py`、`tools/model_candidates.py`、`vision/gates.py` 都依赖它。
12. 执行页端口默认 `8088`；`IS_RUN_PAGE_PORT=0` 时不得启动服务，但比赛流程继续。

## 7. 失败模式与处理

| 现象 | 处理 |
|---|---|
| 串口打不开 | 重试 3 次（间隔 1.5s）；`ALLOW_MOCK=1` 转仿真，否则 `error` 并每 3s 重试 |
| 执行页端口占用 | `RunPage.start()` 返回 `False`，只记日志，比赛继续 |
| 大屏 `:8756` 不可达 | 推送队列丢弃/失败，`flush` 返回 `False`，本轮只提示一次 |
| 视觉无目标 | 抖料后重扫，最多 `MAX_EMPTY_SHAKES=2` 次，然后结束 |
| 抓空 `grip_fail` | `send_clear()`，记失败位置，换一件 |
| 储物盘无 ACK | 补发一次；仍失败返回 `slot_fail`，本件不抓，不计位置失败 |
| 急停 | `SortResult.fatal=True`，结束本轮，结果「急停」 |
| 连续/累计失败超限 | 结束本轮，结果「失败过多」 |
| 剩余件全在 blocked | 抖料 `MAX_BLOCKED_SHAKES=2` 次后结束「剩余货物无法抓取」 |
| 流程异常 | 捕获，结果「异常」，写执行页与日志 |
| 启动键无物理设备 | 自检 `warn`，仍可用执行页「开始」 |
| GPIO 初始化失败 | 只记日志，其它来源不受影响 |
| 大屏渲染异常 | `screen_png()` 返回 `None`，`/screen.png` 404 |

## 8. 已知限制与遗留问题

- `:8088` 无鉴权，局域网内可访问；设计前提是比赛现场隔离网络。
- `CompetitionApp.state_dict()` 无锁，web 线程与主线程并发读写可能读到半更新状态。
- `LOCK_FILE` 退出时不删除；依赖 `_competition_running()` 检查 pid 存活。若 pid 被复用可能误判。
- `start_competition.sh` 在 `CompetitionApp.boot()` 之前检查锁，首次启动不会触发「比赛模式门禁」分支，只有残留锁时才生效。
- 本地 Tk 兜底窗口已移除；`:8756` 不可达时装置屏无显示，只能通过执行页 `/screen` 预览。
- `CompetitionUI` 的 `force_local`/`fullscreen` 参数保留未用。
- `PREFETCH_STAGE` 依赖「机械臂已离开相机视野」，现场需确认；开启后每件约省 `0.3~0.5s`。
- 启动键的 GPIO 依赖 `Hobot.GPIO`，容器需 `--privileged`；USB 键依赖 `/dev/input` 透传。
- 复盘目录保留 `IS_RUNS_KEEP=30` 轮，超出自动删除。
