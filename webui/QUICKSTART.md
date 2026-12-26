# webui/ 快速操作

## 1. 启动调试台

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
./is.sh web                 # 只开调试台，不连下位机
./is.sh web --arm           # 同时连接下位机（标定可「点哪去哪」）
./is.sh web --port 8090     # 改端口
./is.sh start               # 与 ./is.sh web 等价
```

浏览器直接打开 `http://<板子IP>:8090`，无需口令（仅限可信调试网络使用；`--no-auth` 参数已废弃，保留兼容占位）。

比赛程序运行时 `/tmp/is_competition.lock` 的 PID 存活，调试台默认拒绝启动（退出码 2）。先 `./is.sh race off` 或 `./is.sh stop`；确需并存加 `--force`。

## 2. 五个页面

| 页面 | 路径 | 用途 |
|---|---|---|
| 视觉调试 | `/` | 实时画面、扫描、标定、托盘、畸变、颜色、相机、大屏预览 |
| 流程调试 | `/flow` | 扫描一次、规划一次、执行一件、抖料、重置 |
| 通讯调试 | `/comm` | 串口连接/Mock、发送命令、查看状态帧与收发日志 |
| 完整调试 | `/run` | 一键循环执行完整流程（Mock + 合成相机可离线） |
| 设置 | `/settings` | 仅查看并切换板上已转换的 `.bin` 模型 |

顶栏「大屏预览」打开全屏只读大屏 `/screen`（每 1.2s 自动刷新，:8090 与比赛执行页 :8088 均提供）；`/screen.png` 是单张快照。

## 3. 通讯调试

1. 打开 `/comm`。
2. 「刷新」枚举串口；选端口后「连接」，或点「Mock 模拟」。
3. 看「实时状态帧」：状态、忙、急停、报警、取件位、坐标、`res_flags`、`res_stage`、储物槽、链路年龄。
4. 发送命令：`clear / estop / cancel / permit / grip_open / grip_close / z_up / z_down / tray_shake / tray_home / storage_step / storage_slot / poll / move`。
5. 「收发日志」显示 TX/RX 原始帧十六进制。

MOVE 发送前会做越界检查；越界直接拒绝，不产生下行帧。

## 4. 流程调试

1. 打开 `/flow`。
2. 「扫描一次」→ 识别结果表。
3. 「规划一次」→ 选中件、原因、料盒汇总、告警。
4. 「执行一件」→ 未连接时自动用 MockSTM32。
5. 「抖料」「重置」分别调托盘抖动与清空状态。

## 5. 正式比赛执行界面（`/run`）

1. 正式比赛启动：`./is.sh web --arm`（通过 SSH 启动时建议用 `nohup` / `tmux` 或板上本地终端，避免 SSH 断开导致子进程退出），浏览器打开 `http://<板子IP>:8090/run`。
2. `--arm` 正式模式下禁止自动退回 `MockSTM32`：若下位机未连接，`/run` 顶栏显示红色「下位机: 未连接」，点击开始或重新开始直接报错；在 `/comm` 重连串口后无需重启进程即可开跑。
3. 「开始完整流程」为续跑语义：暂停 / 停止后再点开始，保留现有盒号绑定、分拣表、完成件数、累计计时与槽位缩略图；`max_items` 表示本次启动最多再分几件。
4. 「刷新重新开始」：弹窗确认后先等待旧 `FlowFull` 线程退出，再清空缓存、槽位计数、分拣表、告警、缩略图与日志并立即开始新一轮（不断开串口与相机，无需重启 `./is.sh web --arm`）。**点击前请先清空 6 个储物盒并放好新一轮货物**，以免软件盒号与实物不一致。
5. 右侧「分拣大屏（与装置屏一致）」为 4 行 × 7 列（序号/名称/图片/数量 × 1~6 号盒），与视觉页「大屏」标签共用 `/static/screen_grid.js`（仅运行中高亮），并与物理屏 `:8756`、`/screen.png` 同步为同一份 4×7 画面。
6. 底部「流程 / 错误」支持「复制全部日志」「仅复制错误 / 告警」（兼容局域网非 HTTPS，自动降级 `execCommand('copy')`）以及「暂停日志刷新」（且拖选文字期间自动跳过 DOM 重绘）。
7. 备注：`is.sh` 帮助文字中的「比赛模式下会被自动关闭」指原 `:8088` 比赛锁逻辑，与当前 `:8090/run` 正式比赛用法存在口径差异；本次未修改 `is.sh`，且 `/run` 运行期间 `/comm`、`/settings` 与视觉页写操作仍可用（由现场规范控制）。

## 6. 模型转换与更换

设置页 `/settings` 只用于查看并切换板上已转换的 `.bin` 模型（切换后需同时重启比赛程序与 `:8090` 调试台，无热重载）；转换、导入、审批、验证、上线仍用 `tools/model_cli.py`，完整操作步骤与退出码见 [`../tools/AI_MODEL_WORKFLOW.md`](../tools/AI_MODEL_WORKFLOW.md)。

## 7. 验收

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
python3 -m unittest webui.test_debug_http tools.test_model_cli
python3 -m unittest webui.test_webui
```

通过标准：

- 浏览器打开 :8090 直接进入视觉页（无需口令）；跨站 POST 返回 403。
- `/comm` 点 Mock 后状态帧刷新，发送 `clear` 返回 ACK。
- `/flow` 扫描能出目标，规划能选中，执行一件返回结果。
- `python3 tools/model_cli.py status` 输出合法 JSON；比赛锁存在时写操作返回退出码 1。

## 8. 故障速查

| 现象 | 原因 | 处理 |
|---|---|---|
| 调试台启动即退出，提示比赛程序运行 | 比赛锁 PID 存活 | `./is.sh race off` 或 `./is.sh stop`；或加 `--force` |
| 同网段其它设备打不开 | `--host` 绑到 `127.0.0.1` | 用默认 `0.0.0.0` 或设 `IS_WEB_HOST=0.0.0.0` |
| `/comm` `/flow` `/run` 404 | `webui` 导入失败 | 看启动日志「调试台附加章节不可用」 |
| 通讯页「通讯客户端不可用」 | `create_comm_client()` 失败 | 检查 `communication` 依赖与串口权限 |
| MOVE 被拒绝 | 坐标越界 | 看返回的 `limit` 与三套坐标，改目标 |
| POST 返回 403 | 跨站同源保护拦截 | 从调试台原页面发起请求 |
