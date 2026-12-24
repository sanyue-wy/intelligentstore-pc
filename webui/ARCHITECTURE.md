# webui/ 架构

## 1. 职责

`webui/` 提供统一网页调试台 :8090 的页面、静态资源和三类调试后端（通讯、流程、完整流程）。它负责把浏览器请求转成对 `communication` 客户端、`vision` 服务和 `UI` 流程控制器的调用，并把结果整理成 JSON。它不实现帧协议、检测算法、分拣状态机或模型转换本身（模型管理已下沉至 `tools/model_cli.py` 与 `tools/AI_MODEL_WORKFLOW.md`），也不服务比赛执行页 :8088。

## 2. 在系统中的位置

```
浏览器 ──HTTP :8090──▶ tools/vision_tool.py::cmd_web / H
                          │
                          ├─ webui.pages           /comm /flow /run 的 HTML
                          ├─ webui.base            静态资源 / JSON 序列化
                          ├─ webui.comm_debug ───▶ communication 客户端 ───▶ STM32
                          ├─ webui.flow_debug ───▶ vision 服务
                          │                     └─▶ UI.planner / UI.controller ───▶ communication
                          └─ vision 服务（相机 / 检测 / 标定）

浏览器 ──HTTP :8088──▶ UI/run_page.py（比赛执行页）
                          └─ webui.screen.SCREEN_HTML（/screen）
```

依赖方向：`webui` 只依赖标准库和工程内模块；不依赖 Node、npm、CDN 或第三方前端库。`tools/vision_tool.py` 负责路由分发和视觉页，`webui` 负责附加章节的页面与业务逻辑。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `__init__.py` | 包说明与版本号 |
| `base.py` | 静态文件白名单、MIME 猜测、`nan/inf` 安全 JSON |
| `pages.py` | 通讯 / 流程 / 完整三页 HTML 与内联 JS；顶部导航 |
| `comm_debug.py` | 串口枚举、连接、Mock、命令发送、状态快照、收发日志、MOVE 越界拦截 |
| `flow_debug.py` | 单步扫描/规划/执行/抖料/重置；完整流程循环线程 |
| `screen.py` | 比赛大屏只读 HTML（:8088 / :8090 的 `/screen`）+ 物理屏状态读取、预览图片解析与 PNG 渲染缓存 |
| `static/app.css` | 全部页面共用样式 |
| `static/common.js` | `$`、`J`、`post`、`toast`、`poll`、`esc`、`confirm2` 等公共前端函数 |
| `test_webui.py` | 静态资源、页面、通讯 Mock、流程后端、执行页 HTTP 测试 |
| `test_debug_http.py` | :8090 无口令访问、跨站 POST 403、JSON 体积与格式校验测试 |

## 4. 主要流程 / 线程与时序

### 4.1 启动

```
cmd_web(args)
  ├─ _competition_running() 为真且无 --force → 打印提示, exit(2)
  ├─ build_service(args, continuous=True) → 视觉服务启动
  ├─ --arm 时创建 communication 客户端并 connect(None)
  ├─ import webui.pages / CommDebug / FlowDebug
  │     共享一个 communication 客户端
  ├─ ThreadingHTTPServer((host, port), H)
  └─ serve_forever()
```

`webui` 导入失败只记 warning，视觉页仍可用；此时 `/comm`、`/flow`、`/run` 与对应 API 返回 `404`。

### 4.2 请求

```
do_GET / do_POST
  └─ _guard(fn)
       ├─ POST 同源检查：Sec-Fetch-Site: cross-site 或 Origin host 不匹配 → 403 JSON
       ├─ fn()：按路径分发
       ├─ ValueError/KeyError/TypeError → 400
       └─ 其它异常 → 500
```

`_json()` 调用 `webui.base.json_bytes()`，把 `nan/inf` 转 `null`，避免浏览器 `JSON.parse` 失败。

### 4.3 通讯页轮询

页面每 700 ms 调 `/api/comm/state`。`CommDebug.snapshot()` 读取 `client.latest_status`，组装状态字段，并返回日志上限 400 条。`on_raw_tx_callbacks` / `on_raw_rx_callbacks` 把原始帧转十六进制写入日志，日志上限 400 条。

### 4.4 流程单步与完整流程

- `scan()`：调视觉服务扫描，保存 `targets`。
- `plan()`：`SorterPlanner.pick_next()` 选件，`assess()` 给原因，`slots_summary()` 给盒位。
- `exec_one()`：未连接时自动 `connect_mock()`；取 `x_mm/y_mm` 或像素换算，`CompetitionController.sort_one()` 执行一件。
- `start_full()`：续跑语义（保留 `planner`、`items`、`total_done`、`elapsed_s`、`slot_images` 与 `screen_image_path`），持有 `_start_lock` 串行检查 `running()` 与启动 `FlowFull` 守护线程，最多再分 `max_items` 件；每轮 `scan()` → 无目标结束 → `exec_one({"strict": True})`；`fatal` 或 `stop` 退出。线程启动时自动刷新自检，并记录 `items/total_done/elapsed_s/state/hint`。
- `restart_full()` 线程安全约束：通过非阻塞 `_restart_lock` 防重入，在锁外 `join` 等待旧 `FlowFull` 线程退出（上限 `min(controller_timeout + 2.0, 15.0)` 秒，超时未退出直接报错且不清状态）；确认旧线程退出后获取 `_start_lock`，在 `_lock` 内清零本轮缓存（不断开 `client`/`svc`、`run_id += 1`），再调用 `_start_full_locked()` 启动新线程，保证任何时刻最多只有一个分拣线程。
- 完整流程与单步共用同一个 `FlowDebug` 实例和同一个通讯客户端；`allow_mock=False`（`--arm` 且 `OFFICIAL_NO_MOCK=True`）时 `_ensure_client()` 禁止退回 `MockSTM32`。

### 4.5 「点哪去哪」

`/api/goto` 用非阻塞锁保证一次只有一个运动；先做 `vision.limits` 越界检查，再 `send_clear()`、`send_move(timeout_ms=10000)`，最多等 9 秒到取件位，停 0.8 秒后 `send_cancel()`，不下潜不夹取。

## 5. 关键设计决策与原因

- **只用标准库**：比赛现场可能断网，页面不能依赖 CDN；`ThreadingHTTPServer`、`json`、`threading` 足够。
- **路由集中在 `vision_tool.py`**：调试台与视觉页共用同一个视觉服务和相机，避免两个进程抢设备；`webui` 只放页面和后端逻辑。
- **无口令 + 同源防护**：:8090 仅限可信调试网络，已移除口令登录；所有 POST 请求在 `_guard()` 统一校验 `Origin` / `Sec-Fetch-Site`，防止跨站指令。
- **模型管理下沉 CLI**：转换、候选导入、审批、验证、上线与回滚统一走 `tools/model_cli.py`，操作流程见 `tools/AI_MODEL_WORKFLOW.md`。
- **比赛锁优先**：比赛程序写 `/tmp/is_competition.lock` 后，调试台默认拒绝启动；模型写操作由底层 `tools/model_candidates.py` 强制拒绝。
- **`nan/inf` 转 `null`**：`link_age_s` 在未收到状态帧时是 `inf`，直接输出会让浏览器 `JSON.parse` 报错。

## 6. 不变量与禁区

- 不得移除 `_guard()` 的 POST 同源检查与 `MAX_JSON_BODY` 体积上限。
- 不得移除 `base.json_bytes()` 的 `nan/inf` 处理。
- 不得引入 Node、npm、CDN、前端框架或新的 Python 依赖。
- 不得改变 :8090 的路由路径、请求字段和响应字段；改动必须同步本目录 `INTERFACE.md`。
- 不得把 :8088 的比赛执行页路由写进本模块文档或实现。
- `--force` 只影响启动检查，不得绕过底层比赛锁。

## 7. 失败模式与处理

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面打不开，日志提示比赛程序运行 | `/tmp/is_competition.lock` 的 PID 存活 | `./is.sh race off` 或 `./is.sh stop`；确需并存加 `--force` |
| `/comm`、`/flow`、`/run` 404 | `webui` 导入失败 | 看启动日志 `调试台附加章节不可用` 的异常 |
| 通讯页显示「通讯客户端不可用」 | `create_comm_client()` 失败 | 检查 `communication` 依赖与串口权限 |
| 流程执行自动变 Mock | 下位机未连接 | 先在通讯页连接真机 |
| POST 返回 403 | 触发跨站同源保护 | 从调试台原页面发起请求 |

## 8. 已知限制与遗留问题

- 原 `:8090` 口令登录、`webui.base.token_ok()` 及旧设置页后端 `SettingsDebug` 已移除；`webui/settings.py::ModelSwitch` 仅只读列出板上已转换 `.bin` 模型，切换委托 `model_candidates.rollback()`（无热重载，需同时重启比赛程序与调试台）；其余模型流程使用 `tools/model_cli.py`。
- `/screen` 在 :8088 与 :8090 均提供；:8090 顶栏「大屏预览」指向 `/screen`（每 1.2s 刷新），`/screen.png` 为单张快照。
- POST 请求依赖 `_guard()` 中的 `Origin` / `Sec-Fetch-Site` 同源校验防护跨站请求，未另设 CSRF token。
