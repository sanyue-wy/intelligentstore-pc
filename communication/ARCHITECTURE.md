# communication/ 架构

## 1. 职责

把上位机指令变成 STM32 下位机可执行的 32 字节帧，把下位机 20Hz 状态帧还原为 `HostStatus` 并分发给上层。负责连接管理、ACK 重发、链路活性判断和一次完整分拣闭环（`execute_sorting_task_ex`）。不负责分盒决策、视觉识别和赛规复核。

## 2. 在系统中的位置

```
UI/controller.py ──execute_sorting_task_ex()──┐
webui/comm_debug.py ──send_cmd()/send_*()────┤
MessegeCenter/router.py ──comm/cmd/send 等───┤
                                             ▼
                              communication/client.py
                                │ 32B 帧       ▲ 32B 状态帧
                                ▼              │
                         USB CDC (/dev/ttyACM*)
                                │              │
                                ▼              │
                              STM32 固件 ──────┘
        client.on_status_callbacks ──▶ MessegeCenter/router.py ──▶ comm/status
```

依赖：`pyserial`、`protocol.py`、`serial_discovery.py`、`mock_device.py`。被 `UI`、`webui`、`MessegeCenter/router.py` 调用。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `protocol.py` | 帧结构体、全部枚举、`pack_cmd` / `unpack_status`、`StreamFramer`；纯数据，无 I/O |
| `client.py` | `IntelligentSortingClient`：连接、接收线程、ACK、全部下发方法、任务执行器 |
| `serial_discovery.py` | 串口枚举与排序、`resolve_port` 优先级、`open_serial`、`describe_scan` |
| `mock_device.py` | `MockSTM32`：无硬件仿真，20Hz 状态、ACK、PICK 时序 |
| `interfaces.py` | `CommLinkBase` / `SortingClientBase` / `CommBackend` 与后端注册表 |
| `__init__.py` | re-export 全部公开符号；`IntelligentSortingHost` 兼容别名 |
| `test_comm.py` / `test_permit_fallback.py` | 协议、客户端、兜底许可测试 |

## 4. 主要流程 / 线程与时序

### 4.1 连接

```
connect_auto()
  ├─ resolve_port: 显式 port > STM_PORT > 自动扫描 (/dev/ttyACM*、/dev/ttyUSB*、COMx，按评分排序)
  ├─ connect(port) 成功 → 启动 HostRxWorker 线程
  └─ 失败且 fallback_mock=True → connect_mock() 启动 MockSTM32
```

`connect()` 初始 SEQ 避开固定值 1，防止下位机残留 `s_ack_seq=1` 去重冲突。

### 4.2 接收

`HostRxWorker` 循环读串口（`timeout=0.05`），把字节交给 `StreamFramer`：找 `AA 55`、校验 VER/TYPE、丢弃垃圾字节、拼接半包。完整帧解析为 `HostStatus` 后更新 `_latest_status` 与 `_last_rx_time`，再触发 `on_status_callbacks`。仿真模式由 `MockSTM32` 的 20Hz 线程回调同样的入口。

链路活性：`is_link_alive` 要求已连接且距最近一帧 `< 1.0s`。下位机断流 1s 即视为失联。

### 4.3 下发与 ACK

```
send_cmd(flags, ..., wait_ack=True, ack_timeout_s=0.5, retries=2)
  for attempt in range(retries + 1):        # 最多 3 次
      seq = _next_seq()                     # 每次重试换新 SEQ
      frame = pack_cmd(...)
      注册 pending_acks[seq] = Event
      write(frame)
      等 Event，最长 ack_timeout_s
      命中 → True；超时 → ack_timeouts += 1，重试
  全部失败 → False
```

ACK 匹配是模糊的：`ack == seq` 或 `ack > seq && ack - seq < 500`。这样丢一帧 ACK 后，后续帧的 ACK 也能放行等待者。代价是理论上可能误认。

### 4.4 分拣闭环（`execute_sorting_task_ex`）

```
清报警（如有）
  → send_move(x, y, timeout_ms=timeout_s*1000)
  → 等 RES_FLAGS.PICK(0x04) 或 RES_STAGE=GRIP(2)
       └─ 兜底：若 PERMIT_FALLBACK=1，运动到目标 ≤ PERMIT_ARRIVE_TOL_MM(5mm)
          且稳定 PERMIT_STABLE_S(1s) 且已过 PERMIT_MIN_ELAPSED_S(0.5s) → 视为到位
  → permit_callback 二次确认（可选）
  → send_permit()
  → 等 DONE；抓空 / 急停 / ABORT / 超时分别返回对应字段
```

`permit_delay_s` 是发许可前的固定等待；`cancel_token()` 返回真时中止；`progress_callback(msg, pct)` 上报阶段。

## 5. 关键设计决策

- **定长 32B 小端帧**：与下位机 `host_comm.h` 对齐，解析无歧义；无 CRC，依赖 USB CDC 链路层校验。
- **每次重试换新 SEQ**：避免下位机按 SEQ 去重导致「重发被静默丢弃、永远等不到 ACK」。
- **ACK 模糊匹配**：容忍 ACK 丢失；代价是可能把后续 ACK 当作当前 ACK。
- **`execute_sorting_task_ex` 封装完整闭环**：上层不要手拼 `send_move + z_down + grip`；旧 controller 因不发 PERMIT 停在取件位。
- **PICK 兜底**：兼容不置 `RES_FLAGS.PICK` 的旧固件；默认开启，可用 `PERMIT_FALLBACK=0` 关闭。
- **mock 降级**：无人值守时没有串口也返回 `True`，让上层流程可跑通；比赛现场应确认 `is_mock` 为假。

## 6. 不变量与禁区

- 帧长必须 32 字节；SOF `0xAA 0x55`；下行 TYPE `0x01`、上行 `0x81`；VER `0x01`。
- 坐标单位微米，`target_x_mm` 属性负责 mm↔µm。
- 分拣必须走 `execute_sorting_task_ex`，不能跳过 `PERMIT`。
- 急停 `send_estop()` 的 `wait_ack` 默认 `False`，不要改成等待 ACK。
- `MessegeCenter/router.py` 依赖 `on_status_callbacks` / `on_alarm_callbacks` 的名字与语义。
- 不要改目录名 `communication`；不要新增会阻塞接收线程的同步 I/O。

## 7. 失败模式与处理

| 现象 | 处理 |
|---|---|
| 串口打不开 | `connect` 返回 `False`；`connect_auto` 降级 mock |
| 收不到状态帧 | `is_link_alive=False`；`link_age_s` 持续增大 |
| ACK 超时 | 每次重试换 SEQ；3 次失败返回 `False`，`stats["ack_timeouts"]` 累加 |
| 串口异常拔出 | 接收线程 `_notify_connection(False, ...)` 后退出 |
| 垃圾字节/半包 | `StreamFramer` 丢弃并继续找同步头 |
| 未标定导致坐标越界 | 下位机回 `ErrorMask.PARAM`；任务失败。先跑视觉标定（见 `vision/`） |
| 固件不置 PICK | 默认兜底发许可；必要时调 `PERMIT_ARRIVE_TOL_MM` |

## 8. 已知限制与遗留

- 32B 帧无 CRC；重发换新 SEQ 后下位机去重失效，ACK 丢失时命令可能执行两次（比赛路径用绝对槽位与任务闭环，影响有限）。
- ACK 用 `ack > s && ack-s < 500` 模糊匹配，非精确匹配。
- 监控预置了 communication 模块，但只有视觉发心跳；比赛程序未启动 `MonitorService`。
- `on_connection_callbacks` 未由 `router.py` 桥接到总线，调用方需自行接管。
