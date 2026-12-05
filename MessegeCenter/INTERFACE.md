# MessegeCenter/ 接口契约

进程内消息总线 + 业务路由 + 比赛信息账本。目录名 `MessegeCenter` 是历史拼写，**不要改名**。契约源文件：`interfaces.py`；全系统数据类唯一定义处：`topics.py`。

## 1. 对外类 / 函数

### 1.1 总线（`bus.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `MessageBus` | `MessageBus(max_history=500, max_queue_size=20000, self_dispatch=True, dispatch_wait_s=0.0, on_error=None)` | 单分发线程 + 有界队列 |
| `subscribe` | `subscribe(topic_pattern: str, handler: Callable[[Message], None]) -> None` | 精确或 fnmatch 通配（`vision/*`） |
| `unsubscribe` | `unsubscribe(topic_pattern: str, handler) -> None` | — |
| `unsubscribe_all` | `unsubscribe_all(handler) -> int` | 返回移除数量 |
| `publish` | `publish(topic: str, payload: Any, sender: str = "system") -> Message` | 返回 `Message` |
| `publish_many` | `publish_many(items) -> List[Message]` | 批量发布 |
| `wait_dispatched` | `wait_dispatched(msg_or_id, timeout: float = 2.0) -> bool` | 等待异步分发完成 |
| `flush` | `flush(timeout: float = 2.0) -> bool` | 排空队列 |
| `get_history` | `get_history(topic_pattern: Optional[str] = None, limit: int = 100) -> List[Message]` | 历史回溯 |
| `clear_history` | `clear_history() -> None` | — |
| `get_stats` | `get_stats() -> Dict[str, Any]` | 发布/分发/丢弃计数 |
| `shutdown` | `shutdown(timeout: float = 2.0) -> None` | 停止分发线程 |
| `get_message_bus` | `get_message_bus(self_dispatch: bool = True) -> MessageBus` | 全局线程安全单例；`self_dispatch` 只在首次创建生效 |
| `reset_message_bus` | `reset_message_bus() -> None` | 销毁单例（测试/热重载） |

订阅者异常被捕获隔离，同一 handler 的错误日志最小间隔 `10.0s`。

### 1.2 后端注册（`interfaces.py`）

| 函数 | 签名 | 说明 |
|---|---|---|
| `register_message_bus_backend` | `(backend: MessageBusBackend, *, replace: bool = True) -> None` | 名称空抛 `ValueError`；工厂不可调用抛 `TypeError` |
| `list_message_bus_backends` | `() -> List[str]` | — |
| `get_message_bus_backend` | `(name: Optional[str] = None) -> MessageBusBackend` | 未注册抛 `KeyError` |
| `create_message_bus` | `(backend: Optional[str] = None) -> MessageBusBase` | 推荐入口 |

`DEFAULT_BACKEND = "inproc_eventbus"`。

### 1.3 业务路由（`router.py`）

`MessageRouter(bus: Optional[MessageBus] = None)`，实现 `MessageRouterBase`。

| 方法 | 签名 | 说明 |
|---|---|---|
| `attach_communication` | `attach_communication(client: IntelligentSortingClient) -> None` | 挂载通讯客户端并建立双向桥接 |
| `start` / `stop` | `() -> None` | 路由启停 |

`attach_communication` 建立的映射：

| 方向 | 触发 | 动作 |
|---|---|---|
| 通讯 → 总线 | `client.on_status_callbacks` | `publish("comm/status", HostStatus)` |
| 通讯 → 总线 | `client.on_alarm_callbacks` | `publish("sys/log", {"level":"WARN","msg":...})` |
| 总线 → 通讯 | `comm/cmd/send`（`HostCmd`） | `send_cmd(...)` |
| 总线 → 通讯 | `comm/estop` | `send_estop()` |
| 总线 → 通讯 | `comm/clear` | `send_clear()` |
| 总线 → 通讯 | `task/permit` | `send_permit(task_id)` |
| 总线 → 通讯 | `task/cancel` | `send_cancel()`，置取消标志 |
| 总线 → 任务 | `task/start`（`VisionTarget`/dict） | 后台线程执行 `execute_sorting_task_ex`，发布 `task/progress`、`task/done` |

### 1.4 比赛信息账本（`race.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `RaceLedger` | `RaceLedger(bus, idle_limit_s=15.0, idle_warn_s=12.0, max_slots=6, max_per_slot=4)` | 订阅 `race/*` |
| `start` / `stop` | `() -> RaceLedger` / `() -> None` | 启停 |
| `snapshot` | `() -> RaceSnapshot` | 当前权威计数与规则结论 |
| `publish_state` | `publish_state(bus, state: str, **kw)` | `state = idle | running | finished` → `race/state` |
| `publish_item` | `publish_item(bus, **kw)` | 过滤为 `SortRecord` 字段 → `race/item` |
| `publish_event` | `publish_event(bus, msg: str, level: str = "info")` | → `race/event` |

`RaceSnapshot.to_dict()` 返回：`state`、`run_id`、`started_at`、`elapsed_s`、`total_done`、`attempts`、`failures`、`last_seq`、`slots`、`rules`、`result`、`expected_total`、`last_activity`。

### 1.5 数据类（`topics.py`，全系统唯一定义处）

| 类 | 字段 |
|---|---|
| `Message` | `topic`、`payload`、`sender="unknown"`、`timestamp`、`msg_id=0` |
| `VisionTarget` | `target_id`、`color`、`shape`、`confidence`、`u_pixel`、`v_pixel`、`x_mm`、`y_mm`、`class_name`、`label`、`info`、`category`、`bbox`、`angle_deg`、`hits`、`timestamp`、`diagnostics` |
| `ModuleHeartbeat` | 模块名、时间戳等（见 `topics.py`） |
| `SystemAlert` | 级别、来源、消息等（见 `topics.py`） |
| `LogMessage` | `level`、`tag`、`content`、`timestamp` |
| `RaceState` | `state`、`run_id`、`result`、`total_done`、`expected_total`、`timestamp` |
| `SortRecord` | `seq`、`label`、`category`、`slot`、`result`、`total`、`image`、`conf`、`x_mm`、`y_mm`、`elapsed_s`、`timestamp` |
| `RaceRule` | `code`、`level`、`message`、`timestamp` |

`VisionTarget` / `ModuleHeartbeat` / `Message` 由 `vision/interfaces.py` 与 `moniter/interfaces.py` re-export；**不要重复定义**，`router.py` 用 `isinstance(payload, VisionTarget)` 判断任务载荷。

## 2. HTTP 接口

无。`race/*` 的网页查看属于调试台，路由写在 `../webui/INTERFACE.md`。

## 3. 消息 topic

| topic | 负载 | 发布方 | 订阅方 |
|---|---|---|---|
| `comm/status` | `HostStatus` | `router.py` | 调试台、监控、流程 |
| `comm/cmd/send` | `HostCmd` | 上层 | `router.py` |
| `comm/estop` / `comm/clear` / `comm/connection` | — / — / `(bool, str)` | 上层 | `router.py` / 调用方 |
| `vision/frame` | 帧 | vision | 调试台 |
| `vision/target` | `VisionTarget` | vision | 流程、账本 |
| `vision/trigger` / `vision/calib` | — | 上层 | vision |
| `task/start` | `VisionTarget` 或 dict | 上层 | `router.py` |
| `task/progress` | dict | `router.py` | 调试台 |
| `task/permit` / `task/cancel` | task_id / — | 上层 | `router.py` |
| `task/done` | dict `{task_id, success}` | `router.py` | 上层 |
| `monitor/heartbeat` | `ModuleHeartbeat` | 各模块 | `moniter` |
| `monitor/alert` | `SystemAlert` | 监控/账本 | 调试台 |
| `monitor/metrics` | dict | 监控 | 调试台 |
| `race/state` | `RaceState` | `UI/run_report.py` | 账本 |
| `race/item` | `SortRecord` | `UI/run_report.py` | 账本 |
| `race/event` | dict `{level, msg}` | `UI/run_report.py` | 账本（兼活动心跳） |
| `race/rule` | `RaceRule` | `RaceLedger` | 调试台 |
| `sys/log` | dict 或 `LogMessage` | 各模块 | 调试台 |

通配符：`*`、`vision/*`、`comm/*`、`task/*`、`race/*`。

## 4. 配置文件

无配置文件。常量：`DEFAULT_HISTORY_SIZE=500`、`DEFAULT_QUEUE_SIZE=20000`、`MAX_SLOTS=6`、`MAX_PER_SLOT=4`、`IDLE_LIMIT_S=15.0`、`IDLE_WARN_S=12.0`、`_ERROR_LOG_INTERVAL_S=10.0`。

## 5. 命令行

无。

## 6. 契约外但上层在用的属性

- `MessegeCenter.__init__` 直接 re-export `get_message_bus`、`reset_message_bus`、全部 `TOPIC_*` 与数据类；上层普遍 `from MessegeCenter import TOPIC_..., VisionTarget`。
- `MessageBus.get_stats()` 的键名被调试台与测试读取。
- `RaceLedger.snapshot()` 被 `UI/run_report.py` 与调试页读取。

## 7. 不一致

- `interfaces.py` 契约要求 `publish()` 在调用方线程之外分发、不得阻塞发布者；`MessageBus` 默认 `self_dispatch=True`，在 `publish()` 调用线程同步回调。历史遗留，赛前不改默认值；高负载场景用 `get_message_bus(self_dispatch=False)`。
- `interfaces.py` 的 `MessageRouterBase` 只声明 `start/stop`；实现类另有 `attach_communication`、`comm_client` 等属性，上层直接使用。
- `MessageRouter.__init__` 的 `bus` 参数类型标注为 `Optional[MessageBus]`，但 `MessageRouterBase` 接受 `MessageBusBase`；当前只有进程内实现。
