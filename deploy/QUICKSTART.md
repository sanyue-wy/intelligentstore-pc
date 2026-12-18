# deploy/ 快速操作

## 常用操作

### 1. 上板更新（保留现场文件）

```bash
cd "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
BK=/root/is_field_backup_$(date +%F_%H%M%S).tgz
tar czf "$BK" vision/calib_config.json vision/classes.json vision/models/ \
  tools/.web_token records/ deploy/.bpu_bridge.args 2>/dev/null

git status
git fetch origin && git checkout main && git pull --ff-only
```

### 2. 更新后校验（不启动业务）

```bash
bash -n is.sh start_competition.sh convert.sh deploy/*.sh && echo "shell OK"
docker exec intelligentstoring bash -lc 'cd /app && python3 -m unittest \
  vision.test_vision vision.test_vision_gates MessegeCenter.test_bus moniter.test_monitor \
  communication.test_comm UI.test_ui webui.test_webui tools.test_convert_model'
```

### 3. 调试模式

```bash
./is.sh web --arm        # 连下位机；不连用 ./is.sh web
# Ctrl+C 结束本次网页进程；退出后容器不保留该调试服务
# 浏览器 http://<板子IP>:8090；口令见启动日志或 tools/.web_token
```

### 4. 比赛模式

```bash
./is.sh stop
./start_competition.sh   # 待机 → 按启动键；执行页 http://<板子IP>:8088
# 开机自启：./is.sh race on；关闭：./is.sh race off
```

### 5. 容器/依赖恢复（幂等）

```bash
sudo deploy/provision_intelligentstoring.sh          # 恢复
sudo deploy/provision_intelligentstoring.sh --check-only
sudo deploy/provision_intelligentstoring.sh --recreate   # 重建并保留旧容器
```

### 6. 迁移到 BPU 容器（一次，10~20 分钟，需联网）

```bash
sudo deploy/bpu_doctor.sh
sudo ./is.sh migrate
```

### 7. 回滚

```bash
cd "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
git checkout main
# 需要时回到旧提交：git reset --hard <旧HEAD>
tar xzf /root/is_field_backup_XXXXXXXX.tgz -C "/root/Desktop/1/pc_test_stm - 2/pc_test_stm"
./is.sh stop && ./is.sh web
```

## 验收方法

```bash
sudo deploy/is_health.sh          # 10 项全绿
sudo deploy/is_health.sh --json   # 机器可读
./is.sh status                    # 容器 Running，进程存在
systemctl status intelligentstoring --no-pager
```

- `:8090` 能登录、五节导航可点、视觉页出图。
- `:8088` 自检表正常、相机小窗有画面、`/screen` 全屏只读。
- 日志目录有当日文件，`logrotate` 规则生效。

## 故障速查表

| 现象 | 原因 | 处理 |
|---|---|---|
| 容器不存在 / `import cv2` 失败 | 容器被删或依赖缺失 | `sudo deploy/provision_intelligentstoring.sh` |
| BPU 推理变慢（每帧几百 ms） | 宿主 BPU 库未挂载 | `sudo deploy/bpu_doctor.sh`；`sudo ./is.sh migrate` |
| 物理屏黑屏 / 自动黑屏 | framebuffer/DPMS 被改 | `sudo deploy/is_boot_guard.sh` |
| `:8090` 打不开 | 容器没跑 / 端口被占 | `./is.sh status`；`./is.sh stop` 后重开 |
| `:8756` 打不开 | `x5_remote` 未启动 | `systemctl status x5_remote`；`curl 127.0.0.1:8756/healthz` 期望 200 |
| 磁盘快满 | 日志/journal 占用 | `is_health.sh`；`logrotate -vf /etc/logrotate.d/intelligentstoring`；`journalctl --vacuum-size=200M` |
| 比赛程序崩溃 | 异常退出 | `start_competition.sh` 自动拉起；退出码 75 为「一键重启」 |
| 更新后现场参数丢失 | 误用 `git clean -fdx` | 从备份 tgz 恢复；以后不要 clean |

原理见 `ARCHITECTURE.md`，脚本/单元/端口契约见 `INTERFACE.md`。
