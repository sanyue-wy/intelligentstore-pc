# webui/ 快速操作

## 1. 启动调试台

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
./is.sh web                 # 只开调试台，不连下位机
./is.sh web --arm           # 同时连接下位机（标定可「点哪去哪」）
./is.sh web --port 8090     # 改端口
./is.sh web --no-auth       # 关闭口令（不建议）
./is.sh start               # 与 ./is.sh web 等价
```

浏览器打开 `http://<板子IP>:8090`。启动日志会打印 6 位口令；也可查看 `tools/.web_token`，或用 `IS_WEB_TOKEN=xxxx ./is.sh web` 固定口令。

比赛程序运行时 `/tmp/is_competition.lock` 的 PID 存活，调试台默认拒绝启动（退出码 2）。先 `./is.sh race off` 或 `./is.sh stop`；确需并存加 `--force`。

## 2. 五个页面

| 页面 | 路径 | 用途 |
|---|---|---|
| 视觉调试 | `/` | 实时画面、扫描、标定、托盘、畸变、颜色、相机、大屏预览 |
| 流程调试 | `/flow` | 扫描一次、规划一次、执行一件、抖料、重置 |
| 通讯调试 | `/comm` | 串口连接/Mock、发送命令、查看状态帧与收发日志 |
| 完整调试 | `/run` | 一键循环执行完整流程（Mock + 合成相机可离线） |
| 设置 | `/settings` | 远程编译机、模型上传、转换任务、当前模型 |

顶栏「大屏预览」打开 `/screen.png`。全屏只读大屏 `/screen` 属于比赛执行页 :8088。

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

## 6. 设置页：换模型

### 6.1 配置远程编译机

1. `/settings` → 「远程编译机」。
2. 填 `用户名@IP`、类型（`windows` 或 `linux`）、WSL 发行版、SSH 端口、远程目录、初始化命令。
3. 填门禁阈值：余弦下限、一致率下限、校准图最少/最多张。
4. 「保存」。

### 6.2 安装 SSH 公钥

1. 点「生成 / 查看公钥」。
2. 按返回的命令安装：
   - Windows 管理员：写入 `C:\ProgramData\ssh\administrators_authorized_keys` 并修权限。
   - Windows 普通账户：写入 `$env:USERPROFILE\.ssh\authorized_keys`。
   - Linux：`ssh-copy-id -i tools/.convert_ssh/id_ed25519.pub -p <端口> <用户名@IP>`。
3. 点「测试连接」，看到 `connected=True`。

### 6.3 安装编译环境

点「安装编译环境」：执行 `convert_model.py --setup-remote --install-remote`，进度和日志在「任务进度与日志」。

### 6.4 上传并转换

1. 「导入模型」选 `.pt` 上传；文件进入 `tools/build/incoming/`，不会直接进 `vision/models/`。
2. 在暂存表选中文件。
3. 选模式：`完整 (ONNX + BPU .bin)` 或 `仅 ONNX`。
4. 可选：校准类型 `default/max/kl/mix`、per-channel、int16、校准图目录、输出名、不同步 `classes.json`、dry-run、`--force`。
5. 「开始转换」；「任务进度与日志」显示 `[n/N]` 进度、日志、结论。
6. 需要中止点「取消」：先 SIGTERM，3 秒后 SIGKILL。

完整模式要求远程编译机连接测试通过；仅 ONNX 不要求。`--force` 绕过余弦/一致率门禁，但 `.bin` 装不上仍会拦截。

### 6.5 查看当前模型

「当前模型」卡片显示当前使用的模型、`vision/models/` 与 `vision/models/old/` 文件列表、类别数、缺 `shape_cn` 或 `height_mm` 的类别。

## 7. 验收

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
python3 -m unittest webui.test_webui webui.test_settings
```

通过标准：

- 全部 `OK`。
- 浏览器打开 :8090 出现口令页，输入 `tools/.web_token` 后进入视觉页。
- `/comm` 点 Mock 后状态帧刷新，发送 `clear` 返回 ACK。
- `/flow` 扫描能出目标，规划能选中，执行一件返回结果。
- `/settings` 能保存远程配置、上传 `.pt`、启动转换并看到日志。
- 比赛程序运行时设置页写操作返回 409。

## 8. 故障速查

| 现象 | 原因 | 处理 |
|---|---|---|
| 调试台启动即退出，提示比赛程序运行 | 比赛锁 PID 存活 | `./is.sh race off` 或 `./is.sh stop`；或加 `--force` |
| 打开页面只有口令框 | 未带 Cookie 或口令错误 | 输入启动日志中的 6 位数字；或 `cat tools/.web_token` |
| 同网段其它设备打不开 | `--host` 绑到 `127.0.0.1` | 用默认 `0.0.0.0` 或设 `IS_WEB_HOST=0.0.0.0` |
| `/comm` `/flow` `/settings` 404 | `webui` 导入失败 | 看启动日志「调试台附加章节不可用」 |
| 通讯页「通讯客户端不可用」 | `create_comm_client()` 失败 | 检查 `communication` 依赖与串口权限 |
| MOVE 被拒绝 | 坐标越界 | 看返回的 `limit` 与三套坐标，改目标 |
| 上传失败 400 | 不是 `.pt`、文件头不对、上传中断 | 换有效 `.pt` 重传 |
| 上传失败 507 | 暂存盘空间不足 | 清理 `tools/build/incoming/` |
| 转换启动失败 409 | 已有任务在跑 | 等结束或先取消 |
| 转换结论 `gate_failed` | 余弦/一致率门禁不通过 | 换模型或确认后 `--force` |
| 探测连接失败 | 公钥未安装 | 按「生成 / 查看公钥」的命令安装 |
| 设置页保存返回 409 | 比赛程序正在运行 | 停止比赛程序后再改 |
