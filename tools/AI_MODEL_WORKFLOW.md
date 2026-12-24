# AI 模型管理工作流手册

`:8090/settings` 网页设置页仅保留「查看并切换板上已转换 `.bin` 模型」功能；其余转换、导入、审批、板端验证、上线与回滚流程仍通过 `tools/model_cli.py` 执行。

## 1. 硬约束

- **比赛锁期间禁写**：`/tmp/is_competition.lock` 存在时，所有写操作都会被底层 `tools/model_candidates.py` 拒绝（退出码 `1`，`ok: false`）。严禁绕过。
- **`.pt` 禁止放入 `vision/models/`**：训练权重仅放暂存区 `tools/build/incoming/`。
- **强制顺序**：`approve --confirm-diff` → `validate` → `promote`。未经验证或回归集门禁未通过不得上线。
- **`--deploy` 已停用**：转换命令只产出候选，不会自动部署到现役目录。
- **上线后必须重启视觉进程**：`promote` / `rollback` 返回 `restart_hint`，按提示执行 `./is.sh restart`（或重启对应服务）使新模型生效。
- **JSON 输出契约**：除 `convert` 外，所有子命令只在 stdout 输出单个 JSON 对象，进度/底层日志走 stderr。

## 2. 路径 A：从 `.pt` 训练权重转换

1. 查看现役模型与编译配置：
   ```bash
   python3 tools/model_cli.py status
   ```
2. 若 `convert_config.remote.remote` 为空，先配置远程编译机（按需加 `--install-remote`）：
   ```bash
   python3 tools/model_cli.py convert -- --setup-remote 用户名@IP --install-remote
   ```
3. 将权重放到 `tools/build/incoming/best.pt`，启动转换（自动设置 `IS_SSH_BATCH=1`）：
   ```bash
   python3 tools/model_cli.py convert -- tools/build/incoming/best.pt --candidate-only --calib <校准图目录>
   ```
4. 按退出码处置（见第 4 节）。成功后记录候选 ID，转入路径 B 第 3 步继续审批、验证与上线。

## 3. 路径 B：从候选 `.zip` 包验收上线

1. 检查状态与比赛锁（`competition_lock` 必须为 `false`）：
   ```bash
   python3 tools/model_cli.py status
   ```
2. 导入候选 ZIP（根目录须含 `model.bin`、`model.onnx`、`meta.json`，可选 `report.json`）：
   ```bash
   python3 tools/model_cli.py import /path/to/candidate.zip
   ```
3. 检查候选类别与现役差异 `diff`：
   ```bash
   python3 tools/model_cli.py inspect <cid>
   ```
4. 检查回归/难例集统计；若带框回归图不足，先从已有扫描记录或本地图片采集（不连相机）：
   ```bash
   python3 tools/model_cli.py dataset stats
   # 第一步：仅预览检测框与类别
   python3 tools/model_cli.py dataset capture --kind regression --recording <文件名>
   # 第二步：核对后带 --labels 保存（数组长度必须等于检测框数）
   python3 tools/model_cli.py dataset capture --kind regression --recording <文件名> --labels '["类别A","类别B"]'
   ```
   也可用 `--image <本地图片路径>` 替代 `--recording`，或加 `--candidate <cid>` 用候选 ONNX 预览。
5. 核对差异后批准（必填 `--confirm-diff`；如需改类别表，先准备 JSON 文件再传 `--classes-json`）：
   ```bash
   python3 tools/model_cli.py approve <cid> --confirm-diff --reviewer AI助手
   # 如需修改类别元数据：
   python3 tools/model_cli.py approve <cid> --confirm-diff --classes-json reviewed_classes.json --reviewer AI助手
   ```
6. 执行板端验证（BPU/ONNX 一致率、100 帧性能、独立回归集门禁）：
   ```bash
   python3 tools/model_cli.py validate <cid>
   ```
   退出码为 `0` 且 JSON `ok: true` 方可上线。`--force` 仅跳过 cosine/consistency 门禁，不可跳过回归集或 `.bin` 加载检查。
7. 原子上线并备份现役模型（无 `--force`）：
   ```bash
   python3 tools/model_cli.py promote <cid>
   ```
8. 按返回的 `restart_hint` 重启视觉进程，然后做一次扫描验证。
9. 若上线后出现异常，用 `promote` 返回（或 `status` 列出）的 `backup_id` 回滚并再次重启（也可在 `:8090/settings` 点切换，同样需重启比赛程序与调试台）：
   ```bash
   python3 tools/model_cli.py rollback <backup_id>
   ```
10. 废弃的未上线候选可删除（已上线候选保留作审计不可删）：
    ```bash
    python3 tools/model_cli.py delete <cid>
    ```

## 4. 退出码表

| 退出码 | `convert`（`convert_model.py`） | `model_cli` 其它子命令 |
|---|---|---|
| `0` | 成功 | 成功 |
| `1` | 通用失败 | 业务失败（如比赛锁、状态不符、`CandidateError`） |
| `2` | 参数错误 | 参数错误（如缺少 `--confirm-diff`） |
| `3` | 门禁失败或校准图不足 | `validate` 门禁失败 |
| `4` | 远程编译机连不上，ONNX 已落盘 | — |

## 5. 关键路径

- 远程编译与门禁配置：`tools/convert_config.json`
- 现役模型与元数据：`vision/models/`（`model.bin`、`model.onnx`、`model.json`、`ACTIVE.json`）及 `vision/classes.json`
- 历史备份：`vision/models/old/<backup_id>/`
- 训练权重暂存区：`tools/build/incoming/`
- 候选工作区：`tools/build/candidates/<cid>/`
- 回归/难例集：`dataset/regression`、`dataset/hard_cases`

## 6. 未覆盖操作（改用命令行）

- **远程 SSH 密钥生成**：原网页按钮已移除，需手动运行 `ssh-keygen -t ed25519 -f tools/.convert_ssh/id_ed25519` 并安装公钥至编译机。
- **取消运行中的转换任务**：直接 `Ctrl+C` 或结束对应 `convert_model.py` 子进程。
