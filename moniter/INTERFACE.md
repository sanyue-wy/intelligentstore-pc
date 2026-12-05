# moniter/ 接口契约

模块心跳看门狗、主机资源采集、告警生命周期。目录名 `moniter` 是历史拼写，**不要改名**。契约源文件：`interfaces.py`。

## 1. 对外类 / 函数

### 1.1 后端注册（`interfaces.py`）

| 函数 | 签名 | 说明 |
|---|---|---|
| `create_monitor_service` | `create_monitor_service(bus: Optional[Any] = None) -> MonitorServiceBase` | 按默认后端创建；`bus` 为空时用全局总线 |
| `register_monitor_backend` | `register_monitor_backend(backend: MonitorBackend, *, replace: bool = True) -> None` | 名称空 `ValueError`；工厂不可调用 `TypeError` |
| `list_monitor_backends` | `() -> List[str]` | — |
| `get_monitor_backend` | `(name: Optional[str] = None) -> MonitorBackend` | 未注册 `KeyError` |

`DEFAULT_BACKEND` 为内置实现名。

### 1.2 `MonitorServiceBase`（上层唯一门面）

| 成员 | 签名 | 说明 |
|---|---|---|
| `capabilities` | `@property -> MonitorCapabilities` | `supports_host_metrics`、`supports_alert_history`、`supports_fault_injection`、`extra` |
| `start` | `start(interval_s: float = 1.0) -> None` | 启动巡检线程；失败只记日志 |
| `stop` | `stop() -> None` | 可重复调用 |
| `check_all_modules` | `() -> Dict[str, ModuleStatusRecord]` | 模块健康快照 |
| `get_system_metrics` | `() -> Dict[str, Any]` | 主机指标 |
| `get_active_alerts` | `() -> List[SystemAlert]` | 在位告警 |
| `clear_all_alerts` | `() -> None` | 清空在位告警 |

### 1.3 内置实现

| 类 | 文件 | 职责 |
|---|---|---|
| `MonitorService` | `service.py` | 订阅 `monitor/heartbeat`，巡检线程发布 `monitor/metrics`，离线告警 `code=1001` |
| `HealthWatchdog` | `health.py` | 心跳记录、3s 超时判定、psutil 资源采集 |
| `AlertManager` | `alert.py` | 告警产生/解除/历史；同 `source+code` 覆盖更新 |

`MonitorService` 额外方法：`get_alert_history(limit: int = 50) -> List[SystemAlert]`、`running: bool`。

### 1.4 数据契约

`ModuleHeartbeat`（定义在 `MessegeCenter/topics.py`，本模块 re-export）：`module_name: str`、`status: str = "OK"`、`fps: float = 0.0`、`details: Dict[str, Any]`、`timestamp: float`。

`SystemAlert`（同上）：`level: str`（INFO/WARNING/ERROR/CRITICAL）、`source: str`、`code: int`、`message: str`、`timestamp: float`。

`ModuleStatusRecord`（dataclass）：`module_name`、`last_heartbeat_time=0.0`、`status="OFFLINE"`、`fps=0.0`、`timeout_threshold_s=3.0`、`details={}`。属性 `is_alive`（距最近心跳 ≤ 阈值）、`elapsed_since_last`（从未上报返回 `999.0`）。

主机指标键：`cpu_percent`、`memory_percent`、`memory_used_mb`、`threads_count`；采集失败时全为 `0`。

## 2. HTTP 接口

无。`:8090` 的监控看板路由写在 `../webui/INTERFACE.md`。

## 3. 消息 topic

| topic | 负载 | 发布方 | 订阅方 |
|---|---|---|---|
| `monitor/heartbeat` | `ModuleHeartbeat` | 各模块（视觉服务自动 1Hz） | `MonitorService` |
| `monitor/metrics` | dict（1.4 的四个键） | `MonitorService` 巡检线程 | 调试台 |
| `monitor/alert` | `SystemAlert` | `MonitorService`、`RaceLedger` | 调试台、日志 |
| `sys/log` | dict | `MonitorService`（离线告警） | 调试台 |

固定模块名：`communication`、`vision`、`message_center`、`coordinator`（预置）；`monitor` 自身也发心跳。

## 4. 配置文件

无配置文件。常量：`ALERT_CODE_MODULE_OFFLINE = 1001`；默认心跳阈值 `3.0s`；巡检周期默认 `1.0s`，`start()` 下限 `0.05s`。

## 5. 命令行

无。

## 6. 契约外但上层在用的属性

- `MonitorService.get_alert_history(limit=50)` 不在 `MonitorServiceBase` 中，调试台直接调用。
- `MonitorService.running` 属性。
- `ModuleStatusRecord.is_alive` / `elapsed_since_last` 被看板直接读取。
- `moniter.__init__` re-export `HealthWatchdog`、`AlertManager`、`MonitorService`、`ModuleHeartbeat`、`SystemAlert`。

## 7. 不一致

- `ModuleStatusRecord.status` 初值就是 `"OFFLINE"`，看门狗判定后可能覆写为 `OFFLINE`；无法仅凭该字段区分「从未上报」与「上报后超时」。
- `ModuleHeartbeat.timestamp` 用系统时间，`ModuleStatusRecord` 用 `time.monotonic()` 记录接收时刻；两者不直接比较。
- 比赛程序当前**没有启动** `MonitorService`；只有视觉发心跳。预置的 communication / message_center / coordinator 模块不会被判离线（从未上报不算故障），但也没有覆盖。
- `interfaces.py` 的 `MonitorServiceBase` 未声明 `get_alert_history`，实现类有。
