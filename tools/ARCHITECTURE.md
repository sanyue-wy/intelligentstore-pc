# tools 工具链架构

> 更新：2026-12-06。当前维护总入口见 [技术文档](../技术文档.md) 与 [调参文档](../调参文档.md)。本次合并了旧架构文档中重复且已过期的直接部署流程；旧原文保留在维护归档中。

## 1. 职责与边界

工具链负责训练入口、模型转换/候选导入/验证/显式上线、视觉调试台、标定辅助、回放与数据集回归。运行时分拣属于 UI，推理/几何属于 vision，HTTP路由契约属于 webui，协议属于 communication。工具链不能在比赛过程中修改生产模型。

## 2. 当前模块

| 文件 | 职责 |
|---|---|
| `convert_model.py` | PT导出、ONNX对拍、校准、选择编译方式、门禁计算、登记候选；保留旧纯逻辑辅助函数以兼容测试 |
| `model_candidates.py` | 候选状态、类别审批、比赛/修改/生产锁、事务安装与恢复、ACTIVE/备份管理 |
| `candidate_import.py` | 受限ZIP导入、元数据与ONNX结构校验、清除上游板端结论 |
| `candidate_validation.py` | 当前板BPU/ONNX一致性、100帧引擎基准、带标注回归 |
| `model_dataset.py` | 数据集/标签读取、一对一匹配、precision/recall/IoU及报告 |
| `vision_tool.py` | web/check/capture/bench/regress/detect/camera/roi等CLI与HTTP总分发 |
| `test_convert_model.py` | 纯门禁与临时文件回归测试，不是实际编译或运动验收 |
| `test_model_dataset.py` | 临时标注数据集与上线门禁测试 |
| 其余标定/训练脚本 | 保持原功能；不因本轮未调用而认定无用 |

## 3. 两条入口汇合为候选状态机

```text
PT → ONNX导出及对拍 → 校准 → 本地/容器/远端BPU编译 ─┐
外部标准ZIP → 成员/大小/路径/模型结构校验 ─────────┤
                                                   ↓
  converted → 人工修订与审批 → approved → 本板验证 → validated
                                                   ↓
             当前门禁及指纹重核 → 显式promote → 事务安装/备份
                                                   ↓
                         安排重启观察；异常时显式restore
```

转换器主链只登记候选，不调用旧 `apply_decision` 直接覆盖生产，也不自动同步生产类别。`--candidate-only` 表达默认行为；部分旧参数保留兼容，不能据此推断旧自动部署链仍在运行。

`convert.sh` 在宿主检测到运行中的容器后会进入 `/app` 调用转换器；CONTAINER可覆盖容器名。配置的编译机、WSL和数据应受控；本文件不公布账号、地址或令牌。

## 4. 数据与证据

- `tools/build/incoming`：上传输入，不是生产目录。
- `tools/build/convert_jobs`：转换任务状态与日志。
- `tools/build/candidates/<id>`：模型、meta、类别提案、state、report，promoted候选保留审计。
- `dataset/hard_cases` 与 `dataset/regression`：困难样本/标注回归；用途不同。
- `vision/models/old/<backup_id>`：可恢复生产备份，不清作临时目录。
- `vision/models/ACTIVE.json`：磁盘激活记录，不保证进程已重载。

外部ZIP只允许根目录model.bin/model.onnx/meta.json及可选report.json；拒绝重复路径、多余成员和软链接。导入后上游验证不能直接用于本板上线。

## 5. 门禁与事务不变量

1. 比赛锁存在时禁止修改候选或生产；mutation锁协调多入口，production锁保证模型与类别一致读取。
2. 类别顺序与模型names一致；审批绑定revision和文件hash，编辑后旧审批/验证失效。
3. 无框不算BPU/ONNX自动一致；独立标注回归不足不能当合格。
4. 上线重算当前规则，不能只看stage；旧no_dataset报告不能满足今天新增的回归门限。
5. 上线先备份并校验，使用staging/事务日志和异常恢复，类别与ACTIVE最后安装。
6. 不通过force、降低阈值或手工覆盖绕过审批/板端/回归条件。
7. 事务未完成时视觉拒绝读不一致的生产组合；不要手删事务文件“修复”。

现值：calib 20–200张、cosine≥0.99、一致率≥0.85、标注回归至少20张、precision/recall≥0.90、mean_iou≥0.50。详细优先级、实际配置和测量边界见调参文档。

## 6. 调试、标定与测试

视觉调试和标定通过web页签；不存在独立calib/color子命令的说明不要沿用。只读静态门禁是 `python3 -m vision.gates --json`；seal会写指纹，需现场确认。

本次离线回归：`tools.test_convert_model` + `tools.test_model_dataset` 共48项，1项失败（mean_iou浮点严格相等断言）。未运行完整系统回归、实际编译、板端候选重验或机械臂验收。完整技术依据及遗留问题见根技术文档。
