# webui/ 接口契约

`webui/` 是统一网页调试台 :8090 的页面与后端基座。HTTP 路由的实际分发写在 `tools/vision_tool.py::cmd_web` 内嵌的 `H(BaseHTTPRequestHandler)`；本文件是 :8090 全部 HTTP 路由的唯一归属。比赛执行页 :8088 的路由见 `../UI/INTERFACE.md`。

## 1. 对外类 / 函数

### 1.1 `webui.base`

| 函数 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `static_path` | `static_path(name: str)` | `Optional[str]` | 只接受 `webui/static/` 下单层文件名；空名或文件不存在返回 `None` |
| `read_static` | `read_static(name: str)` | `Optional[bytes]` | 读取静态文件；不存在返回 `None` |
| `guess_type` | `guess_type(name: str) -> str` | MIME 字符串 | 内置 `.css/.js/.html/.png/.svg/.ico/.pdf` 表，其余交给 `mimetypes` |
| `json_bytes` | `json_bytes(obj) -> bytes` | UTF-8 JSON | 递归把 `nan/inf` 转 `None`，`allow_nan=False`，`default=str` |

`STATIC_DIR` 指向 `webui/static/`。

### 1.2 `webui.pages`

| 成员 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `LINKS` | `[("视觉调试","/"), ("流程调试","/flow"), ("通讯调试","/comm"), ("完整调试","/run"), ("设置","/settings")]` | 常量 | 顶部导航 |
| `nav` | `nav(active: str) -> str` | HTML 片段 | `active` 为页面名称或路径；`OFFICIAL_BADGE_ONLY_RUN=True` 时仅 `/run` 显示「正式比赛 · ./is.sh web --arm」，其余页显示「调试模式 · 非比赛」；附 `/screen` 链接 |
| `page` | `page(path: str)` | `Optional[str]` | 只认 `/comm`、`/flow`、`/run`、`/settings`，其余返回 `None` |

`page()` 返回完整 HTML，引用 `/static/app.css` 与 `/static/common.js`。视觉页 `/` 的 HTML 不在 `pages.py`，在 `tools/vision_tool.py::HTML`。

页面标题与导航高亮：

| 路径 | `<title>` | 高亮项 |
|---|---|---|
| `/comm` | `通讯调试 · 智能分拣` | 通讯调试 |
| `/flow` | `流程调试 · 智能分拣` | 流程调试 |
| `/run` | `完整过程调试 · 智能分拣` | 完整调试 |
| `/settings` | `设置 · 智能分拣` | 设置 |

### 1.3 `webui.comm_debug.CommDebug`

`CommDebug(client=None, calibrator=None)`：`client` 为空时尝试 `communication.create_comm_client()`；`calibrator` 用于 MOVE 前越界判定。

| 方法 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `list_ports` | `list_ports()` | `[{"port","desc"}]` | 枚举失败返回 `[]` |
| `connect` | `connect(body: dict)` | `{"ok","state"}` | `port` 为空走 `connect_auto`；`baudrate` 默认 `115200` |
| `connect_mock` | `connect_mock()` | `{"ok","state"}` | 启动 `MockSTM32` |
| `disconnect` | `disconnect()` | `{"ok","state"}` | — |
| `snapshot` | `snapshot()` | 见 2.5 | 无客户端返回 `{"available": False, "logs": [...], "log_count", "max_logs", "log_seq"}`；`logs` 最多 `DISPLAY_LOGS=400` 条 |
| `set_log_limit` | `set_log_limit(body: dict)` | `{"ok","max_logs","count"}` 或 `{"ok": False,"error"}` | 仅接受 `int`（拒绝 `bool`/字符串/浮点）且 `50..5000`（不夹紧）；超限立即裁剪到最新 `max_logs` 条 |
| `clear_logs` | `clear_logs()` | `{"ok": True,"count": 0}` | 清空内存日志并令 `_log_seq += 1`，不追加清空记录 |
| `export_logs` | `export_logs() -> str` | 纯文本 | 全部已保存日志，每行 `HH:MM:SS.mmm TX\|RX\|· 文本`（板端本地时间）；空日志返回 `""` |
| `send` | `send(body: dict)` | `{"ok","cmd"}` 或 `{"ok": False,"error"[,"limit"]}` | 见 2.5 命令表 |

类常量：`MIN_LOGS=50`、`MAX_LOGS=5000`、`DEFAULT_LOGS=400`、`DISPLAY_LOGS=400`。日志保存上限只存内存，不落盘、不改配置文件，重启 `./is.sh web` 恢复 `400`；轮询仅带最近 `400` 条供页面展示，完整日志由 `export_logs()` 返回。`on_raw_tx_callbacks` / `on_raw_rx_callbacks` 写入 `tx` / `rx` 日志。`_finite()` 把 `inf/nan` 转 `None`，有限值保留 1 位小数。

### 1.4 `webui.flow_debug.FlowDebug`

`FlowDebug(svc, client=None, target_to_dict=None, controller_timeout=12.0, screen_client=None, allow_mock=True)`：`target_to_dict` 默认只输出 `label`；内部创建 `UI.planner.SorterPlanner`。`allow_mock=False`（`./is.sh web --arm` 且 `OFFICIAL_NO_MOCK=True`）时禁止自动退回 `MockSTM32`。

| 方法 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `scan` | `scan()` | `{"ok","targets","stat"}` | 调 `svc.scan()` |
| `plan` | `plan()` | `{"ok","chosen","reason","slots","warnings"}` | `ok = chosen is not None` |
| `exec_one` | `exec_one(body=None)` | 见 2.4 | `allow_mock=True` 时未连接自动 `connect_mock()`；成功后记录 `slot_images[slot+1]`（单调递增 `ver`） |
| `shake` | `shake()` | `{"ok"}` | 调 `CompetitionController.shake_tray()` |
| `reset` | `reset()` | `{"ok": True}` | 清空 planner/targets/scan_stat/items/total_done/elapsed_s/slot_images 并 `run_id += 1`，停止完整流程，调 `_screen_push_grid()` 推送待机 4×7 帧并更新 `last_frame_png` |
| `start_full` | `start_full(body=None)` | `{"ok"}` 或 `{"ok": False,"error"}` | 续跑语义（保留 planner/items/total_done/elapsed_s/slot_images），`_start_lock` 防并发启动 `FlowFull`，`max_items` 为本次最多再分件数（默认 `20`） |
| `restart_full` | `restart_full(body=None)` | `{"ok"}` 或 `{"ok": False,"error"}` | `_restart_lock` 防重入，等待旧线程退出后清零本轮缓存（不断开 `client`、`svc`），`run_id += 1` 后调 `_start_full_locked` |
| `get_slot_image` | `get_slot_image(slot: int)` | `Optional[bytes]` | 仅允许 `int` 且 `1 <= slot <= 6`，锁内取 `slot_images` 路径锁外读取 JPEG 字节 |
| `get_scan_image` | `get_scan_image(scan_id=None, kind="annotated")` | `Optional[bytes]` | `kind` 白名单 `annotated\|raw\|infer`；`scan_id=None` 取最新快照；`annotated` 缺图回退 `raw_jpg`；非法 `kind`/`scan_id` 或未命中返回 `None` |
| `stop_full` | `stop_full()` | `{"ok": True}` | 置停止标志 |
| `running` | `running() -> bool` | `bool` | 完整流程线程存活 |
| `snapshot` | `snapshot()` | 见 2.4 | 事件保留最近 80 条；含 `slot_images`, `run_id`, `allow_mock`, `latest_scan_id`, `targets_snap_id`, `scan_snapshots`（不含 JPEG 字节或 `*_jpg` 键） |

### 1.6 `webui.screen`

`SCREEN_HTML`：全屏只读大屏页，`<img src="/screen.png">`，每 1200 ms 刷新。`:8088`（`UI/run_page.py`）与 `:8090`（`tools/vision_tool.py`）均提供 `/screen`。

大屏预览：`screen_frame_png(flow=None, state_fn=None)` 返回与物理屏一致的 4×7 整帧 PNG，优先级：① 进程内 `_webui_flow.last_frame_png`；② `/tmp/is_screen_frame.png`（mtime 10 分钟内有效）；③ B 分支 `:8756/api/state.frame==true` 时读 `/tmp/x5_screen_frame.png`；④ 都没有则调 `UI.screen_grid.render_grid` 画空待机图（任何情况下不走旧单件版式）。旧 `x5_screen_state()` / `resolve_image_path()` / `screen_signature()` / `render_preview()` 保留供旧单测兼容。

## 2. HTTP 接口

### 2.1 通用约定

- 监听：`--host` 默认 `IS_WEB_HOST`，未设则 `0.0.0.0`；`--port` 默认 `8090`。
- 调试台已移除口令登录，仅限可信调试网络访问。所有 POST 请求经过 `_guard()` 的同源检查：`Sec-Fetch-Site: cross-site` 或携带 `Origin` 且其 host 与请求 `Host` 不匹配时返回 `403` JSON；不带 `Origin` 的请求（如 `curl`）放行。
- JSON 响应统一 `application/json; charset=utf-8`；`nan/inf` 转 `null`。
- 参数解析错误（`ValueError/KeyError/TypeError`）→ `400 {"ok": false, "error": "参数错误"}`；请求体超限 → `413`；其它异常 → `500 {"ok": false, "error": "内部错误"}`。
- 未知路径 → `404`（`send_error` 的 HTML 错误页）。
- 视觉类路由的领域错误通常仍返回 `200`，用 `{"ok": false, "error": ...}` 表达。模型转换、候选验收与上下线已迁移至 `tools/model_cli.py`（见 `../tools/AI_MODEL_WORKFLOW.md`）。

### 2.2 页面与静态资源

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/` | — | 视觉调试页 HTML |
| GET | `/comm` | — | 通讯调试页 HTML |
| GET | `/flow` | — | 流程调试页 HTML |
| GET | `/run` | — | 完整调试页 HTML |
| GET | `/settings` | — | 精简设置页 HTML（仅已转换 `.bin` 模型查看与切换） |
| GET | `/static/app.css` | — | CSS |
| GET | `/static/common.js` | — | JS |
| GET | `/static/screen_grid.js` | — | JS（`/run` 与视觉页「大屏」共用 4×7 渲染脚本 `window.ISScreenGrid`） |
| GET | `/screen.png` | — | PNG 4×7 大屏整帧镜像（优先级：进程内 `last_frame_png` → `/tmp/is_screen_frame.png` → `/tmp/x5_screen_frame.png` → 空待机 `render_grid`） |
| GET | `/screen` | — | 全屏只读大屏页 HTML（每 1.2s 刷新 /screen.png） |
| GET | `/stream` | — | `multipart/x-mixed-replace; boundary=f` 的 MJPEG 实时画面 |
| GET | `/calib_board.pdf` | — | A4 标定板 PDF；文件不存在时先生成 |

### 2.3 视觉调试（`/`）

GET：

| 路径 | 查询参数 | 响应字段 |
|---|---|---|
| `/api/status` | — | `camera, fps, camera_fps, engine, calib, problems[], hints[], last_scan, arm, tray_mode, tray` |
| `/api/pixel` | `u, v, h` | `x_mm, y_mm`（1 位小数） |
| `/api/hsv` | `u, v` | `sample_hsv()` 结果；无画面为 `{}` |
| `/api/conf` | `value`（默认 0.4） | `{"ok": bool}`，设置 `engine.conf_thresh` |
| `/api/arm` | — | `ok, x_mm, y_mm` |
| `/api/calib/list` | — | `points[]` |
| `/api/camera` | — | `type, exposure_us, gain_db, wb_kelvin, desc` |
| `/api/wb` | — | `detector.wb_info()` 的键 + `saved, tip` |
| `/api/tray` | — | `cfg{enabled,inner_w_mm,inner_h_mm,rim_mm,rim_height_mm,axes,ref_points,auto_roi,fixed_px,fixed_z_mm,perspective,focal_px}, status, cam_height_mm, undistort` |
| `/api/chess` | — | `cols, rows, square, n, undistort, view_undist` |
| `/api/color/list` | — | `samples[]` |
| `/api/runs` | — | `runs[]` |
| `/api/run` | `id` | `report.json` 内容；缺失为 `{"items": [], "events": []}` |
| `/runs/<run>/<file>` | — | JPEG；缺失 `404` |

POST（请求体均为 JSON）：

| 路径 | 请求字段 | 响应字段 |
|---|---|---|
| `/api/scan` | `{}` | `targets[]`（字段见下）, `stat` |
| `/api/snap` | `{}` | `{"path": ...}`；无画面为 `"无图像"` |
| `/api/calib/add` | 任意点字典（至少 `u,v,x,y` 供 solve 用） | `{"n": int}` |
| `/api/calib/clear` | `{}` | `{"n": 0}` |
| `/api/calib/solve` | `{}` | 托盘模式：`ok, mode, ref_points, per_point_mm, angle_deg, mirror, scale, warn, saved`；非托盘：`ok, reproj_error_mm, per_point_mm[], saved, tip`；失败 `{"ok": false,"error"}` |
| `/api/roi` | `{"points": [[x,y],...]}` | `{"ok": true, "roi": points}`，写 `vision_config.json` 的 `detect.roi` |
| `/api/goto` | `{"u","v","h"}` | 成功 `ok, target[2], reached[2], err_mm`；失败 `ok:false, error`，越界另带 `limit` |
| `/api/camera` | `{"exposure_us","gain_db","wb_kelvin","save"}` | `applied, saved, tip` |
| `/api/wb` | `{"enabled","save"}` | 同 `GET /api/wb`，`saved` 为写入路径或布尔 |
| `/api/color/add` | `{"u","v","color"}` | 采样字典（HSV 字段 + `color,u,v`） |
| `/api/color/clear` | `{}` | `{"ok": true}` |
| `/api/color/solve` | `{}` | `ok, hsv, saved` 或 `ok:false, error` |
| `/api/color/force_class` | `{"class_name","color"}` | `ok, saved, class_name, color` 或 `ok:false, error`；写前备份 `.bak` |
| `/api/color/accept_hsv` | `{"shape","model_color","hsv_color"}` | `ok, key, entries` 或 `ok:false, error` |
| `/api/tray` | `enabled,inner_w_mm,inner_h_mm,rim_mm,rim_height_mm,axes,ref_points,auto_roi,perspective,focal_px,cam_height_mm` 的子集 | `ok, status, saved` 或 `ok:false, error` |
| `/api/tray/fixed` | `{"corners":[[x,y]×4], "snap", "z", "off"}` | `ok, status, snap, corners` 或 `ok:false, error` |
| `/api/tray/redetect` | `{}` | `ok, status` |
| `/api/tray/k1` | `{"save"}` | `estimate_k1()` 结果，`save` 时加 `saved` |
| `/api/chess/snap` | `{"cols","rows","square"}` | `ok, n` 或 `ok:false, error` |
| `/api/chess/solve` | `{}` | `calibrate()` 结果 |
| `/api/chess/clear` | `{}` | `{"ok": true, "n": 0}` |
| `/api/dist/oneshot` | `{"add"}` | `calibrate_views()` 结果 + `board`；成功加 `saved`；返回前移除 `camera_matrix/dist_coeffs` |
| `/api/dist/undo` | `{}` | `ok, source` 或 `ok:false, error` |
| `/api/view` | `{"undist"}` | `{"undist": bool}` |
| `/api/regress/add` | `{"run","scan","note"}` | `ok, path` 或 `ok:false, error` |

目标字典（`t2d`）：`id, label, class, color, conf, u, v, x_mm, y_mm, hits, category, shape, diag, angle`。

### 2.4 流程调试（`/flow`）

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/flow/state` | — | `targets[], scan_stat, slots{}, warnings[], last_result, events[{t,msg}], connected, running, latest_scan_id, targets_snap_id, scan_snapshots[]`（每条摘要含 `id,time,width,height,targets,det_rejects,limit_rejects,roi_poly,roi_mode,chosen_id,planned_slot,slot_assigned,done_ids,scan_stat,has_ann,has_raw,has_infer`，无 `*_jpg` 字节） |
| GET | `/api/flow/scan_image.jpg` | `?id=<正整数可选>&kind=annotated\|raw\|infer`（默认 `annotated`） | `200 image/jpeg`（附 `Cache-Control: no-store`）；`annotated` 缺图回退 `raw`；未扫描、非法 `id`/`kind` 或缺图返回 `404` |
| POST | `/api/flow/scan` | `{}` | `ok, targets[], stat` |
| POST | `/api/flow/plan` | `{}` | `ok, chosen, reason, slots{}, warnings[]`；`ok = chosen != None` |
| POST | `/api/flow/exec` | `{}`（可带 `h`） | 成功/失败均含 `ok, success, fatal, grip_fail, slot_fail, elapsed_s, message`；前置失败为 `ok:false, error` |
| POST | `/api/flow/shake` | `{}` | `ok`；失败 `ok:false, error` |
| POST | `/api/flow/reset` | `{}` | `{"ok": true}` |

### 2.5 通讯调试（`/comm`）

GET：

| 路径 | 响应 |
|---|---|
| `/api/comm/state` | `available, connected, mock, link, alive, age_s, status{state,state_desc,gripper,error,res_flags,res_stage,progress,storage_slot,x_mm,y_mm,busy,estop,alarm,pick_ready}, logs[{t,kind,text}], log_count, max_logs, log_seq`（`logs` 最多 400 条；`log_count` 为已保存总条数；四项同锁读取保证多标签页一致） |
| `/api/comm/ports` | `{"ports": [{"port","desc"}]}` |
| `/api/comm/logs.txt` | `text/plain; charset=utf-8`（附 `Cache-Control: no-store`）；全部已保存日志，按行 `HH:MM:SS.mmm TX\|RX\|· 文本`（板端本地时间），空日志返回空串 |

POST：

| 路径 | 请求 | 响应 |
|---|---|---|
| `/api/comm/connect` | `{"port": str, "baudrate": int}` | `ok, state`；`port` 空走自动发现，`baudrate` 默认 115200 |
| `/api/comm/mock` | `{}` | `ok, state` |
| `/api/comm/disconnect` | `{}` | `ok, state` |
| `/api/comm/send` | `{"cmd","tid","x","y","ccw","slot","timeout_ms"}` | `ok, cmd`；失败 `ok:false, error`（本地门禁拒绝时含具体原因），MOVE 越界另带 `limit` |
| `/api/comm/logs/limit` | `{"max_logs": int}`（50..5000，仅内存，重启 `./is.sh web` 恢复 400） | `ok, max_logs, count`；非整数（含布尔/字符串/小数）或越界返回 `ok:false, error`（不夹紧） |
| `/api/comm/logs/clear` | `{}` | `{"ok": true, "count": 0}`；清空日志并递增 `log_seq`，不追加清空记录 |

`cmd` 允许值：`clear, estop, cancel, permit, grip_open, grip_close, z_up, z_down, tray_shake, tray_home, storage_step, storage_slot, poll, move`。`storage_step` 用 `ccw`（默认 `true`）；`storage_slot` 用 `slot`；`move` 用 `tid, x, y, timeout_ms`（默认 10000），发送前用 `vision.limits` 同一检查函数拦截越界。本地门禁拒绝时 `error` 返回具体原因；真正发出后未收到 ACK 时返回 `无响应`。

### 2.6 正式比赛执行界面 / 完整调试（`/run`）

`./is.sh web --arm` 启动后 `:8090/run` 作为正式比赛执行界面（与视觉页「大屏」共用 `/static/screen_grid.js`，固定标题「分拣大屏（与装置屏一致）」；仅 `state=="running"` 时高亮最近成功盒列；`FlowDebug._screen_push_grid()` 同步把 4×7 整帧 PNG 存 `last_frame_png` 并推物理屏 `:8756`，旧替身无 `show_frame` 时退回 `show()`）。状态/计时/完成件数、相机画面、4×7 分拣大屏、自检、本轮分拣、当前目标 (调试)、流程/错误日志（支持一键复制全部、仅复制错误/告警与暂停刷新）。

| 方法 | 路径 | 请求 | 响应 / 错误码 |
|---|---|---|---|
| GET | `/api/run/state` | — | `200`: `snapshot()` + `running`：`targets[], scan_stat, slots{}, warnings[], last_result, events[{t,level,msg}], connected, mock, allow_mock, running, state, hint, elapsed_s, total_done, items[{seq,label,conf,slot,result,elapsed_s,message}], slot_images{"1": ver, ...}, run_id, precheck[], precheck_ok, precheck_summary, scan_n, screen_seq` |
| GET | `/api/run/slot_image` | `?slot=1..6`（可选 `&v=RUNID-VER`） | `200` `image/jpeg`（附 `Cache-Control: no-store`）；参数非法、越界或无截图返回 `404` |
| POST | `/api/run/start` | `{"max_items": int}`（默认 20，续跑语义下为本次最多再分件数） | `200`: `{"ok": true}`；已在运行或正式模式未连接为 `ok:false, error`；跨站 `403` |
| POST | `/api/run/stop` | `{}` | `200`: `{"ok": true}`；跨站 `403` |
| POST | `/api/run/restart` | `{"max_items": int}`（可选，默认 20） | `200`: `{"ok": true}`（等待旧线程退出并清空本轮缓存后立即重启，不断开 `client`/`svc`）；重入、未连接或旧线程超时未退出为 `ok:false, error`；跨站 `403` |
| POST | `/api/run/precheck` | `{}` | `200`: `ok, precheck[], precheck_ok, precheck_summary`；跨站 `403` |
| POST | `/api/run/estop` | `{}` | `200`: `{"ok": true}`；未连接 `{"ok": false, "error": "未连接"}`；跨站 `403` |

注意：`/api/run`（无 `/state`）是视觉页的比赛报告查询；`/api/run/state` 是 `/run` 的状态。

### 2.7 设置（`/settings`，精简模型切换）

仅保留以下两个路由，其余转换/导入/审批/验证/上线均走 `tools/model_cli.py`。写操作通过 `_guard()` 同源校验与 `MAX_JSON_BODY` 限制，比赛锁由 `model_candidates.require_write()` 强制执行。

| 方法 | 路径 | 请求 | 响应 / 错误码 |
|---|---|---|---|
| GET | `/api/settings/models` | — | `200`: `ok, summary{total,active,backups,candidates}, active{id,sha8,has_bin,promoted_at,backup_id,class_count,loaded_path,pending_transaction}, backups[], candidates[], legacy_files[], competition_lock, restart_hint` |
| POST | `/api/settings/switch` | `{"backup_id": "YYYYMMDD-HHMMSS[-NNN]", "confirm": true}` | `200`: `ok, switched_to, new_backup_id, restart_hint`；`400` 参数非法/未确认；`403` 跨站拒绝；`404` 备份不存在；`409` 比赛锁存在/备份无 `model.bin`/校验失败；`500` 内部错误 |

切换只修改磁盘文件（委托 `model_candidates.rollback()`，切换前自动备份当前现役模型），无热重载；完成后须同时重启 `:8088` 比赛程序（`./is.sh restart` 或执行页「一键重启」）与 `:8090` 调试台（`./is.sh web`）。

### 2.8 错误码汇总

| 码 | 来源 | 含义 |
|---|---|---|
| 200 | 视觉/流程/通讯/完整 | 业务成功或 `{"ok": false}` 领域失败 |
| 400 | 通用 | 参数错误、非法 JSON 或无效 Content-Length |
| 403 | 通用 | POST 跨站同源保护拒绝 |
| 404 | 通用 | 未知路径 |
| 413 | 通用 | 请求体超过 `MAX_JSON_BODY` |
| 500 | 通用 | 内部异常 |

## 3. 消息 topic

无。`webui` 不接入消息总线，也不发布 topic。通讯页的数据来自 `communication` 客户端属性 `latest_status` 与原始收发回调。

## 4. 配置文件

| 路径 | 读/写 | 用途 |
|---|---|---|
| `tools/convert_config.json` | 读/写 | 远程编译机与门禁阈值；`save_remote` 保留其它键与 `_` 注释键 |
| `tools/build/incoming/` | 读写 | 上传的 `.pt` 暂存区；不直接进 `vision/models/` |
| `tools/build/convert_jobs/` | 读写 | `<job_id>.json` 元数据与 `<job_id>.log` 日志 |
| `tools/.convert_ssh/id_ed25519` | 读/写 | 转换机 SSH 私钥；`.pub` 为公钥 |
| `vision/classes.json` | 读/写 | 颜色采样/强制颜色；写前备份 `.bak` |
| `vision/calib_config.json` | 读写 | 内参、去畸变、托盘与标定参考点 |
| `vision_config.json` | 读/写 | 相机控制、ROI、托盘白平衡；可用 `IS_VISION_CONFIG` 覆盖 |
| `/tmp/is_competition.lock` | 读 | 比赛进程 PID；存在且 PID 存活即视为比赛运行中 |

`tools/convert_config.json` 键与默认值：

| 键 | 类型 | 默认 | 范围/说明 |
|---|---|---|---|
| `remote` | str | `""` | `用户名@IP` |
| `remote_type` | str | `"windows"` | `windows/linux` |
| `wsl_distro` | str | `""` | WSL 发行版名 |
| `ssh_port` | int | `22` | 1..65535 |
| `remote_dir` | str | `"~/rdk_convert"` | 非空 |
| `remote_init` | str | `""` | 可空 |
| `cosine_min` | float | `0.99` | 0..1 |
| `consistency_min` | float | `0.85` | 0..1 |
| `calib_min_images` | int | `20` | 1..100000 |
| `calib_max_images` | int | `200` | 1..100000 |

环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `IS_WEB_HOST` | `0.0.0.0` | `--host` 默认值 |
| `IS_VISION_CONFIG` | `vision_config.json` | 相机/ROI/白平衡写入目标 |
| `IS_CALIB_CONFIG` | `vision/calib_config.json` | 通讯页独立限位检查时的配置路径 |
| `IS_COMPILE_HOST` | 空 | `model_cli.py` 只读展示的环境变量（`env_override`），不写入配置文件 |
| `IS_SSH_BATCH` | 空 | `model_cli.py convert` 子进程设为 `1`，让 SSH 加 `BatchMode=yes` |

## 5. 命令行

`webui` 无独立入口，由 `tools/vision_tool.py web` 启动。影响网页调试台的参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--port` | `8090` | 监听端口 |
| `--host` | `$IS_WEB_HOST`，否则 `0.0.0.0` | 监听地址 |
| `--no-auth` | 关 | 已废弃，无作用（保留作兼容占位） |
| `--arm` | 关 | 启动时连接下位机，启用「点哪去哪」 |
| `--snap-dir` | `tools/calib_images` | Snap 保存目录 |
| `--cam-height` | `0` | 镜头到托盘面高度 mm |
| `--force` | 关 | 比赛程序运行中也强制启动调试台 |
| `--regress-dir` | `dataset/regression` | 回归集目录 |

`./is.sh web` 与 `./is.sh start` 等价，参数透传。比赛锁存在且 PID 存活、未加 `--force` 时退出码 `2`。完整命令行见 `../tools/INTERFACE.md`。

## 6. 契约外但上层在用的属性

- `CommDebug` 依赖客户端：`link_description`、`on_raw_tx_callbacks`、`on_raw_rx_callbacks`、`is_pick_ready`、`send_poll`、`send_storage_step`、`send_storage_slot`、`send_cancel`、`send_grip_open/close`、`send_z_up/down`、`send_tray_shake/home`。
- `FlowDebug` 依赖：`svc.scan()`、`svc.calibrator.pixel_to_robot()`；`UI.planner.SorterPlanner.pick_next/assess/slots_summary/slot_for/mark_done/warnings`；`UI.controller.CompetitionController.sort_one/shake_tray`；结果字段 `success/fatal/grip_fail/slot_fail/elapsed_s/message`。
- `tools/vision_tool.py` 网页闭包依赖视觉服务内部成员：`svc._latest_targets`、`svc.get_latest_raw_frame`、`svc._cam_cfg`、`svc._detect_lock`、`svc._update_tray`、`svc._color_conflict_mem`、`svc.detector.wb_info`、`svc.detector.meta_path`、`svc.calibrator.tray_tracker`。
- 模型管理已从 `webui` 下沉至 `tools/model_cli.py`，详见 `../tools/AI_MODEL_WORKFLOW.md`。

## 7. 不一致

- `webui/pages.py` 提供 4 个附加页面（`/comm`、`/flow`、`/run`、`/settings`），导航共 5 项（含视觉页 `/`）。
- `webui/screen.py` 的 `/screen` 页面由 `UI/run_page.py` 在 :8088 返回；:8090 只有 `/screen.png`，没有 `/screen`。
- 原 `:8090` 口令校验（`_authed()`、`token_ok()`）已移除。
- `webui/comm_debug.py` 文档串称「替代 `debug/communication_debug/app.py`」，该目录在当前仓库已不存在。
- 精简设置页 `/settings` 的切换写操作委托 `tools/model_candidates.py::rollback()`，比赛锁由 `require_write()` 强制执行。
- `--force` 只绕过启动时的比赛锁检查，不绕过模型写操作的比赛锁。


## 白基准空间地图接口（2026-12-17）

新增 `GET /api/wb/map`、`POST /api/wb/map/config`、`POST /api/wb/map/build`、`POST /api/wb/map/load`，由视觉页“相机”面板调用，共享 `VisionService` 实现。写操作沿用本调试台认证和请求校验，不接收地图路径；建图要求显式 `empty_confirmed=true`，不触发 Scan/流程计划或机械臂动作。参数应用/保存与地图采集/持久化分离，失败保留旧图，地图是否生效以状态 `active/reason` 为准。

颜色采样必须与实际空间校正域一致，并记录地图身份；地图、强度或成像域改变后，不混用旧样本生成阈值。地图缺失/失配时不得把原图标为已校正。完整服务、失效和持久化语义见 [vision/INTERFACE.md](../vision/INTERFACE.md) 的“白基准空间地图”节；现场参数和操作见 [调参文档.md](../调参文档.md) 第6.2节。
