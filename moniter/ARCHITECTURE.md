# moniter/ 架构

## 1. 职责

订阅模块心跳，3s 未上报判定离线并发告警；周期采集主机 CPU/内存/线程并发布指标；管理告警的在位状态与历史。不参与比赛动作，不控制任何硬件。

## 2. 在系统中的位置

```
vision/service.py ──1Hz monitor/heartbeat──▶ MonitorService
                                               │ 订阅总线
                                               ├─▶ monitor/metrics
                                               └─▶ monitor/alert (code=1001)
RaceLedger ──monitor/alert (code=400)──────────▶ 调试台 / 日志
```

依赖：`psutil`、`MessegeCenter`（总线与数据类）。被 `webui` 看板、`tools/vision_tool.py` 读取。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `interfaces.py` | `MonitorServiceBase`、`HealthWatchdogBase`、`AlertManagerBase`、`MonitorCapabilities`、`ModuleStatusRecord`、后端注册表 |
| `health.py` | `HealthWatchdog`：预置 4 个模块、记录心跳、超时判定、psutil 指标 |
| `alert.py` | `AlertManager`：产生/解除/查询告警，保留历史 |
| `service.py` | `MonitorService`：巡检线程、订阅心跳、发布指标与离线告警 |
| `__init__.py` | re-export 契约、数据类与内置实现 |

## 4. 主要流程 / 线程与时序

```
start(interval_s=1.0)
  └─ daemon 巡检线程：每 interval_s 执行 _tick()
       ├─ watchdog.check_all_modules()
       │    └─ 距最近心跳 > 3s 且曾上报 → status=OFFLINE
       ├─ 发布 monitor/metrics
       ├─ 离线模块 → raise_alert(WARNING, name, 1001, ...)
       ├─ 恢复的模块 → resolve_alert(name, 1001)
       └─ 自身心跳 monitor（fps = 1/interval_s）
```

`stop()` 置停止事件并 join 线程。`start()` 幂等：已在运行只更新周期。

## 5. 关键设计决策

- **从未上报不算故障**：避免比赛程序未启动监控/通讯时产生误报。
- **`source+code` 唯一**：同一模块同一错误只保留一条在位告警，恢复时按 `source+code` 解除。
- **旁路**：监控线程异常只记日志，不抛给主流程。
- **3s 阈值**：心跳要求 ≥1Hz，留 3 倍余量。

## 6. 不变量与禁区

- 目录名 `moniter` 不得改名。
- 心跳 `module_name` 用固定名，改名字会导致看板与告警对不上。
- 不要在巡检线程里做阻塞 I/O；`interval_s` 下限 `0.05s`。
- 不要因为离线告警去干预比赛流程；监控只报告。

## 7. 失败模式与处理

| 现象 | 处理 |
|---|---|
| 模块心跳停止 | 3s 后 `OFFLINE` + `code=1001` 告警；恢复后自动解除 |
| psutil 采集失败 | 指标返回 0，不抛异常 |
| 总线不可用 | 巡检线程捕获异常继续下一周期 |
| 重复告警 | 同 `source+code` 覆盖，不重复堆积 |
| 比赛程序未启动监控 | 只有视觉心跳；其余模块从未上报，不告警 |

## 8. 已知限制与遗留

- 比赛程序当前未启动 `MonitorService`，监控只在调试台/独立服务中使用。
- 预置 communication / message_center / coordinator 三个模块没有实际心跳，属覆盖缺口，不会误报。
- 告警历史容量由 `AlertManager` 内部限制，页面默认取 50 条。
