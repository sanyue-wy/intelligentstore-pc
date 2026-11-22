# 交接文档：新模型 best_1121.pt 的 BPU 转换（未完成部署，待决策）

> 日期：2026-11-21　|　作者：ZCode　|　状态：**转换链路已全部打通并修复两个工具 bug；候选 .bin 已编译并实测质量良好；量化门禁未通过（有数据证明是误伤）；部署方式需要人工拍板**
>
> 交接目标：看完第 2 节知道现状，看完第 7 节选一条路执行（每条都是一条命令），其余是证据和坑，不想看可以跳过。

---

## 1. 任务背景

- 新训练模型：笔记本 `C:\Users\19149\Desktop\train7\weights\best.pt`（train7）
- 按 README §5 / tools/GUIDE §1 流程：`.pt` 拷入 `vision/models/` → 板上 `./convert.sh` → 一条命令完成 .pt → ONNX → 笔记本远程编译 BPU .bin → 板上验证 → 达标部署
- 笔记本编译机：`19149@192.168.52.163`（Windows OpenSSH，免密钥匙在 `tools/.convert_ssh/id_ed25519`），WSL 发行版 **Ubuntu-22.04**，`hb_mapper 1.24.3`（pip 版 rdkx5-yolo-mapper，装在 `~/.local`）

### 新模型档案（权威，已用 torch.load 验证）

| 项 | 值 |
|---|---|
| 板上文件 | `vision/models/best_1121.pt` |
| MD5 | `5f7798c62211980e09a8570048d7782b`（与笔记本 train7/weights/best.pt 完全一致，已核对） |
| 指纹(脚本) | `1f58417fa11a61ad` |
| 类别数 | **8，纯形状**：tetrahedron, hollow_cube, cylinder, regular_hexagonal_prism, triangular_prism, triangular_pyramid, hemisphere, cone |
| 训练策略 | 符合"只训形状、颜色交给 HSV"的新方案（旧模型 best_1027 是 23 类颜色+形状） |

---

## 2. ⚠️ 当前板上状态（交接时，最重要）

**`vision/models/` 里没有部署任何新产物，但 `best_1121.pt` 已经在里面。** 程序选模型规则 = "以最新的 .pt 为准"，于是现在：

1. 视觉程序会**临时用 best_1121.pt 走 ultralytics CPU 推理**（很慢，自检原话："临时直接用 .pt (CPU, 很慢)"）；
2. 更糟：`vision/classes.json` 还是**旧 23 类**（类别同步被设计成"部署判定通过后才执行"），8 类新模型的输出会映射到旧类名 → **检测标签全是错的**；
3. 好在**相机当前离线**（`/dev/video0` 打不开），比赛程序实际跑不了视觉，所以这个坏状态暂时没有实际危害——但在收尾之前**不要跑比赛/扫描流程**。

> 结论：板上处于"中间态"，必须执行第 7 节三条路之一收尾。旧模型 `best_1027_640x480.bin`（23 类，可用）原封未动。

---

## 3. 已完成的工作（按时间）

| # | 做了什么 | 结果 |
|---|---|---|
| 1 | 核对 `vision/models/best_1121.pt` 与笔记本 train7 的 best.pt MD5 | ✅ 一致，无需重拷 |
| 2 | 第一次 `./convert.sh` | ❌ 远程编译连不上：`WSL_E_DISTRO_NOT_FOUND` |
| 3 | 排查：笔记本 `wsl -l -v` 显示发行版名是 **Ubuntu-22.04**（默认发行版竟是 docker-desktop），而 `tools/convert_config.json` 里写的是 `Ubuntu` | 修正配置 `wsl_distro: "Ubuntu-22.04"` |
| 4 | 第二次 `./convert.sh` | 笔记本编译**成功**（`Convert to runtime bin file successfully!` `CVT_BUILD_OK`），但取回 .bin 报 **"not a gzip file"** |
| 5 | 排查取回失败：`convert_model.py` 的 `remote_run(capture=True)` 把 stderr 合并进 stdout；Windows OpenSSH 每次调 `wsl` 都会往 stderr 打一条 UTF-16 的"localhost 代理"警告 → 污染了取回的 tar.gz 二进制流。手工实测：正确引号下 tar 流首字节 `1f 8b 08 00`（正常 gzip），警告确实只出现在 stderr | **修复脚本**（见第 5 节 bug#1） |
| 6 | 单元测试 `python3 -m unittest tools.test_convert_model` | ✅ 39 个全过 |
| 7 | 第三次 `./convert.sh`（修复后） | ✅ 全链路首次跑通：编译→取回→板上 BPU 加载验证。但**量化门禁不通过**，按设计未部署（退出码 3） |
| 8 | 第四次 `--cal-type mix` | cosine 略升（bbox 0.9772→0.9821 等），仍 < 0.99；未部署 |
| 9 | 第五次 `--cal-type mix --int16` | 结果与第四次**逐位相同** → 证实 pip 版工具链**静默忽略** `set_all_nodes_int16`（见第 6 节坑#4） |
| 10 | 给脚本加 `--per-channel` 参数（官方支持的量化方式），第六次 `--cal-type mix --per-channel` | 编译日志确认 `per_channel : True` 被接受，但指标**依旧逐位不变** → 对本模型/该工具链无效果；未部署 |
| 11 | 写临时诊断脚本（stdin 进容器，未落盘）：候选 .bin vs ONNX 逐框对比前 10 张现场图 | **框定位质量优秀**（见第 6 节证据） |
| 12 | 检查相机、classes.json、视觉自检 | 相机离线；classes.json 8↔23 不匹配（第 2 节）；顺带记录了一批板上遗留问题（第 10 节） |

六次运行完整日志在 `/tmp/convert_1121*.log`（**重启会丢**，关键数据都摘进了本文档）。

---

## 4. 门禁失败数据（三次有效尝试一致）

| 输出头 | run3 default | run4/5/6 mix(±int16/per-channel) | 门禁 |
|---|---|---|---|
| cls_s8 / s16 / s32 | 0.9995 / 0.9990 / 0.9989 | 0.9996 / 0.9991 / 0.9994 | ≥0.99 ✅ |
| **bbox_s8** | 0.9772 | **0.9821** | ≥0.99 ❌ |
| **bbox_s16** | 0.9642 | **0.9763** | ≥0.99 ❌ |
| **bbox_s32** | 0.9481 | **0.9636** | ≥0.99 ❌ |
| BPU/ONNX 一致率 | 5/15 = 0.333 | 7/21 = **0.333** | ≥0.85 ❌ |
| BPU 帧耗 | 15.1 ms | 12.0~15.1 ms | — |

注意：cosine 表里的 **s8/s16/s32 是特征图 stride（8/16/32，对应 80×60/40×30/20×15 网格），不是量化位宽**，别看混。

### 诊断证据（为什么说门禁是"误伤"）

候选 .bin 与 ONNX 在前 10 张 `records/scans/raw` 图上逐框对比（conf≥0.35，同类匹配）：

| 指标 | 数值 | 含义 |
|---|---|---|
| 同类框最佳 IoU | **mean 0.970，median 0.975，min 0.938，100% ≥ 0.7** | 量化后**框定位几乎无损** |
| 框中心漂移 | mean 0.9px，max **2.9px** | 对分拣（托盘坐标→机械臂）完全够用 |
| 置信度偏移 | mean 0.120，max 0.159 | 集中在阈值附近的临界目标上 |
| BPU 多出 10 框 | conf 0.40~0.71 | 全是 ONNX 侧刚好 <0.35 的**临界检测**（同一批物体反复出现） |
| ONNX 多出 4 框 | conf 0.36~0.49 | **全部是同一个假框**：`(512,0,545,18)` 画面顶边被裁切的 "hemisphere" 垃圾框——BPU 反而抑制了它（量化立功） |

一致率 0.333 的算法是 `hit/max(lenA,lenB)`：每个"一边有一边无"的临界框都算 miss。**真正框对上的 7 个全部命中。**

### 深层原因：验证图是旧时代的

`records/scans/raw` 里 300 张图全是 **11 月 2 日（旧 23 类模型时期）** 的扫描图。新 8 类模型在其中多张图上 conf≥0.35 检测数为 0（ONNX=0），对拍无从谈起。校准图（199 张）也来自同一批。**也就是说：校准/验证数据对新模型毫无代表性，这才是门禁数字难看的根本原因。**

---

## 5. 修复的工具 bug（已改，**未 git commit**）

都在 `tools/convert_model.py`（另 `tools/convert_config.json` 改了 `wsl_distro`，`vision/models/best_1121.pt` 是新文件）：

1. **`remote_run()` stderr 污染取回流**（根因 bug）：`capture=True` 时原来 `stderr=subprocess.STDOUT`，Windows+wsl 的 UTF-16 警告会混进 tar.gz 二进制流 → "not a gzip file"。改为 `stderr=subprocess.PIPE`，并在取回失败信息里附 stderr 尾部 200 字符方便排查。**不修这个，Windows 编译机永远取不回 .bin。**
2. **新增 `--per-channel` 参数**：YAML 模板加 `per_channel: {True|False}` 行。本模型实测无效果（见坑#4），但参数保留，未来换 OE Docker 版工具链（`--compiler docker`，仅 x86）时可能有用。

改完都跑过 `tools.test_convert_model`（39 过）。**建议下一位先 `git add tools/convert_model.py tools/convert_config.json && git commit` 把这两个修复固化**，`best_1121.pt` 是否入库自己定（`.gitignore` 目前没排除它）。

---

## 6. 坑与经验（按痛的程度排序）

1. **`wsl_distro` 必须与笔记本 `wsl -l -v` 完全一致**。这台笔记本发行版叫 `Ubuntu-22.04`，默认发行版是 docker-desktop（Stopped）。配错时报 `WSL_E_DISTRO_NOT_FOUND`，而且被 Windows 的 UTF-16 乱码包着，极难认。IP 也注意：配置里现在是 `192.168.52.163`，笔记本是 DHCP，换网络后要改。
2. **Windows OpenSSH→wsl 的 stderr 有杂音**（每次执行都打 localhost 代理警告，UTF-16）。任何二进制管道（tar 流）绝不能 merge stderr——已修；自己手工 ssh 调试时也要注意别 `2>&1`。
3. **ssh 穿 Windows cmd 的引号**：板侧脚本的命令不能含双引号和 `$`（脚本已处理）；自己手工测试要用 `'wsl -d Ubuntu-22.04 -e bash -lc "..."'` 这种外单内双，否则 cmd 会剥引号导致 `ls 不是内部或外部命令`。
4. **pip 版 rdkx5-yolo-mapper 1.24.3 静默忽略 `set_all_nodes_int16`**：日志里 `The specified model compilation optimization parameters: []` 是铁证；全 site-packages grep 不到任何 `all_nodes` 实现。写法本身没错（官方 rdk_model_zoo 的 workflow.py 对 X5 int16 就是往 `optimization:` 追加同一个逗号串）。`per_channel` 被接受但指标不变。**别在这台工具链上再试 int16/per-channel，纯浪费时间。**
5. **`--force` 会全量重转**（reuse 条件含 `not a.force`，且 models/ 里没有带 manifest 的 onnx），一次约 15~20 分钟（ARM 导出 1~3min + 上传 + 笔记本 checker/量化/编译 ~8min + 取回 + 板上验证）。
6. **`verify_bin` 用的是 `records/scans/raw` 排序后的前 10 张 = 最旧的图**（`sorted()` 升序 + `[:10]`）。就算相机回来新采了图，**旧图不挪走，验证还是用 11 月 2 日的旧图**。正确做法见第 8 节。
7. **往 `vision/models/` 放新 .pt 的那一刻，系统就切到"CPU 跑新 pt + 旧 classes.json 错标签"的中间态**（选模型只认最新 .pt，类别同步却要等部署通过）。以后换模型要么一口气转完，要么接受中间态别跑流程。
8. cosine 门禁 0.99 对 YOLOv8 int8 的 **bbox/DFL 原始输出张量**非常严格，0.96~0.98 是常见水平（cls 头 0.999+ 才是常态）。当初阈值定 0.99 时没有 bbox 头的实测参照。
9. 相机现在离线（`/dev/video0` 打不开，V4L2 报错）。采图、颜色重标、参考点验证都做不了。
10. `hb_mapper` 只有 x86_64 版，X5（ARM）不能本地编译——这就是必须依赖笔记本的原因；笔记本不在线时脚本会停在 ONNX（退出码 4）。
11. 板上容器的编译/验证都在 docker 容器 `intelligentstoring` 内跑（宿主 BPU 运行库挂载），`./convert.sh` 自动处理，不用手动 `docker exec`。

---

## 7. 收尾三选一（每条都已核对过代码路径，命令可直接执行）

### 方案 A：`--force` 强制部署 BPU（个人推荐，证据在第 4 节）

```bash
cd /root/Desktop/1/pc_test_stm\ -\ 2/pc_test_stm
./convert.sh --force        # ~15-20 分钟；绕过 cosine/一致率门禁，但 .bin 装不上仍会拦
```

- 效果：`best_1121_640x480.bin/.onnx/.json` 写入 `vision/models/`，**classes.json 自动同步成新 8 类**，data.yaml 同步，旧模型归档 `models/old/`；BPU 12~15ms/帧。
- 风险：临界置信度漂移 ~0.12（低置信目标时有时无）→ 由"低置信/重叠先抖料重扫"逻辑兜底；执行页「一键重启」生效。
- 部署后**必须**做第 9 节的 classes.json 元数据补全。

### 方案 B：只部署 ONNX（CPU 推理，类别也会同步）

```bash
./convert.sh --onnx-only    # 几分钟；无 bin 时 cosine/一致率不参与判定，会正常落盘
```

- 效果：模型结果与方案 A 完全一致，但走 CPU（预计 0.5~2 s/帧），**对 15 秒无动作结束的赛规有风险**。适合"先把类别/流程理顺，BPU 之后再战"。

### 方案 C：回退旧模型（最保守）

```bash
mkdir -p tools/build/stash && mv vision/models/best_1121.pt tools/build/stash/
# 重启比赛程序或执行页「一键重启」→ 自动回到 best_1027_640x480.bin（23 类，与现有 classes.json 匹配）
```

- 新模型和全部候选产物都还在 `tools/build/`，随时可以再战。

---

## 8. 相机回来后的"正路"（不 force、让门禁真正通过）

1. **先轮转旧扫描图**（不然校准/验证继续用旧图，见坑#6）：
   ```bash
   mkdir -p records/scans/raw_old_23class
   mv records/scans/raw/* records/scans/raw_old_23class/     # 旧图留作回归参考
   ```
2. 现场摆好新方案的货物（8 种形状、多种摆放/数量/污渍变体），采图：
   ```bash
   python3 tools/vision_tool.py capture --count 60    # 换几轮摆法，越多越好（上限 200）
   ```
   有余力再做 `dataset/hard_cases/<类名>/` 放难例（脚本会优先抽、尽量每类覆盖）。
3. 重转：`./convert.sh --cal-type mix`（mix 是实测最优校准法）。新图有代表性后，**一致率大概率上去**（现在的 7/21 里一大半是旧图上"ONNX 检测数为 0"造成的）；bbox cosine 能否到 0.99 不保证，到不了就在数据面前决定 force 或调 `convert_config.json` 的 `cosine_min`（配置文件自带说明，优先级：命令行 > 环境变量 > 配置文件）。
4. 想验证我的诊断是否复现：`--dry-run` 只读打印选图/覆盖/判定，不动文件、不编译。

---

## 9. 部署成功后必做（无论 A/B 方案）

1. **补 classes.json 元数据**（README §5.4）：8 个新类逐个填 `shape_cn`（中文名）、`height_mm`（真实高度，现在全是占位 30mm，影响视差补偿/抓取精度）；`hollow_cube` 是薄壁件记得 `"thin_wall": true`。
2. **颜色页重标 HSV**：类名从"颜色+形状"变成纯形状后，颜色维度全靠 HSV，换到 `./is.sh web` 颜色页每色点 2~5 个货物重新生成。
3. 执行页「一键重启」或重启比赛程序生效，然后 `python3 tools/vision_tool.py check` + 状态页 Scan 实拍验证。
4. `./is.sh precheck` 赛前自检。

---

## 10. 顺带发现的板上遗留问题（非本次引入，建议排期）

| 问题 | 自检原话/表现 | 影响 |
|---|---|---|
| 标定质量不达标 | `fit_quality FAIL: 平均重投影误差 4.40mm > 2.0mm; 单点最大 8.77mm > 4.0mm` | 抓取精度，**比赛前必须重标或修** |
| 参考点未盖章 | `ref_points: 有 4 个参考点但缺 ref_points_fp 指纹`（当前应为 d44676ddb60c，确认后 `python3 -m vision.gates --seal`） | 门禁提示 |
| 成像未锁定 | `exposure_us/gain_db/wb_kelvin 为 null`（自动曝光/白平衡下颜色阈值会漂） | 相机页锁定后写回 |
| 机械臂限位未配 | `robot_limits_mm=null` | 不拦截越界坐标 |
| 相机离线 | `/dev/video0` 打不开 | 一切采图/标定 blocked |
| **工程根目录 12 个 core dump 共 ~7GB** | `core.3944` ~ `core.85990`（10/28~11/1 崩溃残留） | 占空间，确认无用后 `rm core.*` |

---

## 11. 路径速查

| 东西 | 位置 |
|---|---|
| 新 .pt | `vision/models/best_1121.pt`（MD5 5f7798c62211980e09a8570048d7782b） |
| 候选产物（都齐了，可直接看） | `tools/build/best_1121_bayese_640x480_nv12/`：`model.onnx`、`config.yaml`、`calib_data/`(199)、`hb_mapper_checker.log`、`hb_mapper_makertbin.log`（cosine 表在日志尾部）、`bpu_model_output/best_1121_bayese_640x480_nv12.bin`、`new.bin` |
| 远程编译 job（笔记本） | `~/rdk_convert/best_1121_bayese_640x480_nv12/`（WSL Ubuntu-22.04 内，含编译日志） |
| 免密钥匙 | `tools/.convert_ssh/id_ed25519`（→ 19149@192.168.52.163） |
| 转换配置+门禁阈值 | `tools/convert_config.json`（`wsl_distro` 已修正为 Ubuntu-22.04） |
| 旧模型（现役可用） | `vision/models/best_1027.pt` + `best_1027_640x480.bin/.onnx/.json`（23 类） |
| 旧扫描图（待轮转） | `records/scans/raw/`（300 张，2026-11-02，旧 23 类时代） |
| 本次六次运行日志 | `/tmp/convert_1121*.log`（重启即失，关键内容已摘入本文档） |

---

## 12. 一页总结

- 链路修好了：**WSL 发行版名**和 **stderr 污染 tar 流**两个 bug 是环境/工具问题，已修，以后换模型不会再踩。
- 新模型候选 .bin **编译成功、板上加载成功、框定位实测优秀**（IoU 0.97 / 漂移 ≤3px / 15ms 帧）。
- 门禁红灯的主因是**校准/验证图全是旧 23 类时代的图**，其次是 0.99 的 bbox cosine 阈值对 int8 偏严、一致率算法对临界框苛刻。
- 下一位：第 7 节三选一收尾（推荐 A，一条命令）；相机回来后走第 8 节正路可让门禁真正变绿；部署后第 9 节四件事必做。
