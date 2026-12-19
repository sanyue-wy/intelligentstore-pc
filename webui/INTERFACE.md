# webui/ 接口契约

`webui/` 是统一网页调试台 :8090 的页面与后端基座。HTTP 路由的实际分发写在 `tools/vision_tool.py::cmd_web` 内嵌的 `H(BaseHTTPRequestHandler)`；本文件是 :8090 全部 HTTP 路由的唯一归属。比赛执行页 :8088 的路由见 `../UI/INTERFACE.md`。

## 1. 对外类 / 函数

### 1.1 `webui.base`

| 函数 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `static_path` | `static_path(name: str)` | `Optional[str]` | 只接受 `webui/static/` 下单层文件名；空名或文件不存在返回 `None` |
| `read_static` | `read_static(name: str)` | `Optional[bytes]` | 读取静态文件；不存在返回 `None` |
| `guess_type` | `guess_type(name: str) -> str` | MIME 字符串 | 内置 `.css/.js/.html/.png/.svg/.ico/.pdf` 表，其余交给 `mimetypes` |
| `token_ok` | `token_ok(headers, token: str) -> bool` | `bool` | 口令校验：`X-Token` 头或 `Cookie: is_token=<token>`；`token` 为空视为免口令 |
| `json_bytes` | `json_bytes(obj) -> bytes` | UTF-8 JSON | 递归把 `nan/inf` 转 `None`，`allow_nan=False`，`default=str` |

`STATIC_DIR` 指向 `webui/static/`。

### 1.2 `webui.pages`

| 成员 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `LINKS` | `[("视觉调试","/"), ("流程调试","/flow"), ("通讯调试","/comm"), ("完整调试","/run"), ("设置","/settings")]` | 常量 | 顶部导航 |
| `nav` | `nav(active: str) -> str` | HTML 片段 | `active` 为当前路径；附「调试模式 · 非比赛」徽标和 `/screen.png` 链接 |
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
| `snapshot` | `snapshot()` | 见 2.5 | 无客户端返回 `{"available": False, "logs": [...]}` |
| `send` | `send(body: dict)` | `{"ok","cmd"}` 或 `{"ok": False,"error"[,"limit"]}` | 见 2.5 命令表 |

日志上限 400 条；`on_raw_tx_callbacks` / `on_raw_rx_callbacks` 写入 `tx` / `rx` 日志。`_finite()` 把 `inf/nan` 转 `None`，有限值保留 1 位小数。

### 1.4 `webui.flow_debug.FlowDebug`

`FlowDebug(svc, client=None, target_to_dict=None, controller_timeout=8.0)`：`target_to_dict` 默认只输出 `label`；内部创建 `UI.planner.SorterPlanner`。

| 方法 | 签名 | 返回 | 说明 |
|---|---|---|---|
| `scan` | `scan()` | `{"ok","targets","stat"}` | 调 `svc.scan()` |
| `plan` | `plan()` | `{"ok","chosen","reason","slots","warnings"}` | `ok = chosen is not None` |
| `exec_one` | `exec_one(body=None)` | 见 2.4 | 未连接时自动 `connect_mock()` |
| `shake` | `shake()` | `{"ok"}` | 调 `CompetitionController.shake_tray()` |
| `reset` | `reset()` | `{"ok": True}` | 重建 planner，清空 targets/events，停止完整流程 |
| `start_full` | `start_full(body=None)` | `{"ok"}` 或 `{"ok": False,"error"}` | 启动 `FlowFull` 守护线程，`max_items` 默认 `20` |
| `stop_full` | `stop_full()` | `{"ok": True}` | 置停止标志 |
| `running` | `running() -> bool` | `bool` | 完整流程线程存活 |
| `snapshot` | `snapshot()` | 见 2.4 | 事件保留最近 80 条 |

### 1.5 `webui.settings`

| 成员 | 签名 | 说明 |
|---|---|---|
| `SettingsError` | `SettingsError(code: int, message: str)` | 带 HTTP 状态码；`code` 属性供 `_settings_reply` 使用 |
| `parse_progress` | `parse_progress(text: str) -> dict` | 去 ANSI，取最后一条 `[n/N] 文本`，返回 `{"step","total","percent","text"}`，`percent` 限 0..100 |
| `SettingsDebug` | `SettingsDebug(command=None, competition_check=None)` | `command` 为转换脚本（默认 `tools/convert_model.py`）；`competition_check` 默认 `_competition_running` |
| `remote_info` | `remote_info() -> dict` | 见 2.7 |
| `save_remote` | `save_remote(body: dict) -> dict` | 只覆盖提交键，保留其它键与 `_` 注释键 |
| `make_key` | `make_key() -> dict` | 生成/读取 ed25519 公钥与三条安装命令 |
| `probe` | `probe() -> dict` | 子进程测 SSH，超时 40s |
| `install` | `install() -> dict` | 固定执行 `--setup-remote --install-remote`，返回任务 |
| `upload` | `upload(headers, rfile) -> dict` | 原始字节流上传，不走 JSON body |
| `staged` | `staged() -> dict` | 暂存区 `.pt` 列表 |
| `delete_staged` | `delete_staged(body: dict) -> dict` | 删除暂存文件 |
| `start_convert` | `start_convert(body: dict) -> dict` | 启动转换任务 |
| `cancel` | `cancel(job_id: str = "") -> dict` | 取消运行中任务 |
| `state` | `state(job_id: str = "", since: int = 0) -> dict` | 任务状态、日志增量、进度、结论 |
| `current` | `current() -> dict` | 当前模型、`models/`、`models/old/`、类别元数据缺口 |

线程安全：`SettingsDebug` 用 `RLock` 保护 `_jobs`；同时只允许一个转换任务。写操作统一先过 `_require_write()`，比赛程序运行时抛 `SettingsError(409, "比赛程序正在运行, 设置页的写操作已拒绝")`。

### 1.6 `webui.screen`

`SCREEN_HTML`：全屏只读大屏页，`<img src="/screen.png">`，每 1200 ms 刷新。该 HTML 由 `UI/run_page.py` 在 :8088 的 `/screen` 返回，不属于 :8090 路由。

## 2. HTTP 接口

### 2.1 通用约定

- 监听：`--host` 默认 `IS_WEB_HOST`，未设则 `0.0.0.0`；`--port` 默认 `8090`。
- 所有 GET/POST（含 `/static/*`）先过口令校验。未授权时：
  - `GET /?t=<token>`：`302`，`Set-Cookie: is_token=<token>; Path=/; Max-Age=2592000; SameSite=Strict`，`Location: /`。
  - `GET /` 无口令：`401`，返回登录 HTML。
  - 其它路径无口令：`401` JSON `{"ok": false, "error": "需要口令 (先打开首页输入)"}`。
- 口令为空（`--no-auth`）时全部放行。
- JSON 响应统一 `application/json; charset=utf-8`；`nan/inf` 转 `null`。
- 参数解析错误（`ValueError/KeyError/TypeError`）→ `400 {"ok": false, "error": "参数错误: ..."}`；其它异常 → `500 {"ok": false, "error": "<异常类型>: ..."}`。
- 未知路径 → `404`（`send_error` 的 HTML 错误页）。
- 视觉类路由的领域错误通常仍返回 `200`，用 `{"ok": false, "error": ...}` 表达；只有解析/鉴权错误改 HTTP 状态码。设置类路由的 `SettingsError` 会带状态码（400/404/409/411/413/500/507）。

### 2.2 页面与静态资源

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/` | `?t=<token>` 可换 Cookie | 视觉调试页 HTML |
| GET | `/comm` | — | 通讯调试页 HTML |
| GET | `/flow` | — | 流程调试页 HTML |
| GET | `/run` | — | 完整调试页 HTML |
| GET | `/settings` | — | 设置页 HTML |
| GET | `/static/app.css` | — | CSS |
| GET | `/static/common.js` | — | JS |
| GET | `/screen.png` | — | PNG 大屏预览 |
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
| GET | `/api/flow/state` | — | `targets[], scan_stat, slots{}, warnings[], last_result, events[{t,msg}], connected, running` |
| POST | `/api/flow/scan` | `{}` | `ok, targets[], stat` |
| POST | `/api/flow/plan` | `{}` | `ok, chosen, reason, slots{}, warnings[]`；`ok = chosen != None` |
| POST | `/api/flow/exec` | `{}`（可带 `h`） | 成功/失败均含 `ok, success, fatal, grip_fail, slot_fail, elapsed_s, message`；前置失败为 `ok:false, error` |
| POST | `/api/flow/shake` | `{}` | `ok`；失败 `ok:false, error` |
| POST | `/api/flow/reset` | `{}` | `{"ok": true}` |

### 2.5 通讯调试（`/comm`）

GET：

| 路径 | 响应 |
|---|---|
| `/api/comm/state` | `available, connected, mock, link, alive, age_s, status{state,state_desc,gripper,error,res_flags,res_stage,progress,storage_slot,x_mm,y_mm,busy,estop,alarm,pick_ready}, logs[{t,kind,text}]` |
| `/api/comm/ports` | `{"ports": [{"port","desc"}]}` |

POST：

| 路径 | 请求 | 响应 |
|---|---|---|
| `/api/comm/connect` | `{"port": str, "baudrate": int}` | `ok, state`；`port` 空走自动发现，`baudrate` 默认 115200 |
| `/api/comm/mock` | `{}` | `ok, state` |
| `/api/comm/disconnect` | `{}` | `ok, state` |
| `/api/comm/send` | `{"cmd","tid","x","y","ccw","slot","timeout_ms"}` | `ok, cmd`；失败 `ok:false, error`（本地门禁拒绝时含具体原因），MOVE 越界另带 `limit` |

`cmd` 允许值：`clear, estop, cancel, permit, grip_open, grip_close, z_up, z_down, tray_shake, tray_home, storage_step, storage_slot, poll, move`。`storage_step` 用 `ccw`（默认 `true`）；`storage_slot` 用 `slot`；`move` 用 `tid, x, y, timeout_ms`（默认 10000），发送前用 `vision.limits` 同一检查函数拦截越界。本地门禁拒绝时 `error` 返回具体原因；真正发出后未收到 ACK 时返回 `无响应`。

### 2.6 完整调试（`/run`）

页面布局与比赛执行页（`UI/run_page.py`）一致：状态/计时/完成件数、相机画面、大屏预览、自检、本轮分拣、流程/错误；另保留「当前目标 (调试)」和完整流程控制按钮。开始完整流程时自动刷新一次自检。

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/run/state` | — | `snapshot()` + `running`：`targets[], scan_stat, slots{}, warnings[], last_result, events[{t,level,msg}], connected, mock, running, state, hint, elapsed_s, total_done, items[{seq,label,conf,slot,result,elapsed_s,message}], precheck[], precheck_ok, precheck_summary, scan_n` |
| POST | `/api/run/start` | `{"max_items": int}`（默认 20） | `{"ok": true}`；已在运行或未连接为 `ok:false, error` |
| POST | `/api/run/stop` | `{}` | `{"ok": true}` |
| POST | `/api/run/precheck` | `{}` | `ok, precheck[], precheck_ok, precheck_summary` |
| POST | `/api/run/estop` | `{}` | `{"ok": true}`；未连接 `{"ok": false, "error": "未连接"}` |

注意：`/api/run`（无 `/state`）是视觉页的比赛报告查询；`/api/run/state` 是完整调试的状态。

### 2.7 设置（`/settings`）

#### 远程编译机

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/settings/remote` | — | `ok, remote{remote,remote_type,wsl_distro,ssh_port,remote_dir,remote_init}, gate{cosine_min,consistency_min,calib_min_images,calib_max_images}, has_key, env_override, running_job` |
| POST | `/api/settings/remote` | `remote, remote_type, wsl_distro, ssh_port, remote_dir, remote_init, cosine_min, consistency_min, calib_min_images, calib_max_images` 的子集 | 保存后返回同 GET；未知键 `400`；任务运行中 `409` |
| POST | `/api/settings/remote/key` | `{}` | `ok, public_key, commands{windows_admin, windows_user, linux}`；失败 `500` |
| POST | `/api/settings/remote/probe` | `{}` | `ok, connected, hb_mapper, python, output`；未连通加 `hint`，超时 40s 加 `error`，异常 `500` |
| POST | `/api/settings/remote/install` | `{}` | `ok, job_id, kind, pid`；已有任务 `409` |

`save_remote` 校验：`remote` 非空时必须匹配 `用户名@IP`；`remote_type` 仅 `windows/linux`；`ssh_port` 1..65535；`cosine_min/consistency_min` 0..1；`calib_min_images <= calib_max_images`；写回 `tools/convert_config.json` 并保留其它键。

#### 模型上传与暂存

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| POST | `/api/settings/model/upload` | 原始字节流；头 `Content-Length`、`X-Filename`（URL 编码） | `ok, name, path, size, md5, uploaded_at` |
| GET | `/api/settings/model/staged` | — | `ok, files[{name,size,mtime,md5}]` |
| POST | `/api/settings/model/delete` | `{"name"}` | `ok, name`；不存在 `404`；正在转换 `409` |

上传约束：只接受 `.pt`；单文件上限 `1 GB`（`MAX_UPLOAD = 1024 ** 3`）；分块 `1 MB`；首块必须是 zip（`PK`）或 pickle（`0x80`）头；磁盘剩余不足 3 倍文件大小返回 `507`；失败清理 `.part`。落盘名 `<stem>_<YYYYmmdd_HHMMSS>[_n].pt`，只进 `tools/build/incoming/`。

#### 模型更换向导

所有路径以 `/api/settings` 开头，使用同一鉴权和 JSON 错误格式。比赛锁存在时 POST 返回 `409`。格式错误 `400`，状态前置条件不满足 `409`。

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/candidates` | — | 候选来源、类数、余弦、一致率、性能、阶段、`board_ready`、`read_only` 与现役文件清单 |
| GET | `/candidate/classes?id=ID` | — | `classes, diff, revision, state` |
| POST | `/candidate/classes?id=ID` | `{classes: [...]}` | 保存后清除原审批和验证，将候选退回待审批 |
| POST | `/candidate/approve` | `{id, confirm_diff: true, revision?, approved_by?}` | 返回已批准的状态及差异 |
| POST | `/candidate/validate` | `{id, force?}` | 启动后台实测任务，通过 `/convert/state` 轮询 |
| POST | `/candidate/promote` | `{id}` | `backup_id, restart_hint` |
| POST | `/candidate/delete` | `{id}` | `ok`，已上线的候选留作审计 |
| POST | `/candidate/import` | `Content-Length` 与原始 ZIP 字节 | `id, stage`，重新检查 ONNX 结构，板端实测标为 `not_run` |
| GET | `/backups` | — | `backups`，包括备份 ID、时间及 SHA256 清单 |
| POST | `/rollback` | `{backup_id}` | 恢复模型与类别，返回当前版本备份 ID 和重启提示 |
| GET | `/dataset` | — | 回归集、难例集图片与每类覆盖数，以及最近扫描记录 |
| POST | `/dataset/preview` | `{recording?, id?}` | JPEG 预览、检测框、可选类别和 `capture_id`。`id` 指定候选 ONNX |
| POST | `/dataset/save` | `{capture_id, kind, labels}` | 已保存的 JPEG 文件名，同时写 YOLO 标签与类别映射 |

#### 转换任务

设置页固定传 `--candidate-only`。通过门禁后返回候选与下一步审批提示。

| 方法 | 路径 | 请求 | 响应 |
|---|---|---|---|
| GET | `/api/settings/convert/state` | `?job_id=&since=` | 见下 |
| POST | `/api/settings/convert/start` | `staged, mode, cal_type, per_channel, int16, calib, name, no_sync_classes, dry_run, force` | `ok, job_id, kind, pid` |
| POST | `/api/settings/convert/cancel` | `{"job_id"}` | `ok, job_id, cancelled`；无运行任务 `409` |

`start_convert` 约束：`staged` 必须是暂存区内的 `.pt` 文件名（`404` 不存在）；`mode` 仅 `full/onnx`；`cal_type` 仅 `default/max/kl/mix`；`per_channel/int16/no_sync_classes/dry_run/force` 必须布尔；`calib` 必须在工程根内且目录存在；`name` 以字母/数字/下划线开头，只含字母数字 `. _ -`，最长 64。参数映射到 `tools/convert_model.py`：`--onnx-only`、`--cal-type`、`--per-channel`、`--int16`、`--calib`、`--name`、`--no-sync-classes`、`--dry-run`、`--force`。

`GET /api/settings/convert/state` 响应：

- 无任务：`ok, job_id:null, status:"idle", log:"", next_offset:0, progress{step:null,total:null,percent:0,text:""}, conclusion:null, elapsed_s:null`。
- 有任务：`ok, job_id, kind, status, exit_code, started_at, elapsed_s, progress{step,total,percent,text}, log, next_offset, conclusion`。
- `status`：`running / done / cancelled / failed / gate_failed`。
- `conclusion.kind`：`done`（含 `summary, deployed[], archived[], missing_meta[], restart_hint`）、`cancelled`、`failed`（含 `summary, lines[]`）、`gate_failed`（含 `summary, lines[]`）。

#### 当前模型

| 方法 | 路径 | 响应 |
|---|---|---|
| GET | `/api/settings/model/current` | `ok, current, models[{name,size,mtime}], old[...], classes{count, missing_meta[{id,name,missing[]}]}` |

`missing_meta` 检查 `classes.json` 中每类的 `shape_cn` 与 `height_mm`。

### 2.8 错误码汇总

| 码 | 来源 | 含义 |
|---|---|---|
| 200 | 视觉/流程/通讯/完整 | 业务成功或 `{"ok": false}` 领域失败 |
| 302 | `GET /?t=` | 口令正确，种 Cookie |
| 400 | 通用 / 设置 | 参数错误、未知字段、格式不合法 |
| 401 | 通用 | 需要口令 |
| 404 | 通用 / 设置 | 未知路径、暂存文件不存在 |
| 409 | 设置 | 比赛程序运行中、任务冲突、正在转换、无运行任务 |
| 411 | 设置 | 上传缺少 `Content-Length` |
| 413 | 设置 | 上传超过 1 GB |
| 500 | 通用 / 设置 | 内部异常、脚本启动失败、ssh-keygen 失败 |
| 507 | 设置 | 磁盘空间不足 |

## 3. 消息 topic

无。`webui` 不接入 `MessegeCenter` 总线，也不发布 topic。通讯页的数据来自 `communication` 客户端属性 `latest_status` 与原始收发回调。

## 4. 配置文件

| 路径 | 读/写 | 用途 |
|---|---|---|
| `tools/.web_token` | 读/写 | 6 位数字网页口令；不存在时生成，`chmod 600` |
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
| `IS_WEB_TOKEN` | 空 | 网页口令，优先级高于 `tools/.web_token` |
| `IS_WEB_HOST` | `0.0.0.0` | `--host` 默认值 |
| `IS_VISION_CONFIG` | `vision_config.json` | 相机/ROI/白平衡写入目标 |
| `IS_CALIB_CONFIG` | `vision/calib_config.json` | 通讯页独立限位检查时的配置路径 |
| `IS_COMPILE_HOST` | 空 | 设置页只读展示的环境变量（`env_override`），不写入配置文件 |
| `IS_SSH_BATCH` | 空 | 设置页子进程设为 `1`，让 SSH 加 `BatchMode=yes` |

## 5. 命令行

`webui` 无独立入口，由 `tools/vision_tool.py web` 启动。影响网页调试台的参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `--port` | `8090` | 监听端口 |
| `--host` | `$IS_WEB_HOST`，否则 `0.0.0.0` | 监听地址 |
| `--no-auth` | 关 | 关闭口令；同网段任何设备可操作 |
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
- `SettingsDebug` 依赖 `tools/convert_model.py` 的 `current_model_path()`、`load_remote_cfg()`、`remote_probe()`；约定退出码 `3` 表示门禁不通过。

## 7. 不一致

- `webui/__init__.py` 的包说明称调试台为「视觉/流程/通讯/完整 四节」，并称 `pages.py` 是「三节页面」；实际导航有 5 项（含「设置」），`pages.py` 提供 4 个页面（`/comm`、`/flow`、`/run`、`/settings`）。
- `webui/screen.py` 的 `/screen` 页面由 `UI/run_page.py` 在 :8088 返回；:8090 只有 `/screen.png`，没有 `/screen`。
- `webui.base.token_ok()` 与 `tools/vision_tool.py::H._authed()` 是两份重复的口令校验；生产路由只用 `_authed()`，`token_ok()` 仅被 `webui/test_webui.py` 使用。
- `webui/comm_debug.py` 文档串称「替代 `debug/communication_debug/app.py`」，该目录在当前仓库已不存在。
- `webui/settings.py` 的 `COMPETITION_LOCK` 是硬编码常量 `/tmp/is_competition.lock`，不读 `IS_COMPETITION_LOCK`；视觉侧其它模块支持该环境变量。调试台启动检查同样硬编码此路径。
- `--force` 只绕过启动时的比赛锁检查，不绕过设置页写操作的 `409`。


## 白基准空间地图接口（2026-12-17）

新增 `GET /api/wb/map`、`POST /api/wb/map/config`、`POST /api/wb/map/build`、`POST /api/wb/map/load`，由视觉页“相机”面板调用，共享 `VisionService` 实现。写操作沿用本调试台认证和请求校验，不接收地图路径；建图要求显式 `empty_confirmed=true`，不触发 Scan/流程计划或机械臂动作。参数应用/保存与地图采集/持久化分离，失败保留旧图，地图是否生效以状态 `active/reason` 为准。

颜色采样必须与实际空间校正域一致，并记录地图身份；地图、强度或成像域改变后，不混用旧样本生成阈值。地图缺失/失配时不得把原图标为已校正。完整服务、失效和持久化语义见 [vision/INTERFACE.md](../vision/INTERFACE.md) 的“白基准空间地图”节；现场参数和操作见 [调参文档.md](../调参文档.md) 第6.2节。
