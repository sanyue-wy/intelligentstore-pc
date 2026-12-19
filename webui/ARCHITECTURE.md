# webui/ 架构

## 1. 职责

`webui/` 提供统一网页调试台 :8090 的页面、静态资源和四类调试后端（通讯、流程、完整流程、设置）。它负责把浏览器请求转成对 `communication` 客户端、`vision` 服务、`UI` 流程控制器和 `tools/convert_model.py` 的调用，并把结果整理成 JSON。它不实现帧协议、检测算法、分拣状态机或模型转换本身，也不服务比赛执行页 :8088。

## 2. 在系统中的位置

```
浏览器 ──HTTP :8090──▶ tools/vision_tool.py::cmd_web / H
                          │
                          ├─ webui.pages           /comm /flow /run /settings 的 HTML
                          ├─ webui.base            口令 / 静态资源 / JSON 序列化
                          ├─ webui.comm_debug ───▶ communication 客户端 ───▶ STM32
                          ├─ webui.flow_debug ───▶ vision 服务
                          │                     └─▶ UI.planner / UI.controller ───▶ communication
                          ├─ webui.settings ─────▶ tools/convert_model.py 子进程
                          │                     └─▶ tools/convert_config.json、build/ 目录
                          └─ vision 服务（相机 / 检测 / 标定）

浏览器 ──HTTP :8088──▶ UI/run_page.py（比赛执行页）
                          └─ webui.screen.SCREEN_HTML（/screen）
```

依赖方向：`webui` 只依赖标准库和工程内模块；不依赖 Node、npm、CDN 或第三方前端库。`tools/vision_tool.py` 负责路由分发和视觉页，`webui` 负责附加章节的页面与业务逻辑。

## 3. 内部组成

| 文件 | 职责 |
|---|---|
| `__init__.py` | 包说明与版本号 |
| `base.py` | 口令校验、静态文件白名单、MIME 猜测、`nan/inf` 安全 JSON |
| `pages.py` | 通讯 / 流程 / 完整 / 设置四页 HTML 与内联 JS；顶部导航 |
| `comm_debug.py` | 串口枚举、连接、Mock、命令发送、状态快照、收发日志、MOVE 越界拦截 |
| `flow_debug.py` | 单步扫描/规划/执行/抖料/重置；完整流程循环线程 |
| `settings.py` | 远程编译机配置、SSH 公钥、连接探测、模型上传暂存、转换任务与日志 |
| `screen.py` | 比赛大屏只读 HTML（由 :8088 使用） |
| `static/app.css` | 全部页面共用样式 |
| `static/common.js` | `$`、`J`、`post`、`toast`、`poll`、`esc`、`confirm2` 等公共前端函数 |
| `test_webui.py` | 口令、页面、通讯 Mock、流程后端、执行页 HTTP 测试 |
| `test_settings.py` | 上传、任务锁、选项白名单、结论、配置保留、重启恢复测试 |

## 4. 主要流程 / 线程与时序

### 4.1 启动

```
cmd_web(args)
  ├─ _competition_running() 为真且无 --force → 打印提示, exit(2)
  ├─ build_service(args, continuous=True) → 视觉服务启动
  ├─ token = _web_token(args)
  │     IS_WEB_TOKEN > tools/.web_token > 生成 6 位数字并 chmod 600
  ├─ --arm 时创建 communication 客户端并 connect(None)
  ├─ import webui.pages / CommDebug / FlowDebug / SettingsDebug
  │     共享一个 communication 客户端；SettingsDebug() 启动时 _recover()
  ├─ ThreadingHTTPServer((host, port), H)
  └─ serve_forever()
```

`webui` 导入失败只记 warning，视觉页仍可用；此时 `/comm`、`/flow`、`/run`、`/settings` 与对应 API 返回 `404`。

### 4.2 请求

```
do_GET / do_POST
  └─ _guard(fn)
       ├─ 未授权：/ 且 ?t=口令 → 302 种 Cookie；/ → 401 登录页；其它 → 401 JSON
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
- `start_full()`：启动 `FlowFull` 守护线程，最多 `max_items` 件；每轮 `scan()` → 无目标结束 → `exec_one({"strict": True})`；`fatal` 或 `stop` 退出。线程启动时自动刷新自检，并记录 `items/total_done/elapsed_s/state/hint`，供 `/run` 页按比赛执行页布局展示。
- 完整流程与单步共用同一个 `FlowDebug` 实例和同一个通讯客户端。

### 4.5 设置页任务

```
_start_job(kind, argv, staged_file)
  ├─ _require_write()：比赛锁存在 → 409
  ├─ _running_job() 存在 → 409
  ├─ job_id = YYYYmmdd_HHMMSS_<6 hex>
  ├─ Popen(argv, cwd=ROOT, stdout=日志, stderr=STDOUT,
  │         start_new_session=True, env 加 IS_SSH_BATCH=1 / PYTHONUNBUFFERED=1)
  └─ 守护线程 _wait_job()
       退出码 0 → done；3 → gate_failed；其余 → failed
```

取消：先 `killpg(SIGTERM)`，3 秒后仍存活则 `killpg(SIGKILL)`。启动时 `_recover()` 扫描 `convert_jobs/*.json`：PID 已死的 `running` 改为 `failed`；PID 仍活的挂守护线程等结束。

### 4.6 「点哪去哪」

`/api/goto` 用非阻塞锁保证一次只有一个运动；先做 `vision.limits` 越界检查，再 `send_clear()`、`send_move(timeout_ms=10000)`，最多等 9 秒到取件位，停 0.8 秒后 `send_cancel()`，不下潜不夹取。

## 5. 关键设计决策与原因

- **只用标准库**：比赛现场可能断网，页面不能依赖 CDN；`ThreadingHTTPServer`、`json`、`threading` 足够。
- **路由集中在 `vision_tool.py`**：调试台与视觉页共用同一个视觉服务和相机，避免两个进程抢设备；`webui` 只放页面和后端逻辑。
- **上传只进暂存区**：视觉程序按 `vision/models/` 最新 `.pt` 选模型，未转换的模型直接放进去会让比赛走 CPU。
- **转换用子进程**：`convert_model.main()` 会 `sys.exit`，不能放在网页进程里；子进程还带 `IS_SSH_BATCH=1`，无 TTY 时不会卡在密码输入。
- **默认口令**：调试台能移动机械臂、改标定；口令首次生成并保存，浏览器 Cookie 记住 30 天。
- **比赛锁优先**：比赛程序写 `/tmp/is_competition.lock` 后，调试台默认拒绝启动；设置页写操作一律 409，避免比赛中改配置。
- **`nan/inf` 转 `null`**：`link_age_s` 在未收到状态帧时是 `inf`，直接输出会让浏览器 `JSON.parse` 报错。

## 6. 不变量与禁区

- 不得修改 `MessegeCenter`、`moniter` 的目录拼写。
- 不得把上传文件直接写入 `vision/models/`；只能进 `tools/build/incoming/`。
- 不得在网页进程内直接调用 `convert_model.main()`。
- 设置页所有写操作必须先过 `_require_write()`；比赛锁存在时返回 409。
- 不得移除 `base.json_bytes()` 的 `nan/inf` 处理。
- 不得引入 Node、npm、CDN、前端框架或新的 Python 依赖。
- 不得改变 :8090 的路由路径、请求字段和响应字段；改动必须同步本目录 `INTERFACE.md`。
- 不得把 :8088 的比赛执行页路由写进本模块文档或实现。
- `--force` 只影响启动检查，不得绕过设置页写锁。

## 7. 失败模式与处理

| 现象 | 原因 | 处理 |
|---|---|---|
| 页面打不开，日志提示比赛程序运行 | `/tmp/is_competition.lock` 的 PID 存活 | `./is.sh race off` 或 `./is.sh stop`；确需并存加 `--force` |
| 打开后一直停在口令页 | 口令错误或 Cookie 丢失 | 看启动日志或 `cat tools/.web_token`；可 `IS_WEB_TOKEN=xxxx ./is.sh web` |
| `/comm`、`/flow`、`/settings` 404 | `webui` 导入失败 | 看启动日志 `调试台附加章节不可用` 的异常 |
| 通讯页显示「通讯客户端不可用」 | `create_comm_client()` 失败 | 检查 `communication` 依赖与串口权限 |
| 流程执行自动变 Mock | 下位机未连接 | 先在通讯页连接真机 |
| 上传返回 400 | 非 `.pt`、文件头不是 zip/pickle、上传中断 | 换有效 `.pt` 重传 |
| 上传返回 507 | 暂存盘剩余不足 3 倍文件大小 | 清理 `tools/build/incoming/` 或换盘 |
| 转换任务启动即失败 | 已有任务、参数非法、脚本异常 | 看 `/api/settings/convert/state` 的 `conclusion.lines` |
| 探测连接失败 | 公钥未加到编译机 | 按 `/api/settings/remote/key` 返回的命令安装公钥 |
| 调试台重启后任务变 failed | 原进程已死，拿不到退出码 | 重新发起转换 |

## 8. 已知限制与遗留问题

- `webui.base.token_ok()` 与 `vision_tool._authed()` 重复，前者未用于生产路由。
- `webui/__init__.py`、`pages.py` 的文档串仍写「三节/四节」，未包含设置页。
- `SettingsDebug` 的比赛锁路径是常量，不读 `IS_COMPETITION_LOCK`。
- `/screen` 只在 :8088；:8090 只能看 `/screen.png` 快照。
- 上传按单个 HTTP 请求读取，1 GB 文件会占用一个请求线程直到传完。
- 转换日志解析最多读 2 MB，单次增量最多 256 KB。
- 页面没有独立的 CSRF token，依赖口令 Cookie 的 `SameSite=Strict`。
