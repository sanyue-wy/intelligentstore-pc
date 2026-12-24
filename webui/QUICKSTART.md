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

## 5. 完整调试

1. 打开 `/run`。
2. 「开始完整流程」：后台线程循环「扫描 → 执行一件」，默认最多 20 件。
3. 「暂停 / 停止」置停止标志；「急停」直接发 `send_estop()`。
4. 页面布局与比赛执行页一致：状态/计时/完成数、相机画面、大屏预览、自检、本轮分拣（序号/货物/置信/盒/结果/用时）、料盒与告警、流程/错误日志；另保留「当前目标 (调试)」。
5. 「刷新自检」手动刷新自检清单；开始完整流程时也会自动刷新一次。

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
