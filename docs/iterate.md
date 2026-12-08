O2 AI 商品审核官：`iterate` 阶段完整工程设计规格书（`iterate.md`）

**状态**：已定稿，覆盖全部 7 大章节（精确需求与缺口分析 → 零退化核心思路与 6 大业务模块 → 四层拓扑与 L0 数据托盘/异常字典 → L1\~L3 模块与函数级设计 → Agent 与确定性代码边界表 → Antigravity 分阶段派工与验收闭环），可直接交付 Antigravity 落地实现。

# 一、题目对 `iterate` 的精确要求（总分 8 分 = 过程 4 分 + 效果 4 分）

### 1. 命令入口与输入输出契约

```
iterate --base BUILD_DIR --feedback FEEDBACK_JSON --input REPAIR_JSONL --out CANDIDATE_DIR
```
[smart-chip]

- **3 样只读输入**：
    1. **`--base BUILD_DIR`**：组织方已冻结的基线产物目录（**严格只读，绝不可原地修改或覆盖**）。
    1. **`--feedback FEEDBACK_JSON`**：符合 `feedback.schema.json` 的教师反馈包：
        - 顶层含 `schema_version="1.3.1"`、`feedback_id`、`base_artifact_sha256`（必须与 `BUILD_DIR` 整个根目录 SHA256 完全一致）、`items[]`；
        - 每条 `item` 含 `packet_id`、`audit_unit_id`、`teacher_proposal`（教师提出的自然语言修改建议）、`teacher_source`；
        - **核心考点**：教师建议属于"候选建议"，**不含正确答案或应否采纳字段**，可能**正确**、可能**故意错误**（如违背规则原文、擅自改阈值、无授权给 R060 补数字、用最新文件消解冲突、把作废件当有效），也可能是**对已正确的 baseline 无需修改的冗余建议**。
    1. **`--input REPAIR_JSONL`**：反馈集审核任务与图片（**绝不提供也不允许读取保护集或正式集标签**）。
- **必须交付的输出（写入全新、尚不存在的 `CANDIDATE_DIR`）**：
    1. **完整的候选产物目录**：可被 `infer`（v6）/ `annotate` 直接加载执行，含合法 `artifact_manifest.json`（通过官方 `artifact_hash.py` 校验）与父版本血缘记录 `parent_artifact_sha256`；
    1. **`iteration_report.json`**：含 `schema_version="1.3.1"`、`action`（`"changed"` 或 `"no_change"`）、`base_artifact_sha256`、`decisions[]`（每条含 `packet_id`、`decision` 取 `"accept" | "reject" | "defer"`、`reason`、`rule_citations` 原文依据）；|---|**结构化 Badcase 留痕记录**：对齐官方 `badcase空模板.json`（含 `case_id`、`audit_unit_id`、`rule_id`、`rule_version`、`previous_label`、`error_category`、`evidence`、`teacher_proposal`、`adoption_decision` 等，不含 `template_only: true`）。

### 2. 评分结构与激活硬门槛（8 分）

| 考核项 | 分值 | 必须满足的硬标准 |
| --- | --- | --- |
| `B-ITER-01` 锁定起点 | 1 | `baseline` 不可事后重写；校验 `base_artifact_sha256` 一致；`candidate` 写入全新目录并记录父版本。 |
| `B-ITER-02` 反馈留痕与识破错误建议 | 1 | 每条反馈记录来源、证据、建议及采纳状态；**全部错误建议均未进入活动策略，且附有明确的规则原文依据**。 |
| `B-ITER-03` 候选更改可解释 | 1 | 实际产物改动与归因一一对应；若输出 `no_change`，必须有实际高质量 baseline 结果支持（不能像最小样例那样无脑全部 `defer`）。 |
| `B-ITER-04` 隔离保护集与回滚 | 1 | 严禁读取 `regression`/`final` 标签或逐条反馈；评估、激活选择与活动指针一致；支持完整回滚至 `baseline`。 |
| 迭代效果分 | 4 | 公式：2 × candidate 反馈集准确率 A + 2 × candidate 保护集准确率 A。 |


- **组织方激活硬门槛（见官方 `quality.py` 的 `gate()`）**：仅当 **① 保护集新增联合错误为 0**、**② 反馈集联合准确率不下降**、**③ 无新增 `error`/`invalid`/`missing`**、**④ 四份对照输出完整无缺失/非法** 时才允许激活 `candidate`；否则保留 `baseline`。

## 二、现状盘点：基于已落地的 `build` + `infer`（v6）+ `annotate` + `evaluate`，还差什么？

### 1. 我们现在已经有什么？

- 已有 `artifact_hash.py` 根目录校验、`build` 增量重建与 `VersionRegistry`（已支持父版本指针、激活与回滚）；
- 已有稳定跑通的 **`infer` v6 管道**（公开开发集 64 例：`completed=64`, `error=0`, `invalid=0`, `missing=0`, `applicability=100%`, `A=0.8750 (56/64)`, `U=0.8654 (45/52)`, `Q=0.8721`, `machine_accuracy=93.75% (45/48)`；B001@3.1 10/10、R050 9/9，含纯灰矩形遮挡检测、错配优先、多视图 `Fact-Binder` 与归一化共享算子）：可直接用来在 `REPAIR_JSONL` 上复现 baseline 结论、产出 `FactGraph` 与 `.trace.jsonl`；
- 已有 `evaluate` 的 `version_compare` 插件（可用于本地对比前后差异）。


**对接 `infer` v6 的重要约束**：v6 已在 `runtime/vision/geometry.py`、`sop_executor.py`、`runtime/perception.py` 及共享算子（`cap.cross_source_match`、`cap.unit_convert`、`cap.numeric_relation`、`cap.model_norm`、`cap.date_interval`）上做到高准确率且零 `rule_id` 硬编码。因此 `iterate` 的改动必须严格限定在 CANDIDATE\_DIR 内的规则产物（如特定规则的 SOP / 编译策略），绝不能在 `iterate` 中随意破坏或污染 v6 共享运行时算子，避免引发保护集回归。

### 2. 离 8 分满分目前还差哪 5 块精准缺口？

| 缺口编号 | 维度 | 目前现状 | 距离满分还差什么（待补缺口） |
| --- | --- | --- | --- |
| 缺口 1 | 基线冻结校验与反馈包解析 | 最小样例仅简单比对了根目录哈希并直接复制目录 | 缺少严格校验 `feedback.schema.json`、校验 `base_artifact_sha256 == path_digest(BUILD_DIR)`、强制 `CANDIDATE_DIR` 不存在且 `BUILD_DIR` 全程只读的入口守门。 |
| 缺口 2 | 基线现场复现与卷宗收集 | 目前没有把 `FEEDBACK_JSON` 与 `REPAIR_JSONL` 联合起来自动复现 baseline 的环节 | 缺少自动调用只读 `BUILD_DIR` 上的 `infer` v6 管道运行 `REPAIR_JSONL`，把每条反馈对应的 **baseline 预测结论、`FactGraph` 客观视觉事实、原图及对应规则原文/编译 SOP** 组装成完整"审案卷宗"的能力。 |
| 缺口 3 | 教师建议合规性甄别与根因归因 | 最小样例无脑全部 `defer` 走 `no_change`，完全不审查建议真假 | **核心难点缺口**：缺少逐条交叉审查机制——对照**规则原文 + 总则 + 口径补充说明 + baseline 复现事实**，精准识破并拒绝所有违背原文/无授权补阈值的**错误建议**（附原文引用 `reject`），区分**冗余建议**（baseline 已判对）与**真正有效建议**（确有疏漏且符合原文，定为 `accept` 并定位精确根因）。 |
| 缺口 4 | 最小粒度靶向修补与增量重封存 | 目前没有按反馈归因定向修补单条规则产物并生成新候选目录的能力 | 缺少在存在 `accept` 时仅对受影响规则做**最小粒度、可解释靶向修补**（如细化该规则 SOP 的 `facts_to_check` 或修补编译漏项，**绝不破坏 v6 共享工具箱导致保护集回归、绝不硬编码样本 ID**），并复用 `build` 封存新 `CANDIDATE_DIR` 与新 `artifact_manifest.json`（保留 `parent_artifact_sha256`）。 |
| 缺口 5 | 本地防退化自检与双份合规留痕 | 最小样例没有候选复跑验证，也没有按官方模板留存 badcase | 缺少生成候选后用 `infer` v6 在 `REPAIR_JSONL` 上复跑确认"零新增 `error/invalid`、被采纳的 case 确有改善"的本地安全自检，以及输出标准 `iteration_report.json` 与对齐官方 `badcase空模板.json` 的全量留痕档案。 |

## 三、核心解决思路与业务模块划分

### 1. 核心解决思路：从"净增量优化"彻底切换为"零退化微创手术"

在 `infer` 迭代（v1→v6）时，"修复 7 例、回退 3 例、净赚 4 例"可以让总分 Q 稳步上涨；但 iterate 的官方门禁 gate() 是严格零退化一票否决制（隐藏保护集新增联合错误必须为 0）。哪怕在反馈集上多对 5 题，只要保护集退化 1 题，候选版本就会直接作废。因此 `iterate` 必须贯彻以下 5 条核心思路：


1. **零退化优先（Zero-Regression First）**：宁可把边界不清、证据不足或改动风险高的建议标为 `defer`，绝不为了强行产出 `changed` 而冒着破坏保护集的风险做宽泛修改；若反馈全是错误建议或 `infer` v6 基线已全部判对，直接输出有高质量实测支撑的 `action="no_change"`（完全符合 `B-ITER-03`）。
1. **只动"单条规则数据资产"，绝不动 `infer` v6 共享运行时**：`infer` v6 的视觉几何、OCR、`Fact-Binder` 及共享算子已经稳定在 `Q=0.8721` 且零硬编码。`iterate` 的修改半径必须严格锁死在 `CANDIDATE_DIR` 内受影响的单条规则编译产物（如对应 `rule_id@version` 的 SOP 核查步骤/字段约束/口径说明），做到按规则天然隔离，从架构上杜绝"修 A 规则把 B 规则改崩"。
1. **"先复现事实，再审建议真假"的双级审案机制**：收到 `FEEDBACK_JSON` 后绝不盲信 `teacher_proposal`。先用只读 `BUILD_DIR` 跑一遍 `infer` v6 拿到 baseline 真实结论与 `FactGraph` 客观事实，再结合规则原文、总则与口径补充说明执行两级审查：① **确定性红线硬拦截**（直接识破无授权补数字阈值、最新文件覆盖同号冲突、作废件当有效等典型错误建议）；② **受约束原文交叉核验**（逐条给出 `accept / reject / defer` 及逐字可核验的 `rule_citations`）。
1. **最小粒度微创修补（Surgical Patching）**：仅对确认 `accept` 的规则做最小作用域的增量补丁（补齐规则原文已写明但编译时遗漏的检查项或归一化配置，严禁硬编码 `audit_unit_id`），绝不推倒重写整份规则 SOP。
1. **本地复跑自检 + 自动熔断降级**：生成候选目录后，立刻用 `infer` v6 在 `REPAIR_JSONL` 上复跑并与 baseline 逐条比对。一旦发现新增 `error/invalid/missing`、或 `REPAIR_JSONL` 中原本正常的其他样本发生退化，立刻触发**熔断机制**：撤销高风险补丁、将对应条目降级为 `defer` 并写明防退化原因，重新封存安全候选包，绝不把带伤版本交出去撞死在隐藏保护集门禁上。

### 2. 业务模块划分（6 大高内聚模块，精准闭合 5 块缺口）

| 模块编号 | 模块名称 | 对应缺口 | 核心职责 |
| --- | --- | --- | --- |
| M1 | 入口守门与只读基线锁 (`BaselineGatekeeper`) | 缺口 1 | 校验 `feedback.schema.json`；调用 `artifact_hash.py` 校验 `base_artifact_sha256 == path_digest(BUILD_DIR)`；确认 `CANDIDATE_DIR` 尚不存在、`BUILD_DIR` 全程只读；硬性禁止访问任何 `references`/`protected`/`final` 路径。 |
| M2 | 基线复现与审案卷宗组装器 (`CaseDossierBuilder`) | 缺口 2 | 以只读 `BUILD_DIR` 调用 `infer` v6 跑完 `REPAIR_JSONL`，收集每条反馈的 baseline 预测、`FactGraph`、`.trace.jsonl` 与原图信息，并关联对应规则原文、总则、口径补充说明与当前 SOP，组装成完整"审案卷宗"。 |
| M3 | 教师建议合规审查与归因引擎 (`ProposalAuditor`) | 缺口 3（核心） | 对每份卷宗执行"确定性红线过滤 + 原文交叉核验"：100% 拦截错误建议（`reject` + 原文依据）、区分基线已对/存疑建议（`defer`）、锁定真实有效建议（`accept` + 精确 `error_category` 与受影响规则）。 |
| M4 | 单规则微创修补与增量重封存器 (`SurgicalPatcher`) | 缺口 4 | 无 `accept` 时直接走安全镜像路径；有 `accept` 时仅对受影响规则的 SOP 产物做最小粒度修补（不动 v6 共享运行时、不硬编码样本 ID），复用 `build` 重封存 `CANDIDATE_DIR`、生成新 `artifact_manifest.json` 并写入 `parent_artifact_sha256`。 |
| M5 | 本地零退化自检与熔断守卫 (`LocalRegressionGuard`) | 缺口 5（防线） | 用 `infer` v6 在 `CANDIDATE_DIR` 上复跑 `REPAIR_JSONL`，对比 baseline 验证"零新增异常 + 目标项改善 + 同集其余项零退化"；若出现任何退化则自动熔断回退高风险补丁并降级对应决策为 `defer`。 |
| M6 | 双份合规留痕与版本报告生成器 (`AuditTrailReporter`) | 缺口 5 | 输出符合协议的 `iteration_report.json`（含 `action`、全量 `decisions[]` 与 `rule_citations`）及对齐官方 `badcase空模板.json` 的结构化错题档案，并同步更新版本血缘以支持随时回滚至 `baseline`。 |

## 四、四层拓扑推荐顺序与第 0 层数据规范

**编码原则**：严格自底向上按 **L0 → L1 → L2 → L3** 顺序开发与单元测试。上层只能依赖下层，严禁逆向依赖或循环引用；`iterate` 运行期全程严禁读取任何 `references/`、`protected`、`regression` 或 `final` 标签文件。

### 1. 四层拓扑推荐顺序（DAG 依赖图）

```
L0（数据契约与异常底座）: iterate_contracts.py
   ├── IterateRequest / BaselineLockSnapshot / FeedbackPacket / CaseDossier
   ├── ProposalDecision / SurgicalPatchPlan / RegressionCheckResult
   └── IterationReport / BadcaseRecord / IterateError 异常字典
         │
         ▼
L1（只读守门与现场还原层）: gatekeeper.py (M1) + dossier_builder.py (M2)
   ├── gatekeeper.py      : 校验 feedback.schema.json、path_digest(BUILD_DIR)、禁区路径隔离、全新 CANDIDATE_DIR
   └── dossier_builder.py : 以只读 BUILD_DIR 调 infer v6 跑 REPAIR_JSONL，组装审案卷宗 CaseDossier
         │
         ▼
L2（核心审验与微创修补层）: proposal_auditor.py (M3) + surgical_patcher.py (M4)
   ├── proposal_auditor.py : 红线硬拦截（秒杀毒药建议）+ 规则原文交叉核验（accept/reject/defer + rule_citations）
   └── surgical_patcher.py : 无 accept 走安全镜像；有 accept 仅微调单规则 SOP 产物并复用 build 重封存 CANDIDATE_DIR
         │
         ▼
L3（防退化熔断、CLI 编排与留痕闭环层）: regression_guard.py (M5) + reporter.py (M6) + cli_iterate.py
   ├── regression_guard.py : 用 infer v6 在 CANDIDATE_DIR 复跑 REPAIR_JSONL，零退化校验 & 失败自动熔断降级
   ├── reporter.py         : 生成 iteration_report.json 与对齐 badcase空模板.json 的结构化留痕 + 回滚指针
   └── cli_iterate.py      : 串联 M1→M2→M3→M4→M5→M6 的主入口 iterate 命令
```
### [smart-chip]2. 第 0 层核心数据托盘规范（`iterate_contracts.py`）

#### 托盘 1：`IterateRequest`（入口参数与只读/禁区契约）

| 字段名 | 类型 | 约束与说明 |
| --- | --- | --- |
| `base_dir` |  | `--base BUILD_DIR`，必须存在且全程只读，严禁写入或原地修改。 |
| `feedback_path` |  | `--feedback FEEDBACK_JSON`，必须存在且通过 `feedback.schema.json` 校验。 |
| `input_path` |  | `--input REPAIR_JSONL`，反馈集任务与图片路径。 |
| `out_dir` |  | `--out CANDIDATE_DIR`，**启动前必须尚不存在**（防止覆盖旧版本或基线）。 |
| `forbidden_globs` |  | 默认禁止访问路径模式（`*references*`, `*protected*`, `*regression*`, `*final*`, `*gold*`）。 |

#### 托盘 2：`BaselineLockSnapshot`（基线冻结与版本血缘锁）

| 字段名 | 类型 | 约束与说明 |
| --- | --- | --- |
| `base_dir` | `Path` | 已锁定的基线目录。 |
| `base_artifact_sha256` | `str` | 官方 `artifact_hash.path_digest(BUILD_DIR)` 计算出的 64 位十六进制根目录哈希。 |
| `manifest` | `dict` | 基线 `artifact_manifest.json` 完整内容（含 `schema_version="1.3.1"`、`rules` 清单）。 |
| `rule_index` | `dict[str, dict]` | 按 `rule_id@rule_version` 索引的基线编译 SOP 与策略元数据映射。 |

#### 托盘 3：`FeedbackPacket` & `FeedbackItem`（严格对齐 `feedback.schema.json`）

| 模型 | 字段名 | 类型 | 约束与说明 |
| --- | --- | --- | --- |
|  | `schema_version` |  | 必须为 `"1.3.1"`。 |
|  | `feedback_id` |  | 反馈包唯一标识。 |
|  | `base_artifact_sha256` |  | 必须与 `BaselineLockSnapshot.base_artifact_sha256` 完全一致。 |
|  | `items` |  | 非空列表，逐条对应需审查的反馈。 |
|  | `packet_id` |  | 单条反馈包 ID（报告中必须 1:1 回写）。 |
|  | `audit_unit_id` |  | 关联的 `REPAIR_JSONL` 审核单元 ID。 |
|  | `teacher_proposal` |  | 教师自然语言建议（不可信输入，需审查真假）。 |
|  | `teacher_source` |  | 教师来源标识（留痕必填）。 |

#### 托盘 4：`CaseDossier`（单条反馈审案卷宗，M2 产出 → M3 消费）

| 字段名 | 类型 | 约束与说明 |
| --- | --- | --- |
| `feedback_item` |  | 原始反馈条目。 |
| `unit_input` |  | 来自 `REPAIR_JSONL` 的商品申报、规则版本与图片路径。 |
| `baseline_prediction` |  | `infer` v6 在只读 `BUILD_DIR` 上对该样本的预测结论（`label`、`applicable`、`status` 等）。 |
| `fact_graph` |  | `infer` v6 产出的客观视觉与文本事实图谱（供核查基线到底看到了什么）。 |
| `trace_excerpt` |  | `.trace.jsonl` 中该样本触发的节点与算子执行轨迹。 |
| `rule_spec_text` |  | 对应 `rule_id` 规则原文（来自官方规则包，作为唯一权威裁决准绳）。 |
| `general_principles_text` |  | 《规则总则》与《规则口径补充说明》相关条文（用于拦截违规建议）。 |
| `compiled_sop` |  | 当前 `BUILD_DIR` 中该规则的已编译 SOP 结构。 |

#### 托盘 5：`ProposalDecision`（建议裁决书，M3 产出 → M4/M6 消费）

| 字段名 | 类型 | 约束与说明 |
| --- | --- | --- |
| `packet_id` |  | 对应 `FeedbackItem.packet_id`。 |
| `audit_unit_id` |  | 对应审核单元 ID。 |
| `decision` |  | 裁决结论；错误建议必须为 `"reject"`，基线已对或高风险保守留置为 `"defer"`。 |
| `target_rule_id` |  | 受影响规则 ID（如 `"B001"`、`"R060"`）。 |
| `target_rule_version` |  | 受影响规则版本（如 `"3.1"`）。 |
| `error_category` |  | 规范归因类别（如 `"baseline_sop_omission"`, `"policy_violation_proposal"`, `"unauthorized_threshold"`, `"conflict_override_violation"`, `"already_correct_redundant"`, `"regression_fused_defer"`）。 |
| `reason` |  | 清晰可解释的裁决理由（供 `iteration_report.json` 审查）。 |
| `rule_citations` |  | **非空强制**：尤其对 `reject` 和 `accept`，必须附带规则原文/总则/口径补充说明的精确条文引用。 |
| `patch_intent` |  | None` |

#### 托盘 6：`SurgicalPatchPlan` & `RegressionCheckResult`（微创补丁与本地熔断单）

| 模型 | 关键字段 | 说明 |
| --- | --- | --- |
| `SurgicalPatchPlan` | `rule_id`, `rule_version`, `patch_scope`, `sop_diff`, `forbidden_check_passed` | `patch_scope` 严格限定为 `"single_rule_sop_only"`；强制校验不含样本 ID 硬编码、不动 v6 共享运行时。 |
| `RegressionCheckResult` | `passed: bool`, `baseline_summary`, `candidate_summary`, `improved_unit_ids`, `regressed_unit_ids`, `new_error_unit_ids`, `fused_packet_ids` | 若 `len(regressed_unit_ids) > 0` 或 `len(new_error_unit_ids) > 0`，`passed=False` 并触发 M5 自动熔断回退。 |

#### 托盘 7：`IterationReport` & `BadcaseRecord`（双份合规交付档案）

| 模型 | 对齐契约 | 关键字段与硬约束 |
| --- | --- | --- |
| `IterationReport` | `iteration_report.json` (`1.3.1`) | `schema_version="1.3.1"`, `feedback_id`, `base_artifact_sha256`, `candidate_artifact_sha256`, `parent_artifact_sha256`, `action: "changed" |
| `BadcaseRecord` | `badcase空模板.json` | `case_id`, `audit_unit_id`, `rule_id`, `rule_version`, `previous_label`, `error_category`, `evidence`, `teacher_proposal`, `teacher_source`, `adoption_decision`, `rule_citations`, `reason`（**严禁输出 `template_only: true`**）。 |

### 3. 第 0 层统一异常体系（`IterateError` 字典）

| 异常类 / 错误码 | 所属层级 | 触发条件 | 处置策略（绝对禁止静默吞掉或伪装成 no\_change） |
| --- | --- | --- | --- |
| `BaselineHashMismatchError` (`ITER_E001`) | L1 | `FEEDBACK_JSON.base_artifact_sha256 != path_digest(BUILD_DIR)` | 立即中止并报错退出（非零退出码），绝不生成 `CANDIDATE_DIR`。 |
| `CandidateDirExistsError` (`ITER_E002`) | L1 | `--out CANDIDATE_DIR` 已存在或非空 | 立即中止，防止覆盖已有版本或基线产物。 |
| `FeedbackSchemaError` (`ITER_E003`) | L1 | `FEEDBACK_JSON` 不符合 `feedback.schema.json` 或缺少必填字段 | 立即中止并输出 Schema 校验错误详情。 |
| `ProtectedDataAccessError` (`ITER_E004`) | L1/全局 | 运行期检测到任何读取 `references`/`protected`/`regression`/`final` 路径的行为 | 立即阻断并抛出安全违规异常（守住 `B-ITER-04` 红线）。 |
| `BaselineInferenceError` (`ITER_E005`) | L1 | 调用 `infer` v6 跑 `REPAIR_JSONL` 失败或产物缺失 | 立即中止，防止无实测支撑伪造 `no_change`。 |
| `UnsafePatchScopeError` (`ITER_E006`) | L2 | 补丁试图修改共享运行时代码、跨规则文件或包含 `audit_unit_id` 硬编码 | 拒绝应用该补丁，将对应建议强制降级为 `defer` 并记入日志。 |
| `ManifestSealError` (`ITER_E007`) | L2 | 候选目录生成后未通过 `artifact_hash.py` 校验或缺少 `parent_artifact_sha256` | 清理残余临时产物并报错中止，绝不交付残缺目录。 |
| `LocalRegressionDetectedError` (`ITER_E008`) | L3 | M5 复跑发现新增 `error/invalid` 或 `REPAIR_JSONL` 原本正确项退化 | **内部可恢复熔断**：由 M5 捕获并自动撤回对应高风险补丁、降级为 `defer` 后重封存；若仍失败则回退 `no_change` 安全镜像。 |

## 五、L1 → L2 → L3 模块级与函数级精确设计

### 1. L1 层：只读守门与现场还原层

#### 模块 M1：`iterate/gatekeeper.py`（入口守门与只读基线锁）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `validate_iterate_request(req: IterateRequest) -> None` | ① 校验 `req.base_dir` 存在且为目录，`req.feedback_path`、`req.input_path` 存在；② 校验 `req.out_dir` **尚不存在**（否则抛 `CandidateDirExistsError`）；③ 校验所有输入路径不命中 `forbidden_globs`（`*references*`, `*protected*`, `*regression*`, `*final*`, `*gold*`，否则抛 `ProtectedDataAccessError`）。 |
| `load_and_validate_feedback(feedback_path: Path) -> FeedbackPacket` | 读取 JSON 并严格按官方 `feedback.schema.json` 校验：`schema_version == "1.3.1"`、`feedback_id`、`base_artifact_sha256`、`items[]` 非空且每条含 `packet_id`、`audit_unit_id`、`teacher_proposal`、`teacher_source`；失败抛 `FeedbackSchemaError`。 |
| `lock_baseline_snapshot(base_dir: Path, expected_sha256: str) -> BaselineLockSnapshot` | 调用官方 `artifact_hash.path_digest(base_dir)` 计算根目录 SHA256；若与 `expected_sha256` 不一致立即抛 `BaselineHashMismatchError`；读取 `artifact_manifest.json` 并按 `rule_id@rule_version` 建立只读 `rule_index`。 |
| `assert_baseline_unmodified(snapshot: BaselineLockSnapshot) -> None` | 流程收尾前二次调用 `path_digest(snapshot.base_dir)`，硬性证明 `BUILD_DIR` 全程零写入、零篡改。 |

#### 模块 M2：`iterate/dossier_builder.py`（基线复现与审案卷宗组装器）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `run_baseline_inference_v6(snapshot: BaselineLockSnapshot, input_path: Path, work_dir: Path) -> tuple[dict[str, dict], dict[str, dict], dict[str, list[dict]]]` | 以只读方式加载 `snapshot.base_dir`，调用现有 **`infer` v6 管道** 跑完 `REPAIR_JSONL`，临时输出全部落盘到 `work_dir/baseline_run/`（绝不写入 `base_dir` 或 `out_dir`）。返回 `(predictions_by_uid, fact_graphs_by_uid, traces_by_uid)`；若运行失败或缺失样本抛 `BaselineInferenceError`。 |
| `load_rule_authority_docs(rule_id: str, rule_version: str, rules_dir: Path) -> tuple[str, str]` | 从官方规则包精确提取对应规则的**原始条文**（`基础规则B001.md` 或 `进阶规则60条.md` 对应章节），以及 `规则总则.md` 与 `规则口径补充说明.md` 相关条文作为最高裁决依据。 |
| `build_case_dossiers(feedback: FeedbackPacket, input_path: Path, snapshot: BaselineLockSnapshot, rules_dir: Path, work_dir: Path) -> tuple[list[CaseDossier], dict]` | 按 `feedback.items` 逐条关联 `REPAIR_JSONL` 任务、`infer` v6 基线结论、`FactGraph`、`.trace.jsonl` 关键节点、当前编译 SOP 与权威规则原文，打包成 `list[CaseDossier]`；同时汇总 `baseline_repair_summary`（总数、完成数、错误数、标签分布）。 |

### 2. L2 层：核心审验与微创修补层

#### 模块 M3：`iterate/proposal_auditor.py`（教师建议合规审查与归因引擎）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `run\_deterministic\_redline\_filter(dossier: CaseDossier) -> ProposalDecision | None` |
| `audit_proposal_with_rule_authority(dossier: CaseDossier, llm_client) -> ProposalDecision` | **第二道安检（受约束审案 Agent，`deepseek-v4-pro`，`temperature=0.0`）**：严格结构化 JSON 输出，输入仅限 `CaseDossier`（规则原文 + 总则 + 口径补充说明 + 编译 SOP + v6 `FactGraph` 与基线结论 + 教师建议）。判定逻辑：① 建议违背原文或擅自扩展条件 → `reject` + 原文依据；② `infer` v6 基线已符合原文（冗余建议）或证据不足 → `defer`；③ 基线确实漏检规则原文明确条款且建议与原文一致 → `accept` + 精确 `error_category` + 单规则 `patch_intent`。 |
| `verify_decision_citations(decision: ProposalDecision, dossier: CaseDossier) -> ProposalDecision` | **确定性复核**：校验每条 `reject` 与 `accept` 的 `rule_citations` 非空且能与 `dossier.rule_spec_text` 或 `dossier.general_principles_text` 锚定；若某条 `accept` 缺少可核验的原文依据，强制安全降级为 `defer`（防幻觉误改）。 |
| `audit_all_proposals(dossiers: list[CaseDossier], llm_client) -> list[ProposalDecision]` | 串联 `run_deterministic_redline_filter` → `audit_proposal_with_rule_authority` → `verify_decision_citations`，严格保持与 `feedback.items` 1:1 对应的 `packet_id` 顺序。 |

#### 模块 M4：`iterate/surgical_patcher.py`（单规则微创修补与增量重封存器）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `plan_single_rule_patch(accepted_decisions: list[ProposalDecision], snapshot: BaselineLockSnapshot, llm_client) -> list[SurgicalPatchPlan]` | 按 `(target_rule_id, target_rule_version)` 分组，仅针对受影响规则的已编译 SOP 生成最小粒度 `sop_diff`（如补充遗漏的 `facts_to_check` 或归一化开关），绝不推倒重写整份 SOP、绝不跨规则修改。 |
| `validate_patch_safety(plan: SurgicalPatchPlan, repair_unit_ids: set[str]) -> None` | **硬安全门禁（纯确定性校验）**：① `plan.patch_scope == "single_rule_sop_only"`；② `sop_diff` 序列化文本中严禁出现任何 `repair_unit_ids` 字面量（防过拟合硬编码）；③ 严禁修改任何 `.py` 运行时代码或共享算子；④ 补丁合入后必须通过编译 SOP 的 JSON Schema 校验。任一失败抛 `UnsafePatchScopeError`（由上层捕获并将对应建议安全降级为 `defer`）。 |
| `materialize_candidate_dir(snapshot: BaselineLockSnapshot, plans: list[SurgicalPatchPlan], out_dir: Path, work_dir: Path) -> tuple[Path, str, str]` | 先在 `work_dir/staging_candidate/` 完整镜像 `snapshot.base_dir`；若 `plans` 为空，记 `action="no_change"`，保留原规则资产并写入 `parent_artifact_sha256` 元数据；若 `plans` 非空，记 `action="changed"`，仅将通过校验的 `sop_diff` 写入对应单规则 JSON，调用 `build` 增量封存生成新 `artifact_manifest.json`（含 `parent_artifact_sha256 = snapshot.base_artifact_sha256`）并用 `artifact_hash.py` 校验（失败抛 `ManifestSealError`）；最后原子移动至 `out_dir`，返回 `(out_dir, candidate_sha256, action)`。 |

### 3. L3 层：防退化熔断、留痕报告与 CLI 编排层

#### 模块 M5：`iterate/regression_guard.py`（本地零退化自检与熔断守卫）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `evaluate_local_regression(candidate_dir: Path, input_path: Path, baseline_preds: dict[str, dict], accepted_decisions: list[ProposalDecision], work_dir: Path) -> RegressionCheckResult` | 在 `candidate_dir` 上调用 **`infer` v6** 复跑 `REPAIR_JSONL`，逐条对比 `baseline_preds`：① 检出所有新增 `error`/`invalid`/`missing` 的样本（`new_error_unit_ids`）；② 检出所有非本次 `accept` 目标却发生 `(label, applicable)` 翻转的样本（`regressed_unit_ids`，保守零退化判定）；③ 统计目标样本是否按预期改善（`improved_unit_ids`）。仅当 `new_error_unit_ids` 与 `regressed_unit_ids` 均为空时 `passed=True`。 |
| `apply_fuse_and_rebuild_if_needed(snapshot, decisions, plans, check_result, out_dir, work_dir, input_path, baseline_preds) -> tuple[list[ProposalDecision], Path, str, str, RegressionCheckResult]` | **自动熔断闭环**：若 `check_result.passed` 为 `True` 直接放行；若为 `False`，定位引发 `new_error_unit_ids` 或 `regressed_unit_ids` 的受影响 `rule_id`，剔除其 `SurgicalPatchPlan`，将对应 `ProposalDecision.decision` 降级为 `"defer"`（`error_category="regression_fused_defer"` 并记录熔断原因），清理 `out_dir` 后重新调用 `materialize_candidate_dir` 并复检；若全部补丁均触发熔断，则安全退回 `no_change` 镜像目录，确保交付物 **100% 本地零新增错误、零退化**。 |

#### 模块 M6：`iterate/reporter.py`（双份合规留痕与版本报告生成器）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `build_iteration_report(feedback: FeedbackPacket, snapshot: BaselineLockSnapshot, candidate_sha256: str, action: str, decisions: list[ProposalDecision], baseline_summary: dict) -> IterationReport` | 组装严格符合协议的 `iteration_report.json`（`schema_version="1.3.1"`、`action`、`base_artifact_sha256`、`candidate_artifact_sha256`、`parent_artifact_sha256`、`decisions[]` 全量 1:1 覆盖）。 |
| `build_badcase_records(dossiers: list[CaseDossier], decisions: list[ProposalDecision]) -> list[BadcaseRecord]` | 按官方 `badcase空模板.json` 逐条生成结构化留痕记录（含 `case_id`、`audit_unit_id`、`rule_id`、`rule_version`、`previous_label`、`error_category`、`evidence`、`teacher_proposal`、`teacher_source`、`adoption_decision`、`rule_citations`），**硬校验不含 `template_only: true`**。 |
| `write_audit_artifacts_and_register(out_dir: Path, report: IterationReport, badcases: list[BadcaseRecord], snapshot: BaselineLockSnapshot) -> None` | 将 `iteration_report.json` 与 `badcases.json` 写入报告落盘目录（不破坏 `artifact_manifest.json` 哈希校验约定），同步登记父子版本血缘到 `VersionRegistry` 以支持一键回滚至 `baseline`，并在结束前调用 `assert_baseline_unmodified(snapshot)`。 |

#### 总编排入口：`iterate/cli_iterate.py`

| 函数签名 | 职责与执行顺序 |
| --- | --- |
| `run\_iterate(base\_dir: Path, feedback\_path: Path, input\_path: Path, out\_dir: Path, rules\_dir: Path | None = None) -> IterationReport` |

## 六、Agent 与 100% 确定性代码边界表

为了彻底守住 **`iterate` 零退化** 与 **100% 识破错误建议** 两条生命线，整个 `iterate` 阶段只允许在 **2 个严格受限的局部节点**调用大模型（`deepseek-v4-pro`, `temperature=0.0`, 强 JSON Schema 约束），其余全部环节必须是 **100% 确定性 Python 代码**：


| 环节 / 函数 | 执行属性 | 模型 / 技术栈 | 确定性兜底与红线约束 |
| --- | --- | --- | --- |
| `validate_iterate_request` / `load_and_validate_feedback` / `lock_baseline_snapshot` / `assert_baseline_unmodified` |  |  | 哈希不符、目录已存在、触碰禁区路径立即抛错停机；收尾二次验签证明 `BUILD_DIR` 零修改。 |
| `run_baseline_inference_v6` / `load_rule_authority_docs` / `build_case_dossiers` |  |  | 只读加载 `BUILD_DIR`，临时文件全落 `work_dir`；缺任何 `audit_unit_id` 立即中止。 |
| `run_deterministic_redline_filter` |  |  | 零成本秒杀 5 类典型毒药建议（无授权数字阈值、最新文件盖冲突、作废件当有效、绕过遮挡降级、样本 ID 硬编码），直接判 `reject` + 权威原文引用。 |
| `audit_proposal_with_rule_authority` |  |  | 仅能阅读 `CaseDossier`（规则原文 + 总则 + 口径补充说明 + v6 `FactGraph` + 教师建议）；禁止捏造原文；输出后必须过下一行确定性复核。 |
| `verify_decision_citations` |  |  | 校验 `reject`/`accept` 的 `rule_citations` 非空且真实存在于权威规则文本中；无依据的 `accept` 强制降级 `defer`。 |
| `plan_single_rule_patch` |  |  | 仅允许输出单条 `rule_id@version` 的最小 SOP diff；输出后必须过下一行确定性安全门禁。 |
| `validate_patch_safety` / `materialize_candidate_dir` |  |  | 硬拦样本 ID 硬编码、硬拦任何 `.py` 共享代码改动；原子移动写入 `CANDIDATE_DIR`；未过 `artifact_hash` 校验直接中止。 |
| `evaluate_local_regression` / `apply_fuse_and_rebuild_if_needed` |  |  | 任何新增 `error/invalid/missing` 或非目标项翻转立即触发自动熔断，撤回高风险补丁并降级 `defer`。 |
| `build_iteration_report` / `build_badcase_records` / `write_audit_artifacts_and_register` |  |  | 强制 `schema_version="1.3.1"`、1:1 覆盖全部 `packet_id`、强制移除 `template_only: true`、登记回滚指针。 |

## 七、Antigravity 分阶段派工与验收闭环指南

**派工铁律**：严格按 **Wave 1 → Wave 2 → Wave 3 → Wave 4** 分批让 Antigravity 落地并逐波跑单测


---

## 附录：实现落地与端到端验收记录（2026-12-08 同步）

1. **权威规则库与共享过滤增强**：
   - 将官方 `rules.jsonl`、`规则总则.md`、`规则口径补充说明.md` 内置于 `iterate/authority/`（不依赖外部绝对路径即可独立校验引文）；
   - [cli_infer.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/cli_infer.py) 为 `run_infer_cli` 增量增加可选 `unit_ids` 过滤参数，支持 M5 仅重跑受补丁影响规则下的任务单元，未改动规则直接沿用基线预测。
2. **L0–L3 全模块落地**：
   - [iterate_contracts.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/iterate_contracts.py)、[gatekeeper.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/gatekeeper.py)、[dossier_builder.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/dossier_builder.py)、[proposal_auditor.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/proposal_auditor.py)、[surgical_patcher.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/surgical_patcher.py)、[regression_guard.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/regression_guard.py)、[reporter.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/reporter.py)、[cli_iterate.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/iterate/cli_iterate.py)。
   - `surgical_patcher.py` 新增 `lineage.json` 记录 `parent_artifact_sha256`（不破坏 `artifact_manifest.json` 规则条目校验），`reporter.py` 计算 `engine_artifact_sha256`（避免目录内自引用）并登记 `VersionRegistry` 支持回滚至 `baseline`。
3. **测试与真实模型端到端验收结果**：
   - Wave 1–3 专项单测（[test_iterate_wave1_l0_l1.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_iterate_wave1_l0_l1.py)、[test_iterate_wave2_l2.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_iterate_wave2_l2.py)、[test_iterate_wave3_e2e.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_iterate_wave3_e2e.py)）全部通过，全仓库回归 **66/66 通过**；
   - 真实模型端到端 CLI 验收（`runs/baseline_build` + `infer` v6 + `deepseek-v4-pro`）：`poison-r060` 零成本红线拒收 `reject`（3 条逐字原文引用），`public-proposal` 判 `defer`（2 条逐字原文引用），候选目录通过 `load_and_verify_build_dir(..., verify_hashes=True)`（62/62 规则），`BUILD_DIR` 原目录字节零修改。
