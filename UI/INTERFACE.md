# UI/ 接口契约

比赛流程（待机 → 一键启动 → 扫描/选件/分盒/抓放/大屏 → 完成）与比赛执行页 `:8088`。契约源文件 `UI/interfaces.py`；执行页路由在 `UI/run_page.py`。`webui/` 的 `:8090` 路由不在本文件。

## 1. 对外类 / 函数

### 1.1 常量与数据类（`UI/interfaces.py`）

| 名称 | 定义 | 说明 |
|---|---|---|
| `NUM_SLOTS` | `6` | 储物盒数量 |
| `RULE_IDLE_LIMIT_S` | `15.0` | 赛规：无动作/无显示超时（秒） |
| `SortResult` | dataclass | 单件结果 |

`SortResult` 字段：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `success` | `bool` | 必填 | 是否成功 |
| `grip_fail` | `bool` | `False` | 抓空，换一件或重扫 |
| `fatal` | `bool` | `False` | 急停等不可继续，结束本轮 |
| `message` | `str` | `""` | 说明 |
| `elapsed_s` | `float` | `0.0` | 本件耗时（秒） |
| `slot_fail` | `bool` | `False` | 储物盘转位未确认，本件未抓；不计入该位置失败次数 |

### 1.2 对通讯模块的结构化依赖 `SortingClientLike`（`Protocol`）

| 方法 | 签名 |
|---|---|
| `connect` | `connect(port: Optional[str] = None, baudrate: int = 115200) -> bool` |
| `connect_mock` | `connect_mock() -> bool` |
| `disconnect` | `disconnect() -> None` |
| `send_clear` | `send_clear(wait_ack: bool = True) -> bool` |
| `send_storage_slot` | `send_storage_slot(slot: int, wait_ack: bool = True) -> bool` |
| `send_tray_shake` | `send_tray_shake(wait_ack: bool = True) -> bool` |
| `send_tray_home` | `send_tray_home(wait_ack: bool = True) -> bool` |
| `execute_sorting_task_ex` | `execute_sorting_task_ex(task_id: int, target_x_mm: float, target_y_mm: float, timeout_s: float = 15.0, permit_delay_s: float = 0.1, **kwargs)` |

### 1.3 抽象基类（`UI/interfaces.py`）

| 类 | 成员 | 签名 | 说明 |
|---|---|---|---|
| `PlannerBase` | `max_slots` | `int = NUM_SLOTS` | 盒数 |
| | `slot_for` | `slot_for(target: VisionTarget) -> int` | 返回槽位 `0~5`，同一 `category` 整轮恒定；抽象 |
| | `pick_next` | `pick_next(targets: List[VisionTarget], skip: Optional[List[Tuple[float, float]]] = None) -> Optional[VisionTarget]` | 抽象 |
| | `mark_done` | `mark_done(target: VisionTarget) -> None` | 成功一件后统计 |
| `ControllerBase` | `last_motion` | `float = 0.0` | 最近动作时间戳，看门狗读取 |
| | `sort_one` | `sort_one(x_mm: float, y_mm: float, slot: int, on_stage=None) -> SortResult` | 阻塞到结束，须 `< 15s`；抽象 |
| | `shake_tray` | `shake_tray(settle_s: float = 0.8) -> None` | 抖料，可选 |
| `ScreenBase` | `update_status` | `update_status(seq, name, total, image_path: str = "", stage: str = "分拣中") -> None` | 非阻塞；抽象 |
| | `reset` | `reset() -> None` | 回待机画面；抽象 |
| | `hold` | `hold(seconds: float = 5.0) -> None` | 保持画面 |
| | `close` | `close() -> None` | 释放资源 |

### 1.4 实现类

#### `SorterPlanner(PlannerBase)`（`UI/planner.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `__init__(max_slots: int = 6, preset: Optional[Dict[str, int]] = None)` | `preset` 为 `category -> 槽位` |
| 属性 | `box_capacity = 4`、`commit_conf = 0.45`、`overlap_iou = 0.15`、`warnings: List[str]` | 容量/置信度/重叠阈值/告警 |
| `key_of` | `@staticmethod key_of(target) -> str` | `target.category` 或 `f"{shape}|{color}|{info}"` |
| `slot_for` | `slot_for(target) -> int` | 首次出现分配空盒并永久记住；第 7 类并入最相近盒并告警 |
| `slot_count` | `slot_count(slot: int) -> int` | 该盒已计件数 |
| `mark_done` | `mark_done(target) -> None` | 计数 +1；某盒第 5 件告警一次 |
| `slots_summary` | `slots_summary() -> Dict[str, dict]` | 键 `"1".."6"`，值 `{"label": str, "count": int}` |
| `assess` | `assess(target, targets: List) -> Optional[str]` | `None` 可抓；否则返回原因（置信度低 / 重叠 IoU） |
| `pick_next` | `pick_next(targets: List, skip: Optional[List[tuple]] = None, skip_radius_px: float = 15.0, blocked: Optional[List[tuple]] = None, blocked_radius_px: float = 25.0)` | 打分选件；全被 `blocked` 时返回 `None` |
| `display_name` | `display_name(target) -> str`（模块函数） | 优先 `label`，否则颜色+形状拼接，绝不为空 |

线程安全：内部 `threading.RLock`；执行页 web 线程读 `slots_summary()`，主线程写。

#### `CompetitionController(ControllerBase)`（`UI/controller.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `__init__(client, timeout_s: float = None)` | `timeout_s` 缺省读 `SORT_TIMEOUT_S`，默认 `12.0` |
| `sort_one` | `sort_one(x_mm: float, y_mm: float, slot: int, on_stage=None) -> SortResult` | 先 `send_storage_slot(slot % 6)`，无 ACK 补发一次；仍失败返回 `slot_fail=True` 且不抓取。再 `execute_sorting_task_ex(..., timeout_s=self.timeout_s, permit_delay_s=0.0, progress_callback=progress, cancel_token=lambda: self.cancel_flag)` |
| `shake_tray` | `shake_tray(settle_s: float = 0.8) -> None` | `send_tray_shake()` → 等 `settle_s` → `send_tray_home()` → 等 `0.3s` |
| 属性 | `last_motion: float`、`cancel_flag: bool` | 动作时间戳 / 取消标志 |

`on_stage(res_stage)` 在 `client.latest_status.res_stage` 变化时回调（1 去取件 2 抓取 3 运输 4 去放置位 5 放置 6 返回）。异常只记日志。

#### `GridModel` 与 `render_grid`（`UI/screen_grid.py`，纯 Python + PIL，不依赖 `cv2`/`numpy`）

- `STATE_TEXT = {"standby": "待机", "running": "运行中", "finished": "已完成", "error": "异常"}`。
- `GridModel`（线程安全，不保存 `slots`，每次由调用方传入 `planner.slots_summary()` 作为唯一真值）：
  - `reset(state="standby") -> None`：`run_id += 1`，清空 `slot_images` / `active_slot` / `total_done` / `state_text`，`ver += 1`。
  - `record_success(slot: int, image_path: str) -> None`：仅接受 `1..6` 的整数 `slot`（越界忽略不抛），更新 `slot_images[slot] = (path, ver)`、`active_slot = slot`，`ver += 1`。
  - `set_state(state: str) -> None`：更新 `state`、清空 `state_text`，`ver += 1`。
  - `set_state_text(text: Optional[str]) -> None`：设置/清空表头徽标覆盖文字；值变化时 `ver += 1`。
  - `set_total(n: int) -> None`：更新 `total_done`，`ver += 1`。
  - `snapshot(slots: dict) -> dict`：返回 `{run_id, total_done, state, state_text, slots, slot_images{str: ver}, active_slot}`；`state != "running"` 时 `active_slot` 固定输出 `None`。
  - `ver -> int`、`image_path(slot: int) -> str`、`image_paths() -> Dict[int, str]`。
- `render_grid(snap: dict, image_paths: dict, W=800, H=480) -> PIL.Image`：按 `webui/static/app.css` 配色与 `40:58:1fr:52` 行比例渲染 4×7 大屏；物理屏字号 `28/20/26/24→16/34`；缺图/损坏图显示「无图」，不抛异常。旧 `render_screen()` 已标注「已由 render_grid 取代」，仅保留兼容旧调用与单测。

#### `CompetitionUI(ScreenBase)`（`UI/display_ui.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `SCREEN_W` / `SCREEN_H` | `800` / `480` | 大屏分辨率 |
| `__init__` | `__init__(endpoint: str = None, force_local: bool = False, fullscreen: bool = True)` | `endpoint` 缺省读 `X5_SCREEN_ENDPOINT`，默认 `http://127.0.0.1:8756/api/screen`；后两个参数保留但不再使用 |
| `update_status` | `update_status(seq, name, total, image_path: str = "", stage: str = "分拣中") -> None` | 非阻塞推送 |
| `flush` | `flush(timeout: float = 1.0) -> bool` | 等推送完成；赛规要求显示完才继续 |
| `state` | `@property state -> dict` | `seq/name/total/stage/image_path/screen_service_ok` |
| `render` | `render()` | 返回 PIL `Image` |
| `set_image` / `set_image_bytes` | `set_image(path: str) -> None` / `set_image_bytes(data: bytes) -> None` | 设置图片 |
| `reset` | `reset(stage: str = "待机") -> None` | 回待机 |
| `close` | `close() -> None` | 关闭客户端 |
| `hold` | `hold(seconds: float = 5.0) -> None` | `time.sleep` |

`CompetitionUI` 新增：

- `self.grid: GridModel` 与 `self.last_frame_png: Optional[bytes]`、`FRAME_FILE = "/tmp/is_screen_frame.png"`。
- `show_grid(slots: dict, stage_text: Optional[str] = None) -> None`：`stage_text` 若非 `None` 调 `grid.set_state_text(stage_text)`（保证 `render()`/`screen_png()` 重画文字一致）；渲染 4×7 PNG 存 `last_frame_png`、原子写 `FRAME_FILE`（权限 `0644`），并调 `client.show_frame(...)` 推送。
- `state` 属性增加 `"grid"`（当前 snapshot）与 `"grid_ver"`（`self.grid.ver`）。
- `render()`：当 `self.grid.ver > 0` 时返回 `render_grid(...)`；否则保持旧 `render_screen(...)` 兼容只用 `update_status()` 的旧调用与单测。

模块函数 `render_screen(...)` 已由 `render_grid` 取代，保留供旧调用与旧单测兼容。

#### `StartTrigger`（`UI/start_trigger.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `__init__(sources: Optional[str] = None)` | 缺省读 `START_SOURCES`，默认 `"web,key,gpio,enter"` |
| `start` | `start() -> None` | 启动后台监听线程，只调用一次 |
| `arm` | `arm() -> None` | 进入待机，清空旧事件 |
| `fire` | `fire(source: str) -> bool` | 仅 `_armed` 且距 `arm()` ≥ `0.3s` 时生效，且只触发一次 |
| `wait` | `wait(stop: Optional[threading.Event] = None, timeout: Optional[float] = None) -> bool` | 阻塞到触发；`auto` 源先等 `START_DELAY_S`（默认 `1.0`） |
| `describe` | `describe() -> str` | 中文来源描述 |
| `has_physical` | `has_physical() -> bool` | 有 USB 键设备或 GPIO 初始化成功 |
| 属性 | `fired_by: str`、`status: dict`、`key_devices: List[str]`、`gpio_pin: Optional[int]` | 状态 |

GPIO 消抖 `50ms`，轮询 `0.01s`；`START_KEY_CODES` 为空表示任意键。

#### `ScreenClient`（`UI/remote_screen_client.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `DEFAULT_ENDPOINT` | 环境变量 `X5_SCREEN_ENDPOINT`，默认 `http://127.0.0.1:8756/api/screen` | 模块常量 |
| `__init__` | `__init__(endpoint: str = DEFAULT_ENDPOINT, timeout: float = 2.0, quiet: bool = True)` | 启动后台线程 |
| `show` | `show(seq, name: str, total: int, image_path: str = "", stage: str = "分拣中", color: str = "") -> None` | 非阻塞，队列容量 8，只保留最新 |
| `show_image_bytes` | `show_image_bytes(seq, name: str, total: int, data: bytes, stage: str = "分拣中") -> None` | 图片以 base64 推送 |
| `show_frame` | `show_frame(png: bytes, seq=0, name: str = "", total: int = 0, stage: str = "分拣中") -> None` | 入队 `{"cmd":"frame","frame":base64(png),"seq","name","total","stage"}`；队列满时丢最旧只留最新；`show()` 不变 |
| `flush` | `flush(timeout: float = 1.0) -> bool` | 等队列清空 |
| `available` | `available() -> bool` | 最近 10s 内有成功推送 |
| `close` | `close(timeout: float = 1.5) -> None` | 发完队列后停线程 |

线程安全：内部 `queue.Queue(maxsize=8)` + 后台线程；不向调用方抛异常。

#### `RunReport`（`UI/run_report.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `RUNS_DIR` | `IS_RUNS_DIR` 或 `records/runs` | 模块常量 |
| `KEEP_RUNS` | `IS_RUNS_KEEP`，默认 `30` | 模块常量 |
| `__init__` | `__init__(base: str = RUNS_DIR, model: str = "")` | 目录 `base/<YYYYmmdd_HHMMSS>` |
| `items` | `@property items -> List[dict]` | 已记录件 |
| `event` | `event(msg: str, level: str = "info") -> None` | 写事件 |
| `warn_once` | `warn_once(msg: str) -> None` | 去重告警 |
| `item` | `item(**kw) -> dict` | 记录一件，复制截图 |
| `save_scan_image` | `save_scan_image(ann, idx: int, raw=None, targets=None) -> str` | 保存原图/标注图 |
| `color_conflict_report` | `color_conflict_report() -> Dict[str, Any]` | 颜色冲突双口径 |
| `core_of` | `@staticmethod core_of(category) -> str` | 取 `形状|颜色|` |
| `category_core_counts` | `category_core_counts() -> Dict[str, int]` | 按类核心聚合 |
| `finish` | `finish(result: str, total_done: int, slots: Optional[dict] = None) -> None` | 收尾汇总 |
| `save` | `save() -> None` | 写 `report.json` |
| `list_runs` | `list_runs(base: str = RUNS_DIR) -> List[dict]`（模块函数） | 返回 `id/start/result/total_done/elapsed_s/warnings` |

`_prune` 保留最近 `KEEP_RUNS` 个目录。

#### `CompetitionApp`（`UI/run_competition.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `state` | `str` | `checking` / `standby` / `running` / `finished` / `error` / `restarting` |
| `event` | `event(msg, level="info", log_it=True) -> None` | 写执行页事件（保留 300 条） |
| `state_dict` | `state_dict() -> dict` | 执行页 `/api/state` 数据源 |
| `frame_jpeg` | `frame_jpeg() -> Optional[bytes]` | 最近识别画面 JPEG（质量 70） |
| `screen_png` | `screen_png() -> Optional[bytes]` | 大屏渲染 PNG |
| `request` | `request(action: str) -> Tuple[bool, str]` | `start` / `stop` / `estop` / `restart` / `precheck` |
| `refresh_precheck` | `refresh_precheck() -> List[dict]` | 重跑自检 |
| `boot` | `boot() -> bool` | 连接/相机/预热/写锁 |
| `run` | `run() -> int` | 待机循环，返回退出码 |
| `run_round` | `run_round() -> str` | 跑一轮，返回结果文本 |
| `shutdown` | `shutdown() -> None` | 关执行页/大屏/相机/串口 |

常量：`EXIT_RESTART = 75`、`LOCK_FILE = "/tmp/is_competition.lock"`、`SPOT_RADIUS_PX = 25.0`、`MAX_FAILS_BEFORE_SHAKE = 3`。

#### `RunPage`（`UI/run_page.py`）

| 成员 | 签名 | 说明 |
|---|---|---|
| `__init__` | `__init__(app, port: int = 8088, host: str = "0.0.0.0")` | `app` 需提供 `state_dict/frame_jpeg/screen_png/request` |
| `start` | `start() -> bool` | 端口占用返回 `False`，比赛流程继续 |
| `stop` | `stop() -> None` | 关服务 |

### 1.5 自检函数（`UI/precheck.py`）

| 函数 | 签名 | 说明 |
|---|---|---|
| `run_precheck` | `run_precheck(vision=None, client=None, ui=None, trigger=None) -> List[dict]` | 每项 `{"name","ok","detail","level"}`，`level` 为 `ok/warn/error` |
| `summarize` | `summarize(items: List[dict]) -> str` | 中文总结 |

检查项与阈值：相机 `connected` 且 `fps > 0`；BPU 后端为 `bpu`（否则 `warn`）；标定 `calibrated` 且 `reproj_error_mm <= 2.0`；下位机已连接且非仿真、无报警/急停；大屏 `ui.client.available()`；启动键 `trigger.has_physical()`（否则 `warn`）；磁盘剩余 `> 500` MB（否则 `warn`）。

## 2. HTTP 接口

执行页 `http://<X5_IP>:8088`，`ThreadingHTTPServer`，无鉴权。端口由 `IS_RUN_PAGE_PORT` 控制（`0` 关闭）。

### 2.1 GET

| 方法 | 路径 | 响应 | 错误 |
|---|---|---|---|
| GET | `/` | `text/html; charset=utf-8`，执行页 | — |
| GET | `/api/state` | `application/json`，字段见 2.3 | — |
| GET | `/frame.jpg` | `image/jpeg`，最近识别画面 | 无图 `404` |
| GET | `/screen.png` | `image/png`，大屏渲染 | 渲染失败 `404` |
| GET | `/screen` | `text/html`，全屏只读大屏页（`webui.screen.SCREEN_HTML`，每 1.2s 刷新 `/screen.png`） | — |
| GET | `/static/<name>` | 静态文件，MIME 由 `webui.base.guess_type` 推断 | 不存在 `404` |
| GET | 其它 | — | `404` |

所有响应带 `Cache-Control: no-store`。

### 2.2 POST

| 方法 | 路径 | 请求体 | 响应 |
|---|---|---|---|
| POST | `/api/<action>` | 无（路径即动作） | `{"ok": bool, "msg": str}`，HTTP 200 |
| POST | 非 `/api/` | — | `404` |

`<action>` 语义：

| action | 前置 | 成功响应 | 失败响应 |
|---|---|---|---|
| `start` | `state` 为 `standby` 或 `finished` | `{"ok": true, "msg": "已开始"}` | `{"ok": false, "msg": "当前状态 <state>, 不能开始"}` 或 `"未就绪, 稍后再按"` |
| `stop` | `state == running` | `{"ok": true, "msg": "正在停止 (当前动作结束后)"}` | `{"ok": false, "msg": "不在运行中"}` |
| `estop` | 无 | `{"ok": true, "msg": "已急停。排除问题后点「一键重启」"}` | `{"ok": false, "msg": "急停发送失败: <e>"}` |
| `restart` | 无 | `{"ok": true, "msg": "程序重启中, 约 10 秒后回到待机"}` | — |
| `precheck` | 无 | `{"ok": true, "msg": "自检刷新中"}` | — |
| 其它 | — | — | `{"ok": false, "msg": "未知操作 <action>"}` |

`request()` 抛异常时返回 `{"ok": false, "msg": "<异常文本>"}`，仍为 HTTP 200。

### 2.3 `/api/state` 响应字段

| 字段 | 类型 | 说明 |
|---|---|---|
| `state` | `str` | `checking/standby/running/finished/error/restarting` |
| `hint` | `str` | 状态提示 |
| `elapsed_s` | `float` | 本轮耗时，1 位小数 |
| `total_done` | `int` | 成功件数 |
| `items` | `list` | 最近 40 件：`seq,label,category,conf,slot,u,v,x_mm,y_mm,elapsed_s,scan,result,shot,t`；`slot` 为 `1~6`；`result` 为 `ok/grip_fail/fail/estop` |
| `events` | `list` | 最近 80 条：`{t, level, msg}` |
| `precheck` | `list` | `{name, ok, detail, level}` |
| `precheck_ok` | `bool` | 无 `error` 项 |
| `precheck_summary` | `str` | 中文总结 |
| `slots` | `dict` | `{"1".."6": {"label": str, "count": int}}` |
| `warnings` | `list[str]` | 规划告警 |
| `screen_seq` | `str` | `"seq|stage|name|grid_ver"` |
| `scan_n` | `int` | 已扫描次数 |
| `start_sources` | `str` | 启动来源描述 |

## 3. 消息 topic

无。原 `RunReport` 旁路发布已随消息中心与赛规账本一并移除。

UI 不订阅任何 topic；视觉与通讯由直接函数调用使用，不经总线。

## 4. 配置文件

无配置文件。全部通过环境变量。

| 变量 | 默认 | 说明 |
|---|---|---|
| `IS_VISION_BACKEND` | `yolo` | 视觉后端 |
| `STM_PORT` | 空 | 串口；空则自动发现 |
| `ALLOW_MOCK` | 空 | `1` 时串口打不开改用仿真下位机（仅联调） |
| `USE_SYNTHETIC_CAM` | `0` | `1` 用仿真相机（仅联调） |
| `SCAN_FRAMES` | `0` | 每次扫描融合帧数；`0` 用视觉配置 |
| `EXPECTED_TOTAL` | `0` | 已知总数，达到即结束 |
| `START_SOURCES` | `web,key,gpio,enter` | 启动来源，逗号分隔；`auto` 不等待 |
| `START_KEY_DEVICE` | 空 | 指定 `/dev/input/eventX` |
| `START_KEY_CODES` | 空 | 只认这些键码；空=任意键 |
| `START_GPIO_PIN` | 空 | GPIO 启动键 BOARD 编号（如 `37`） |
| `START_DELAY_S` | `1.0` | `auto` 源等待秒数 |
| `COMMIT_CONF` | `0.45` | 低于此置信度先抖料重扫 |
| `MAX_UNCERTAIN_RETRY` | `2` | 不确定时最多重扫次数 |
| `PREFETCH_STAGE` | `0` | 提前扫描阶段（`4/5`），`0` 关闭 |
| `IDLE_GUARD_S` | `9.0` | 动作看门狗阈值 |
| `MAX_EMPTY_SHAKES` | `2` | 空盘抖料次数上限 |
| `MAX_FAILS_PER_SPOT` | `3` | 同一位置失败几次后跳过 |
| `MAX_BLOCKED_SHAKES` | `2` | 只剩被跳过件时抖料次数上限 |
| `MAX_CONSEC_FAILS` | `8` | 连续失败几次结束本轮 |
| `MAX_ROUND_FAILS` | `20` | 累计失败几次结束本轮 |
| `SORT_TIMEOUT_S` | `12.0` | 单件超时（秒） |
| `FINAL_HOLD_S` | `3` | 一轮结束后保持大屏秒数 |
| `ONESHOT` | `0` | `1` 跑完一轮退出 |
| `IS_RUN_PAGE_PORT` | `8088` | 执行页端口；`0` 关闭 |
| `X5_SCREEN_ENDPOINT` | `http://127.0.0.1:8756/api/screen` | 大屏服务地址 |
| `SORT_SHOT_DIR` | `/tmp/sort_shots` | 每件截图目录 |
| `IS_RUNS_DIR` | `records/runs` | 复盘目录 |
| `IS_RUNS_KEEP` | `30` | 保留轮数 |
| `IS_COMPETITION_LOCK` | `/tmp/is_competition.lock` | 比赛锁路径（视觉门禁/调试台读取；UI 固定写 `/tmp/is_competition.lock`） |

非环境变量常量：`MAX_FAILS_BEFORE_SHAKE = 3`、`SPOT_RADIUS_PX = 25.0`、`LOCK_FILE = "/tmp/is_competition.lock"`、`EXIT_RESTART = 75`、`SorterPlanner.box_capacity = 4`、`commit_conf = 0.45`、`overlap_iou = 0.15`、`skip_radius_px = 15.0`、`blocked_radius_px = 25.0`。

## 5. 命令行

| 命令 | 参数 | 退出码 |
|---|---|---|
| `python3 UI/run_competition.py` | 无；读环境变量 | `0` 正常；`75` 请求重启（`start_competition.sh` 据此拉起） |
| `python3 UI/precheck.py` | 无 | `0` 无 `error` 项；`1` 有 `error` 项 |
| `python3 -m UI.display_ui` | 无 | `0`；推送 1~5 号示例后退出 |
| `./start_competition.sh` | 无；透传 `EXPECTED_TOTAL`、`START_*`、`STM_PORT`、`ALLOW_MOCK`、`USE_SYNTHETIC_CAM`、`SCAN_FRAMES`、`IS_*`、`COMMIT_CONF`、`PREFETCH_STAGE`、`IDLE_GUARD_S`、`ONESHOT`、`SORT_TIMEOUT_S`、`MAX_*` | 非零：比赛锁存在且视觉门禁未过 |
| `./is.sh run` | 同 `start_competition.sh` | 同上 |
| `./is.sh precheck` | 无 | 同 `UI/precheck.py` |
| `./is.sh race on\|off` | `on` 开 systemd 自启；`off` 关；无参看状态 | 0 |

## 6. 契约外但上层在用的属性

以下不在 `UI/interfaces.py` 的 `SortingClientLike` 里，但 UI 代码实际调用，替换通讯后端必须提供：

- `client.send_estop()`：`CompetitionApp.request("estop")`。
- `client.latest_status`：`CompetitionController.sort_one` 的 `progress` 读 `res_stage`；`precheck` 读 `is_alarm/is_estop`。
- `client.is_connected` / `client.is_mock` / `client.link_description`：`precheck` 与启动日志。
- `ui.client.endpoint` / `ui.client.available()`：`precheck` 判大屏。
- `planner.warnings`、`planner.slots_summary()`、`planner.commit_conf`：`CompetitionApp.run_round` 直接读写。
- `report.data`、`report.items`：复盘落盘。
- `app.page`、`app.exit_code`、`app.quit`、`app.stop_round`：`shutdown` / `run`。
- `RunPage` 依赖 `webui.base.read_static/guess_type`、`webui.screen.SCREEN_HTML`（跨模块）。

## 7. 不一致

- `ScreenBase.reset(self)` 无参数；`CompetitionUI.reset(self, stage: str = "待机")` 多一个参数。以实现为准。
- `PlannerBase.pick_next(targets, skip=None)` 只有两个参数；`SorterPlanner.pick_next` 另有 `skip_radius_px/blocked/blocked_radius_px`。以实现为准。
- `SortingClientLike` 未声明 `send_estop` 及 `latest_status/is_connected/is_mock/link_description`，但 UI 在用（见第 6 节）。
- `UI/display_ui.py` 模块 docstring 仍写「无大屏服务时回退到本地 Tk 窗口」，类 docstring 与实现写「本地 Tk 兜底已移除」。
- `UI/precheck.py` 模块 docstring 写大屏不可达时「只能本地窗口兜底」，本地窗口实际已移除。
- `CompetitionUI.__init__` 的 `force_local`/`fullscreen` 参数保留但不使用。
- `UI/run_page.py` 模块 docstring 写「开始 / 停止本轮 / 急停 / 一键重启 四个按钮」，页面实际有五个按钮（含「刷新自检」）。
- `start_competition.sh` 在启动前检查比赛锁，而锁文件由 `CompetitionApp.boot()` 写入；上一轮退出后 `LOCK_FILE` 未删除，需靠 `_competition_running()` 校验 pid 是否存活。
- `ScreenClient.show` 有 `color` 参数，`CompetitionUI.update_status` 未传。
- `UI/interfaces.py` 的 `sort_one` 文档写「总时长须 < 15s」，`CompetitionController` 默认超时是 `12.0s`。
