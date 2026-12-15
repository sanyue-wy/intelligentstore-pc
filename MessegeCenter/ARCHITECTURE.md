# MessegeCenter/ 架构

## 1. 职责

进程内发布/订阅总线、跨模块事件路由、按赛规复核比赛信息。比赛主循环直接调用视觉与通讯，**不依赖总线**；总线是旁路，负责心跳、告警、调试界面和赛后信息校验。总线故障不应中断比赛动作。

## 2. 在系统中的位置

```
vision/service.py ──publish vision/target──▶ ┌──────────────────────┐
communication/client.py ──on_status──▶ router │  MessegeCenter/bus.py │
UI/run_report.py ──publish race/*───────────▶ │  + router.py          │
moniter/service.py ──publish monitor/*──────▶ │  + race.py            │
                                              └──────────┬───────────┘
                                                         │ subscribe
                              webui 调试页 / moniter / UI/run_report
```

依赖：无第三方库；`router.py` 延迟导入 `communication`，未装 pyserial 时总线仍可用。被 `vision`、`moniter`、`UI`、`webui`、`tools/vision_tool.py` 使用。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `topics.py` | 全部主题常量 + `Message`、`VisionTarget`、`ModuleHeartbeat`、`SystemAlert`、`LogMessage`、`RaceState`、`SortRecord`、`RaceRule` |
| `bus.py` | `MessageBus`：订阅表、分发线程/同步分发、历史环形缓冲、统计、单例 `get_message_bus()` |
| `interfaces.py` | `MessageBusBase`、`MessageRouterBase`、`MessageBusBackend` 与后端注册表 |
| `router.py` | `MessageRouter`：通讯桥接、`task/*` 下发分拣 |
| `race.py` | `RaceLedger`：`race/*` 订阅、类别/盒位/序号/总数/空闲校验 |
| `__init__.py` | re-export 主题、数据类、总线入口 |

## 4. 主要流程 / 线程与时序

### 4.1 发布与分发

```
publish(topic, payload, sender)
  ├─ 构造 Message（自增 msg_id、timestamp）
  ├─ 写入历史缓冲（上限 500，超出丢最旧）
  ├─ self_dispatch=True  → 在当前线程依次调用匹配 handler（异常隔离）
  └─ self_dispatch=False → 入有界队列（上限 20000），daemon 线程消费
```

订阅匹配用 `fnmatch`：`vision/*` 匹配 `vision/target`；精确主题与模式可并存。`wait_dispatched()` / `flush()` 用于异步模式确认送达。

### 4.2 路由

`attach_communication(client)` 把客户端回调挂到总线，并订阅 `comm/*`、`task/*`。`task/start` 到达后起后台线程执行 `execute_sorting_task_ex`，期间发布 `task/progress`，结束发布 `task/done`；`task/cancel` 置取消标志。

### 4.3 比赛账本

`RaceLedger` 订阅 `race/state|item|event`：

- `running` 清零并记开始时间；`finished` 汇总。
- 每件 `SortRecord`：category ↔ 盒号一一对应；第 7 类、单盒第 5 件、序号跳号、缺名称/图片、总数不符 → `race/rule`。
- 任何 `race/*` 都算活动；12s 无活动 warn，15s error。
- 结论同时发 `monitor/alert`。

## 5. 关键设计决策

- **单例总线**：各模块共享同一订阅表；`self_dispatch` 首次创建后固定。
- **默认同步分发**：兼容旧调用方「publish 后立刻 get_stats/get_history 可见」的写法；高负载用异步。
- **旁路设计**：比赛动作不经过总线，避免消息积压影响实时性。
- **数据类唯一定义在 `topics.py`**：`isinstance` 判断依赖同一类对象，重复定义会让分拣闭环静默失效。
- **账本只记录与告警**：15s 规则的强制动作由 `UI` 主循环 9s 看门狗保证。

## 6. 不变量与禁区

- 目录名 `MessegeCenter` 不得改名。
- `Message` / `VisionTarget` / `ModuleHeartbeat` 只能在 `topics.py` 定义；其它模块只 re-export。
- 订阅回调必须快（毫秒级），重活自起线程；同步模式下慢回调会阻塞发布者。
- `router.py` 对 `communication` 的导入保持延迟导入，保证无 pyserial 环境可用总线。
- 不要依赖 `race/*` 驱动比赛动作。

## 7. 失败模式与处理

| 现象 | 处理 |
|---|---|
| 订阅者抛异常 | 被捕获隔离，其他订阅者继续；同一 handler 10s 内只记一次日志 |
| 异步队列满 | 按 `max_queue_size` 丢弃并计入 `get_stats()` |
| 总线不可用 | `publish_*` 辅助函数吞异常；比赛继续 |
| 重复定义 `VisionTarget` | `router.py` 的 `isinstance` 失败，分拣闭环静默不执行；只从 `topics.py` 导入 |
| 慢订阅者拖慢发布 | 改用 `get_message_bus(self_dispatch=False)` |

## 8. 已知限制与遗留

- 默认同步分发与 `interfaces.py` 契约不符；赛后计划改异步并回归所有调用方。
- 历史缓冲固定 500 条，超出丢最旧。
- 账本只覆盖赛规可自动判定的项；图片是否真正显示、机械臂是否到位仍需真机确认。
