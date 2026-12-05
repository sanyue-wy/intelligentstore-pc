# MessegeCenter/ 快速操作

## 常用操作

### 1. 订阅与发布

```bash
python3 - <<'PY'
from MessegeCenter import get_message_bus, TOPIC_VISION_TARGET, VisionTarget
bus = get_message_bus()
bus.subscribe("vision/*", lambda m: print(m.topic, m.payload))
bus.publish(TOPIC_VISION_TARGET, VisionTarget(color="red", category="cube|red|"), sender="vision")
print(bus.get_history("vision/*", limit=5))
print(bus.get_stats())
PY
```

### 2. 高负载场景用异步总线

```python
from MessegeCenter import get_message_bus
bus = get_message_bus(self_dispatch=False)   # 只在首次创建时生效
bus.publish("vision/frame", frame, sender="vision")
bus.flush(2.0)
```

### 3. 启动比赛账本

```python
from MessegeCenter import get_message_bus
from MessegeCenter.race import RaceLedger, publish_state, publish_item
bus = get_message_bus()
ledger = RaceLedger(bus).start()
publish_state(bus, "running", run_id="demo", expected_total=12)
publish_item(bus, seq=1, label="红色五棱柱", category="pentagon|red|", slot=1, result="ok", total=1)
print(ledger.snapshot().to_dict())
ledger.stop()
```

### 4. 挂载通讯客户端

```python
from MessegeCenter import get_message_bus
from MessegeCenter.router import MessageRouter
from communication import create_comm_client
router = MessageRouter(get_message_bus())
router.attach_communication(create_comm_client())
```

### 5. 网页查看

```bash
./is.sh web    # :8090 →「完整调试」页查看 race/*、monitor/*、sys/log
```

## 验收方法

```bash
python3 -m unittest MessegeCenter.test_bus
```

- 全部 `OK`。
- 订阅 `vision/*` 后发布 `vision/target` 能收到；`get_history` 能回溯。
- 发布者抛异常不影响其他订阅者。
- `RaceLedger` 对第 7 类、单盒第 5 件、12s/15s 空闲分别产出 `race/rule`。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 订阅了但收不到消息 | 主题拼写不符 / 通配符写法不对 | 用 `vision/*` 验证；核对 `topics.py` 常量 |
| `isinstance(payload, VisionTarget)` 为假 | 在别处重复定义了 `VisionTarget` | 只从 `MessegeCenter`（或 re-export 的 `vision`）导入 |
| 发布后 `get_history` 看不到 | 用了 `self_dispatch=False` 且未等待 | 调 `flush()` 或 `wait_dispatched()` |
| 视觉 30FPS 被拖慢 | 默认同步分发 + 慢订阅者 | 首次取总线时用 `get_message_bus(self_dispatch=False)` |
| 比赛账本没有结论 | 未启动 `RaceLedger`，或 `UI/run_report.py` 未发布 `race/*` | 启动账本；确认比赛报告模块在发消息 |
| 总线报错但比赛正常 | 旁路设计，属预期 | 查 `sys/log`；不影响动作 |

原理见 `ARCHITECTURE.md`，接口见 `INTERFACE.md`。
