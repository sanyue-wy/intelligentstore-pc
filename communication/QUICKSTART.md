# communication/ 快速操作

## 常用操作

### 1. 无硬件联调（仿真下位机）

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
python3 - <<'PY'
from communication import create_comm_client
c = create_comm_client()
assert c.connect_mock()
print(c.latest_status)
print(c.execute_sorting_task_ex(1, 40.0, -12.5, timeout_s=12.0).success)
c.disconnect()
PY
```

### 2. 连接真实下位机

```bash
export STM_PORT=/dev/ttyACM0      # 不设则自动扫描
python3 - <<'PY'
from communication import create_comm_client
c = create_comm_client()
print("connected:", c.connect_auto(fallback_mock=False))
print("link alive:", c.is_link_alive, "age(s):", c.link_age_s)
st = c.read_status(1.0)
print(st.state_desc, st.cur_x_mm, st.cur_y_mm, st.error_desc)
c.disconnect()
PY
```

### 3. 网页调试（推荐）

```bash
./is.sh web
# 浏览器打开 http://<板子IP>:8090 → 「通讯调试」
# 口令：启动日志里的 6 位数字，文件 tools/.web_token
```

页内可：枚举/连接/断开串口、启动仿真、JOG、夹爪、托盘、储物盘、发送 32B Hex、查看收发报文与 `HostStatus`。

### 4. 跑一次完整分拣（真实硬件）

```bash
python3 - <<'PY'
from communication import create_comm_client
c = create_comm_client()
c.connect_auto(fallback_mock=False)
r = c.execute_sorting_task_ex(task_id=1, target_x_mm=40.0, target_y_mm=-12.5, timeout_s=12.0)
print(r.success, r.is_grip_fail, r.is_aborted, r.message)
c.disconnect()
PY
```

### 5. 固件不置 `RES_FLAGS.PICK` 时启用兜底

```bash
export PERMIT_FALLBACK=1            # 默认就是 1
export PERMIT_ARRIVE_TOL_MM=5.0     # 到位容差
export PERMIT_STABLE_S=1.0          # 稳定判定
export PERMIT_MIN_ELAPSED_S=0.5     # 最小耗时
```

## 验收方法

```bash
python3 -m unittest communication.test_comm communication.test_permit_fallback
```

- 全部 `OK`。
- 真实链路：`is_link_alive=True`，`link_age_s < 1.0`，状态帧 20Hz 刷新。
- 发 `send_clear()` 返回 `True`（收到 ACK）。
- `execute_sorting_task_ex` 能走完 `PICK → PERMIT → DONE|OK`；抓空时 `is_grip_fail=True`。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 连不上串口，`connect_auto` 降级成 mock | 下位机未接入 / 无 `/dev/ttyACM*` / `STM_PORT` 指错 | 查 `ls /dev/ttyACM* /dev/ttyUSB*`；设 `STM_PORT`；`client.environment_report()` 看扫描结果 |
| 有状态帧但坐标越界，下位机回 `参数超限` | `vision/calib_config.json` 不存在，未标定，识别坐标不可信 | 先完成视觉标定（见 `../vision/QUICKSTART.md`）；标定后重跑 |
| 机械臂一直「移动中」，12s 超时，等不到 `0x04` | 固件未置 `RES_FLAGS.PICK`，或未标定导致目标非法 | 先确认已标定；仍无 `0x04` 时启用 `PERMIT_FALLBACK=1`，并把固件问题反馈固件方 |
| `GOTO_SLOT` 无 ACK，储物盘不动 | 固件未实现储物盘 ACK | 用通讯页手动发 `GOTO_SLOT` 复核；确认后按固件问题处理 |
| 网页通讯页误报「通讯客户端不可用」 | 旧版 `/api/comm/state` 在无状态帧时返回 `Infinity`，JSON 解析失败 | 已修复（`webui/base.py`、`comm_debug.py`、`pages.py`、`tools/vision_tool.py`）；更新代码即可 |
| 命令偶发执行两次 | 32B 帧无 CRC，重发换新 SEQ，下位机去重失效 | 比赛路径用绝对槽位与任务闭环；固件侧计划同 SEQ 重发 + 精确 ACK |
| 串口中途断开 | USB 松动 / 下位机复位 | `is_link_alive` 变假；重新 `connect_auto()` |

排障原则：先用通讯页确认「有 ACK、有 20Hz 状态帧、`0x04` 是否出现」，再判断是标定问题还是固件问题。原理见 `ARCHITECTURE.md`，接口见 `INTERFACE.md`。
