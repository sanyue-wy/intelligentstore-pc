# 智能分拣装置 · 上位机（RDK X5）

2027 工创「智能+」赛道 **智能分拣** 赛项。装置把托盘里的货物识别、分类，用机械臂放进 6 个储物盒，高亮屏逐件显示序号、货物名称、图片、分拣成功总数量。本工程是 RDK X5 上的上位机：视觉（YOLOv8 + BPU）、坐标标定、比赛流程、下位机通讯、信息处理中心、监控、部署和工具链。

## 当前维护文档（2026-12-12）

- [技术文档](技术文档.md)：当前架构、新增候选工作流、配置归属、事务与证据边界。
- [调参文档](调参文档.md)：现场参数现值、调参顺序、模型/回归验收与安全限制。
- [工程整理记录](工程整理记录.md)：历史文档、重复安装代码及旧配置副本的可恢复归档清单。
- [快速使用](QUICKSTART.md)：日常入口；各模块 INTERFACE.md 保留协议细节。

当前落盘为 8 类纯形状 `model.bin`，激活 id `6cdfa879`（2026-12-06 14:05:52+08:00）。落盘版本不证明既有进程已重载；历史候选报告 `regression=no_dataset` 不满足新增严格回归验收。视觉静态 debug 门禁为 6 通过/5 提醒，仍需完成锁成像、参考点确认、真实物高及限位。

旧交接资料已审阅；可复用的模型转换路线、量化排障、视觉试错与验收边界已提炼至[技术文档第 10 节](技术文档.md#10-历史技术路线与试错经验截至-2026-12-06-的记录)。原始交接和临时归档于 2026-12-12 删除。原调参 PDF 保留作历史静态材料，新增功能以以上 Markdown 与当前代码为准。

## 1. 赛规 ↔ 工程

| 赛规（现场初赛） | 本工程 |
|---|---|
| 调试剩 30s 停止调试、开电源进入待机 | 开机即启动、自检、模型预热，停在待机（`./is.sh race on` 开机自启） |
| 裁判下令后一键启动，只有一次机会 | USB 单键 / GPIO 键 / 执行页「开始」，只认待机后的第一次按键 |
| 不能触碰笔记本、不能遥控 | 比赛程序启动时关闭调试台；执行页只有 开始/停止/急停/一键重启 |
| 形状、颜色、信息完全一致才放同一盒，6 个盒，每盒 ≤4 件 | category = 形状\|颜色\|信息 永久映射到盒；超限告警 |
| 每件放好后显示 序号、名称、图片、成功总数，显示完才能分拣下一件 | 大屏推送并确认后才扫描下一件 |
| 15s 没有动作或没有显示 → 本轮结束 | 主循环 9s 动作看门狗先抖料；单件超时 12s；信息处理中心 12s 预警、15s 记违规 |
| 分错盒扣分，用时短优先 | 低置信度 / 重叠先抖料重扫；可选提前扫描下一件 |
| 两次运行取最好 | 再按一次启动键开始第二次运行，盒子和计数清零；每轮复盘报告 `records/runs/` |

## 2. 模块

```
             UI/ 比赛流程: 待机 → 启动键 → 扫描 → 选件 → 分盒 → 抓放 → 大屏 → 下一件
                │ scan()                 │ sort_one()             │ update_status()
          ┌─────▼──────┐          ┌──────▼──────┐          ┌──────▼──────┐
          │  vision/   │          │communication│          │   高亮屏     │
          │ YOLO+BPU   │          │ USB CDC 32B │          │ :8756 服务  │
          │ 托盘坐标系  │          └──────┬──────┘          └─────────────┘
          └─────┬──────┘                 │
                │ 心跳/目标               │ 状态 (调试台经 router)
          ┌─────▼────────────────────────▼─────┐   race/*   ┌──────────────┐
          │ MessegeCenter/ 信息处理中心           │◀──────────│ UI/run_report │
          │ 总线 + RaceLedger 赛规复核            │──告警────▶│ moniter/ 监控 │
          └─────────────────────────────────────┘           └──────────────┘
   tools/ : 一键模型转换、内参标定、训练      deploy/ : 容器、BPU 挂载、systemd、运维
   webui/ : 统一网页调试台 :8090 (视觉/流程/通讯/完整/设置) ; 比赛执行页 :8088
```

| 模块 | 一句话 | 文档 |
|---|---|---|
| `vision/` | YOLOv8（BPU > ONNX > .pt）+ HSV 颜色 + 精定位 + 多帧融合；像素→托盘坐标→机械臂 | [接口](vision/INTERFACE.md) · [架构](vision/ARCHITECTURE.md) · [快速](vision/QUICKSTART.md) |
| `UI/` | 待机/启动键/执行页/看门狗/风险评估/复盘报告 | [接口](UI/INTERFACE.md) · [架构](UI/ARCHITECTURE.md) · [快速](UI/QUICKSTART.md) |
| `communication/` | 32 字节定长帧，ACK 重发，任务闭环 | [接口](communication/INTERFACE.md) · [架构](communication/ARCHITECTURE.md) · [快速](communication/QUICKSTART.md) |
| `MessegeCenter/` | 消息总线 + 按赛规复核每轮分拣信息 | [接口](MessegeCenter/INTERFACE.md) · [架构](MessegeCenter/ARCHITECTURE.md) · [快速](MessegeCenter/QUICKSTART.md) |
| `moniter/` | 心跳看门狗、资源、告警 | [接口](moniter/INTERFACE.md) · [架构](moniter/ARCHITECTURE.md) · [快速](moniter/QUICKSTART.md) |
| `tools/` | `./convert.sh` 一键转模型、`vision_tool.py` 命令行、标定、训练 | [接口](tools/INTERFACE.md) · [架构](tools/ARCHITECTURE.md) · [快速](tools/QUICKSTART.md) |
| `webui/` | 统一网页调试台 :8090（视觉/流程/通讯/完整/设置） | [接口](webui/INTERFACE.md) · [架构](webui/ARCHITECTURE.md) · [快速](webui/QUICKSTART.md) |
| `deploy/` | 容器、BPU 挂载、systemd、日志、故障速查 | [接口](deploy/INTERFACE.md) · [架构](deploy/ARCHITECTURE.md) · [快速](deploy/QUICKSTART.md) |

> 目录名 `MessegeCenter`（Message）、`moniter`（monitor）是已知拼写错误，贯穿全部 import，保留原样，不要改名。

## 3. 目录

```
convert.sh  is.sh  start_competition.sh  Dockerfile
vision/         视觉: service / detector / yolo_engine / yolo_detector / calibration / tray /
                color_calib / gates / limits / cameras/
                配置: vision_config.json  classes.json  calib_config.json  models/
UI/             比赛流程: run_competition / planner / controller / display_ui / start_trigger /
                run_page / run_report / precheck
communication/  下位机通讯
MessegeCenter/  信息处理中心: bus / topics / race / router
moniter/        监控
tools/          convert_model / vision_tool / calib_intrinsics / train
deploy/         provision / bpu_bridge / bpu_doctor / is_health / systemd
webui/          统一网页调试台 (pages / flow_debug / comm_debug / settings / static)
records/        运行时生成: scans/(每次扫描) runs/(每轮报告)
```

## 4. 测试

```bash
for m in vision.test_vision vision.test_vision_gates MessegeCenter.test_bus moniter.test_monitor \
         communication.test_comm UI.test_ui webui.test_webui tools.test_convert_model; do
  python3 -m unittest $m
done
# 无硬件全流程
ALLOW_MOCK=1 USE_SYNTHETIC_CAM=1 START_SOURCES=auto ONESHOT=1 EXPECTED_TOTAL=3 \
  python3 UI/run_competition.py
```

本次仅重跑 `tools.test_convert_model` 与 `tools.test_model_dataset`：48 项、1 项失败（mean_iou 浮点严格相等断言）。上面的完整模块列表不是本次全部通过的声明；无硬件全流程也未运行。

## 5. 已知遗留

- 通讯 32 字节帧没有 CRC；重发换新 SEQ，下位机按 SEQ 去重失效，ACK 丢失时命令可能执行两次（比赛路径用绝对槽位 `GOTO_SLOT` 与任务闭环，影响有限）。ACK 用 `ack>s && ack-s<500` 模糊匹配。
- 消息总线默认同步分发，与 `MessegeCenter/interfaces.py` 契约不符；赛前不改默认值。
- 监控预置 communication / message_center / coordinator 三个模块，但只有视觉发心跳，比赛程序也没启动 `MonitorService`：只是没覆盖，不会误报。
- 上层用到的契约外属性：`client.latest_status`、`vision.detector.engine`、`detect_multi/detect_fast`，换后端时要一并实现。
- `x5_remote.service` 空载时持续占用约 6.5% 单核（大屏每秒重绘），属另一套交付物，未修。

## 6. 需要真机确认

- 宿主 `hbm_runtime` / `hobot_dnn` 挂载与实板推理；新流程须显式验证候选，不能把转换成功当成生产已切换或板端一致性验收。
- Windows OpenSSH → WSL `hb_mapper` 编译链路。
- 海康相机、灯光、白色托盘检测（外围黑边）、GPIO/USB 启动键、物理大屏、机械臂完整闭环。
- 托盘参考点和点哪去哪误差。
- 视觉现场验收（步骤见 `vision/QUICKSTART.md`）：
  - 锁成像：曝光/增益/白平衡三项非 null，重跑不变；锁参后重做颜色采样。
  - 内参畸变：一键校正看格线误差（≤0.3px 时提示无需校正）；完整多角度标定 RMS <0.5px 为好。
  - 参考点：9 点、非共线、比例 0.97–1.03、平均 ≤2mm、最大 ≤4mm。
  - 量高度：每类实测 `height_mm`，最高件按 40mm 校核。
  - 三档 h 分辨测试，反推 `proj_h_mm`。
  - 信息链先通，再置 `require_info=true`。
  - 填限位：越界拦截、空盘可区分、闭区间。

## 7. 待人工确认

- 当前落盘模型及类别已核对为 8 类；仍需核对运行中进程是否已加载这一版本，以及新增带标注回归门禁是否完成验收，见技术文档。
- 相机当前是否离线（`/dev/video0` 打不开），以及现场相机型号。
- 现场标定是否仍处于「未闭环」：成像未锁、参考点未盖章、限位未填、`proj_h_mm` 未定。
- 配置中的受控远程编译机是否在线；换网络后核对 `tools/convert_config.json`。当前 `wsl_distro=Ubuntu-24.04`，不能照搬历史 Ubuntu-22.04 指引。
- 物理大屏 `x5_bigscreen.service`、`x5_remote.service` 是否按预期在运行。
- 「一键重启约 10 秒回到待机」「`PREFETCH_STAGE` 每件省 0.3~0.5s」来自代码注释，未实测。

## 8. 快速使用

日常操作、调试台五节、现场调参顺序、换模型两条路径、比赛当天流程和快捷命令，见 [QUICKSTART.md](QUICKSTART.md)。
