# moniter/ 快速操作

## 常用操作

### 1. 启动监控服务

```bash
python3 - <<'PY'
from moniter import create_monitor_service
mon = create_monitor_service()
mon.start(interval_s=1.0)
print(mon.check_all_modules())
print(mon.get_system_metrics())
print(mon.get_active_alerts())
mon.stop()
PY
```

### 2. 发一条模块心跳

```python
from MessegeCenter import get_message_bus, TOPIC_MONITOR_HEARTBEAT, ModuleHeartbeat
get_message_bus().publish(
    TOPIC_MONITOR_HEARTBEAT,
    ModuleHeartbeat(module_name="vision", status="OK", fps=25.0, details={}),
    sender="vision",
)
```

### 3. 故障演练

```python
# 停止某模块心跳 3 秒，再查：
print(mon.check_all_modules()["vision"].status)   # OFFLINE
print(mon.get_active_alerts())                     # code=1001
```

### 4. 网页查看

```bash
./is.sh web    # :8090 →「完整调试」页：心跳、资源、告警看板
```

## 验收方法

```bash
python3 -m unittest moniter.test_monitor
```

- 全部 `OK`。
- 持续发心跳的模块保持 `OK`；停发 3s 后变 `OFFLINE`。
- `monitor/metrics` 每秒有新值，四个指标键齐全。
- 恢复心跳后 `code=1001` 告警自动解除。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 所有模块显示 `OFFLINE` | 心跳未发布 / 总线不同实例 | 确认各模块用 `get_message_bus()` 单例；检查 topic 名 |
| 某个模块一直 `OFFLINE` | 该模块未发心跳或名写错 | 用固定名 `communication/vision/message_center/coordinator/monitor` |
| 没收到离线告警 | 该模块从未上报过心跳 | 属预期：从未上报不算故障；先发一次心跳 |
| 资源指标全 0 | psutil 采集异常 | 查日志；确认容器内可读 `/proc` |
| 告警重复刷屏 | 用了不同 `source+code` | 同一故障保持 `source+code` 不变 |
| 比赛时没有监控 | 比赛程序未启动 `MonitorService` | 属当前设计；需要时在启动脚本中显式启动 |

原理见 `ARCHITECTURE.md`，接口见 `INTERFACE.md`。
