# communication/ 接口契约

上位机 ⇄ STM32 下位机，USB CDC 虚拟串口，32 字节定长小端二进制帧。下位机 20Hz 上报状态；上位机命令带 SEQ + ACK 重发。契约源文件：`interfaces.py`（抽象门面）与 `protocol.py`（帧与枚举）。

## 1. 对外类 / 函数

### 1.1 后端注册（`communication/interfaces.py`）

| 函数 | 签名 | 返回值 | 说明 |
|---|---|---|---|
| `create_comm_client` | `create_comm_client(backend: str = DEFAULT_BACKEND, **kwargs) -> SortingClientBase` | 客户端实例 | 按名取后端工厂并实例化 |
| `register_comm_backend` | `register_comm_backend(backend: CommBackend) -> None` | 无 | 注册/覆盖后端，模块导入时完成 |
| `list_comm_backends` | `list_comm_backends() -> List[str]` | 后端名列表 | — |
| `get_comm_backend` | `get_comm_backend(name: str) -> CommBackend` | 后端描述 | 名称不存在时抛 `KeyError` |

`DEFAULT_BACKEND = "usb_cdc_32b"`。

`CommCapabilities`（dataclass）：`supports_serial_port_listing: bool = True`、`supports_mock_mode: bool = True`、`supports_raw_frame_injection: bool = True`、`supports_multi_axis: bool = True`、`extra: Dict[str, Any]`。

### 1.2 门面 `SortingClientBase`（上层唯一依赖）

| 成员 | 签名 | 说明 |
|---|---|---|
| `capabilities` | `@property -> CommCapabilities` | 能力声明 |
| `is_connected` / `is_mock` / `is_link_alive` | `@property -> bool` | 连接 / 仿真 / 链路活跃（20Hz 状态未超时） |
| `latest_status` | `@property -> Optional[HostStatus]` | 最近一帧状态快照 |
| `list_serial_ports` | `@staticmethod -> List[Tuple[str, str]]` | `[(端口, 描述)]`，枚举失败返回 `[]` |
| `connect` | `connect(port: str, baudrate: int = 115200, timeout: float = 0.05) -> bool` | 抽象方法 |
| `connect_mock` | `connect_mock() -> bool` | 默认返回 `False` |
| `disconnect` | `disconnect() -> None` | 可重复调用 |
| `send_move` | `send_move(task_id: int, x_mm: float, y_mm: float, timeout_ms: int = 10000, wait_ack: bool = True) -> bool` | 抽象方法 |
| `send_permit` | `send_permit(task_id: int = 0, wait_ack: bool = True) -> bool` | 抓取许可 |
| `send_estop` | `send_estop(wait_ack: bool = False) -> bool` | 急停 |
| `send_clear` | `send_clear(wait_ack: bool = True) -> bool` | 清报警/复位 |
| `send_cancel` | `send_cancel(task_id: int = 0, wait_ack: bool = True) -> bool` | 取消在途任务 |
| `send_grip_open` / `send_grip_close` | `(wait_ack: bool = True) -> bool` | 夹爪 |
| `execute_sorting_task` | `(task_id, target_x_mm, target_y_mm, timeout_s=15.0, progress_callback=None) -> SortingTaskResult` | 抽象方法 |
| 回调列表 | `on_status_callbacks`、`on_alarm_callbacks`、`on_task_done_callbacks`、`on_connection_callbacks` | 由 `MessegeCenter/router.py` 桥接 |
| `stats` | `Dict[str, int]` | `tx_frames/rx_frames/tx_bytes/rx_bytes/ack_timeouts/bad_bytes` |

### 1.3 实现 `IntelligentSortingClient`（`communication/client.py`）

构造：`IntelligentSortingClient(port: Optional[str] = None, baudrate: int = 115200)`。构造不连接、不抛异常。

连接与状态：

| 方法 | 签名 | 返回值 / 行为 |
|---|---|---|
| `connect` | `connect(port: Optional[str] = None, baudrate: int = 115200, timeout: float = 0.05) -> bool` | `None`/`"auto"` 触发自动发现；失败返回 `False`，不抛异常 |
| `connect_auto` | `connect_auto(baudrate=115200, port=None, timeout=0.05, fallback_mock=True) -> bool` | 无人值守入口；无端口或连接失败且 `fallback_mock` 时降级 `connect_mock()` 并返回 `True` |
| `connect_mock` | `connect_mock() -> bool` | 启动 `MockSTM32` |
| `disconnect` | `disconnect() -> None` | 停止接收线程、关串口/仿真器 |
| `read_status` | `read_status(timeout: float = 0.1) -> Optional[HostStatus]` | 等待新状态帧 |
| `is_link_alive` | `@property -> bool` | 最近收到状态帧且在超时窗口内 |
| `link_age_s` | `link_age_s() -> float` | 距最近一帧的秒数；从未收到为 `inf` |
| `link_description` | `link_description() -> str` | 一行链路描述 |
| `list_serial_ports` / `discover_ports` / `resolve_serial_port` / `environment_report` | 静态方法 | 端口枚举、候选排序、`(port, source, detail)`、环境摘要 |

指令：

| 方法 | 签名 | 说明 |
|---|---|---|
| `send_cmd` | `send_cmd(flags: int, task_id=0, x_mm=0.0, y_mm=0.0, grip_cmd=GripCmd.HOLD, timeout_ms=0, wait_ack=True, ack_timeout_s=0.5, retries=2, z_cmd=ZCmd.HOLD, tray_cmd=TrayCmd.HOLD, storage_cmd=StorageCmd.HOLD, storage_param=0) -> bool` | 通用下发；每次重试分配新 SEQ；ACK 超时计 `stats["ack_timeouts"]` |
| `send_raw_frame` | `send_raw_frame(frame_bytes: bytes) -> bool` | 仅接受 32 字节；未连接返回 `False` |
| `send_move` | `send_move(task_id: int, x_mm: float, y_mm: float, timeout_ms: int = 10000, wait_ack: bool = True) -> bool` | `FLAGS=MOTION` |
| `send_permit` / `send_estop` / `send_clear` / `send_cancel` | 见 1.2 | — |
| `send_z_up` / `send_z_down` | `(wait_ack: bool = True) -> bool` | Z 轴 |
| `send_tray_shake` / `send_tray_home` | `(wait_ack: bool = True) -> bool` | 托盘 |
| `send_storage_step` | `send_storage_step(ccw: bool = True, wait_ack: bool = True) -> bool` | 储物盘 ±60° |
| `send_storage_slot` | `send_storage_slot(slot: int, wait_ack: bool = True) -> bool` | 槽位 0~5 |
| `send_poll` | `send_poll(wait_ack: bool = False) -> bool` | `FLAGS=0` 空查询 |

任务执行器：

```python
execute_sorting_task_ex(
    task_id: int, target_x_mm: float, target_y_mm: float,
    timeout_s: float = 15.0, permit_delay_s: float = 0.1,
    progress_callback: Optional[Callable[[str, int], None]] = None,
    cancel_token: Optional[Callable[[], bool]] = None,
    permit_callback: Optional[Callable[[], bool]] = None,
) -> SortingTaskResult
```

流程：报警则先 `send_clear()` → `send_move()` → 等 `RES_FLAGS.PICK (0x04)` 或 `RES_STAGE=GRIP(2)` → `permit_callback` 二次确认 → `send_permit()` → 等 `DONE`。异常分流为抓空（`is_grip_fail`）、急停（`is_estop`）、中止（`is_aborted`）、超时。

`SortingTaskResult`（dataclass）：`success: bool`、`task_id: int`、`is_grip_fail: bool`、`is_aborted: bool`、`is_estop: bool`、`error: int`、`error_desc: str`、`stage_desc: str`、`message: str`、`status: Optional[HostStatus]`。

### 1.4 数据契约（`communication/protocol.py`）

下行帧 `<2sBBBHIiiBHBBBB6s`（32B）：

| 偏移 | 字段 | 类型 | 说明 |
|---|---|---|---|
| 0–1 | SOF | `2s` | `0xAA 0x55` |
| 2 | VER | `B` | `0x01` |
| 3 | TYPE | `B` | `0x01` 命令 |
| 4 | FLAGS | `B` | `CmdFlags` |
| 5–6 | SEQ | `H` | 1..65535 循环 |
| 7–10 | TASK_ID | `I` | — |
| 11–14 | X | `i` | 微米 |
| 15–18 | Y | `i` | 微米 |
| 19 | GRIP_CMD | `B` | `GripCmd` |
| 20–21 | TIMEOUT_MS | `H` | — |
| 22 | Z_CMD | `B` | `ZCmd` |
| 23 | TRAY_CMD | `B` | `TrayCmd` |
| 24 | STORAGE_CMD | `B` | `StorageCmd` |
| 25 | STORAGE_PARAM | `B` | 槽位 0~5 |
| 26–31 | RESERVED | `6s` | 0 |

上行帧 `<2sBBBHIiiBBHHBBBBBB1s`（32B）：SOF/VER/TYPE(`0x81`)/FLAGS/SEQ/TASK_ID/X/Y/STATE/GRIPPER/ERROR(2B)/ACK_SEQ(2B)/PROGRESS/RES_FLAGS/RES_STAGE/Z_STATE/TRAY_STATE/STORAGE_SLOT/RESERVED。

枚举：`CmdFlags`（MOTION=0x01、GRIP=0x02、ESTOP=0x04、CLEAR=0x08、CANCEL=0x10、PERMIT=0x20、Z_MOTION=0x40、AUX=0x80）；`ResFlags`（DONE=0x01、OK=0x02、PICK=0x04、ABORT=0x80）；`ResStage`（NONE=0、PICK=1、GRIP=2、TRANSPORT=3、PLACEGO=4、PLACE=5、RETURN=6、ABORT=7）；`ErrorMask`（PROTO=0x0001、PARAM=0x0002、QUEUE/BUSY=0x0004、TIMEOUT=0x0008、NOTREACH=0x0010 等）。

函数：`pack_cmd(cmd: HostCmd) -> bytes`；`unpack_status(data: bytes) -> Optional[HostStatus]`（长度/同步头/版本/类型不符返回 `None`）；`build_move_cmd`、`build_permit_cmd`、`build_estop_cmd`、`build_clear_cmd`、`build_cancel_cmd`、`build_grip_cmd`、`build_z_cmd`、`build_tray_cmd`、`build_storage_cmd`、`build_poll_cmd`；`StreamFramer.feed(data)` 流式切帧。

`HostStatus` 常用派生属性：`cur_x_mm`、`cur_y_mm`、`is_busy`、`is_alarm`、`is_estop`、`is_task_done`、`is_pick_ready`、`is_permit_required`、`is_success`、`is_grip_fail`、`is_aborted`、`error_desc`、`state_desc`、`stage_desc`、`storage_desc`。

## 2. HTTP 接口

无。通讯调试台的 HTTP 路由（`:8090 /api/comm/*`）统一写在 `../webui/INTERFACE.md`。

## 3. 消息 topic

通讯模块自身不发布 topic，由 `MessegeCenter/router.py::attach_communication()` 桥接。

| topic | 负载 | 发布方 | 订阅方 |
|---|---|---|---|
| `comm/status` | `HostStatus` | `MessegeCenter/router.py`（源 `on_status_callbacks`） | 调试台、监控、流程 |
| `sys/log` | 下位机告警文本 | `MessegeCenter/router.py`（源 `on_alarm_callbacks`） | 日志页 |
| `comm/cmd/send` | `HostCmd` | 上层 | `router.py` → `send_cmd(...)` |
| `comm/estop` | — | 上层 | `router.py` → `send_estop()` |
| `comm/clear` | — | 上层 | `router.py` → `send_clear()` |
| `task/permit` | task_id | 上层 | `router.py` → `send_permit(task_id)` |
| `comm/connection` | `(connected, message)` | 由调用方接管 | — |

## 4. 配置文件

无配置文件。环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `STM_PORT` | 空 | 指定串口（如 `/dev/ttyACM0`）；优先级低于显式参数、高于自动扫描 |
| `PERMIT_FALLBACK` | `1` | `0` 关闭「运动到位即发许可」兜底 |
| `PERMIT_ARRIVE_TOL_MM` | `5.0` | 兜底到位容差（mm） |
| `PERMIT_STABLE_S` | `1.0` | 兜底稳定判定时间（s） |
| `PERMIT_MIN_ELAPSED_S` | `0.5` | 兜底最小耗时（s） |

## 5. 命令行

无。通讯页通过 `./is.sh web` 启动的调试台使用。

## 6. 契约外但上层在用的属性

`UI/interfaces.py::SortingClientLike` 额外要求：`latest_status`、`is_link_alive`、`send_storage_slot`、`send_tray_shake`、`send_tray_home`、`execute_sorting_task_ex`、`send_estop`、`send_clear`、`send_cancel`。替换后端时必须一并提供。

## 7. 不一致

- `interfaces.py` 的抽象 `connect(port: str, ...)` 要求必填端口；`IntelligentSortingClient.connect(port: Optional[str] = None, ...)` 允许 `None`/`"auto"` 触发自动发现。
- `interfaces.py` 的 `execute_sorting_task` 只列 `progress_callback`；实现另有 `execute_sorting_task_ex`（多 `permit_delay_s/cancel_token/permit_callback`），上层实际使用 `_ex` 版本。
- `interfaces.py` 文件头把 `on_connection_callbacks` 标为「由调用方自行接管」，`router.py` 确实未桥接该列表。
