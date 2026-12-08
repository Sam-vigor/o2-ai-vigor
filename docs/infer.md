# O2 AI 商品审核官：`infer` 阶段总体规格与架构蓝图（`infer.md`）

本文档依据赛题官方资料包（协议版本 `1.3.1`、`output.schema.json`、`contracts.py`、规则总则 `3.0`、口径补充说明与 `矩阵材料说明.md`）整理。本文档重点落死**三件事**：① 每一条细节级的官方硬标准；② 与上游 `build` 和下游 `annotate` / `evaluate` / `iterate` / UI 的精确数据衔接；③ 从底层实操工具出发、按 `infer` 自身真实需求自然划分的 **7 大业务模块**，以及贯穿全链路的**自定义异常与溯源体系**。

## 一、前后阶段衔接全景与当前现状对比

### 1. 上下游精确呼应关系（`infer` 承上启下）

- **承接上游 `build` 产物（吃什么进去）**：
    - 不再直接读原始中文 `rules.jsonl`，而是严格消费 `build` 阶段产出的冻结目录 `BUILD_DIR`：
        1. **托盘 4 `artifact_manifest.json`**：用于启动验真与绑定真实 `artifact_version` / `sha256`；
        1. **托盘 2 `engine/capabilities/` + `cap_registry.json`**：直接动态调用 `build` 造好的 12 个确定性共享原子能力（型号、日期、单位、证据、载体阈值、适用性短路等）；
        1. **托盘 3 `engine/rules/{rule_id}@{version}.json`（`CompiledRuleArtifact`）**：读取每条规则编译好的 `sop`（适用条件、看图清单 `facts_to_check`、特有参数 `params`、核验步骤 `checks`、裁决优先级 `decision_order`、缺口澄清阀门 `clarifications`）与 `source_quotes`。
- **服务下游 4 个消费者（吐什么出去）**：
    1. **给 `evaluate`（插件评估）**：输出只读、100% 通过 `contracts.py` 的 `predictions.jsonl`；证据链中的 `(material_id, page_index, bbox, fact)` 直接接受结论质量插件与证据内容核验插件的审查。
    1. **给 `annotate`（42 目标细粒度标注）**：`infer` 产出的全局规则结论 `label` 以及视觉底层工具提取的文本行/遮挡块/矩阵格精确坐标与 `FactGraph` 可直接复用，确保 `annotate` 的 `label` 与 `infer` 100% 一致且 `bbox` 高精度对齐。
    1. **给 `iterate`（安全反馈迭代）**：`iterate` 会直接调用 `infer` 在 `REPAIR_JSONL` 上复现 baseline 表现，并读取 `.trace.jsonl` 中的视觉事实快照、裁决步骤与异常溯源信封做根因诊断。
    1. **给产品化界面（UI）**：`.trace.jsonl` 中的红框 `bbox`、命中 `source_quotes`、`artifact_version`、异常溯源信息与耗时/调用次数直接支撑 `P-TASK-07`（证据定位）、`P-TASK-08`（原文追溯）、`P-TASK-12`（结果导出）与双评审体验分。

### 2. 官方最小样例现状 vs 赛题细节级硬标准

`infer` 直接决定 **40 分核心审核质量分**（基础 B001 20 分 + 进阶 60 条 20 分，公式 $Q = 0.7A + 0.3U$，外加对照组全对率）以及进阶 **4 分有效覆盖**。


| **考核维度** | **官方最小样例现状** | **赛题细节级硬标准（必须逐条达标）** |
| --- | --- | --- |
| **产物真实约束** | 只从大字典取一段中文拼 Prompt，不验 manifest | 必须从 `BUILD_DIR` 加载指定 `rule_id@rule_version` 的编译产物，回传与 `artifact_manifest.json` 完全一致的 `artifact_version`；缓存键必须含 `(rule_id, rule_version, artifact_sha256, material_bytes_sha256)` |
| **联合正确与对照组** | 大模型裸看裸算，换排版/微调事实/切版本易翻车 | `label` 与 `applicability` 必须**联合正确**（`label_only_accuracy` 不计分）；对照组（事实变化、版式/顺序变化、B001 3.0 100mm vs 3.1 80mm）要求**组内全部成员合法且联合正确**才记 1 分 |
| **视觉与特殊题型** | 无标签框分组、无几何测量、无矩阵读法 | 独立标签框隔离（局部“作废”标记独立挂载、不同框不拼凑）；精准区分 `O/0` 与 `I/1`；区分清晰缺失（`reject`）与遮挡/模糊不可读（`ambiguous`）；支持几何比例/位置测量、细线连接件、组件对应矩阵（按图例读黑点/空白/斜纹，不按数组顺序猜）；忽略随机档案号/运输记录/干扰文案 |
| **证据与 `contracts.py` 细则** | 模型自由输出文本证据，易漏引/错页/重复 | 每条证据必须含当前单元真实 `(material_id, page_index)`（源页码，非印刷页码）、非空 `fact`、可选合法 `bbox`（非布尔、`0<=x1<x2<=1`、`0<=y1<y2<=1`），禁止重复证据；凡 `visual_evidence_required=True` 的 `completed` 结果**必须至少有 1 条合法图证**（仅 7 类元数据确定情形允许 `evidence=[]`） |
| **结论一致性与故障隔离** | 异常捕获粗放，无统一异常分类与溯源 | `not_applicable` 必配 `label="pass"` 且 `reason_code="rule_not_applicable"`；`unknown` 必配 `label="ambiguous"`；任何系统/契约故障必抛出标准化自定义异常并记为 `execution_status="error"`、`label=null`、`error_code` 非空（**绝不用 `ambiguous` 掩盖**），且附带可回溯至 `build_dag.json` 的根因锚点；每个预定 `audit_unit_id` 恰好输出 1 条 |
| **序列化与计量硬边界** | 仅存简陋文本日志 | 严格 UTF-8 JSONL，禁止重复 JSON 键、禁止 `NaN`/`Infinity`（单文件 ≤ 64MiB、单行 ≤ 512KiB、记录 ≤ 100000）；`latency_ms` 来自单调时钟 `time.monotonic()`；`cost_units` 为有限非负数或 `null`（未知绝不填 `0`） |

## 二、按业务内容与底层实操逻辑拆分的 `infer` 七大业务模块需求

完全按 `infer` 自身“承接上游 → 底层实操工具 → 结构化感知与交叉验证 → 规则无关的 SOP 执行引擎 → 证据组装 → 全局异常收口与多下游交付”的真实业务链路，划分为 **7 个业务模块**：

### 业务模块 1：上游产物验真加载与版本隔离缓存（承接 `build` 托盘 2/3/4）

- **职责**：
    1. 校验输入任务结构合法性（`input_errors`）及图片 `relative_path` 安全性（拒绝绝对路径、反斜杠、`..` 越界、符号链接）；不通过时精准抛出 `InputContractError`。
    1. 读取 `BUILD_DIR/artifact_manifest.json` 验真，严格按任务显式指定的 `rule_id + rule_version` 加载对应的 `CompiledRuleArtifact`（托盘 3）与 `engine/capabilities/` 共享工具箱（托盘 2），绑定真实 `artifact_version`（绝不按时间选最新版）；缺失或哈希不符时抛出 `ArtifactBindingError`（携带 `rule_id@version` 锚点）。
    1. 维护版本隔离缓存：缓存键严格绑定 `(rule_id, rule_version, artifact_sha256, material_bytes_sha256)`，确保 B001 3.0 与 3.1 或材料微变绝不串缓存。
- **对应标准**：`B-BUILD-02`、`B-BUILD-03`、`contracts.py` 输入安全校验。

### 业务模块 2：元数据前置判断与适用性短路（零视觉开销入口）

- **职责**：
    1. 直接调用 `build` 共享工具箱中的 `cap.applicability_eval@1.0.0`，**只看 `metadata`** 执行适用性求值：已知假条件立即短路输出 `pass / not_applicable / rule_not_applicable`（不看图）；适用条件缺失输出 `ambiguous / unknown`（绝不看图瞎猜）。
    1. 检查协议 `visual_evidence_required` 规定的 **7 类纯元数据可定案边界**（无提交材料、R002 少申报检查面、R006 全为 `design/render/unknown`、R019 无正面图、R022 缺 `package_longest_edge_mm`、R024/R030 全部非标准正视图、R059 申报蓝色盒），能纯靠元数据确定的直接进入裁决，无需盲目调视觉模型。
- **对应标准**：`B-SOP-01`、`contracts.py` 的 `visual_evidence_required` 规则。

### 业务模块 3：视觉实操底层工具箱（`infer` 专属的“看图五金工具箱”）

- **定位**：先造好一批确定性/半确定性图像实操工具，供上层模块 4 按需组合调用，同时也直接复用给下游 `annotate` 阶段拿满 $\text{IoU} \ge 0.5$。
- **包含的 5 类实操工具**：
    1. **安全读图与源页定位工具**：按安全相对路径读取 PNG/JPEG/PDF，严格绑定源材料 `material_id` 与源页 `page_index`（区分图内印刷的“第几页”）；读图/解码失败抛出 `MediaIOError`。
    1. **独立标签边框切分工具**：利用合成图边框规整的特点，检测每张图中的所有独立标签矩形框 `label_box_id`，实现跨标签物理隔离（每张标签独立记录自己的字段和 `is_voided` 作废标记状态，互不拼凑、互不扩散）。
    1. **OCR 文本行与精确坐标提取工具**：提取每个标签框内/全图的文本行原文与归一化紧致 `bbox`，精准保真 `O/0`、`I/1` 与中英大小写，并给出单行置信度。
    1. **几何与视觉特征实操工具**：检测斜纹遮挡贴纸、细线附签连接件、特定图形（空心圆、三角点、实心星形计数、蓝/黄圆点颜色及黑白图检测）、计算展示面上半区中心点、图标左右次序、标志与同组型号文字 1.5 倍高度比、以及开封切线线段是否穿过字段框。
    1. **组件矩阵网格解析工具**：检测表格行列网格与图例，逐格提取黑点（有记录）/空白（无记录）/斜纹（不可读）状态及每格精确 `bbox`，彻底不依赖元数据数组顺序猜测。
- **对应标准**：攻克 40 分质量分中的高难视觉/几何/矩阵题型，同时为 `annotate`（7 分）打下坐标底座。

### 业务模块 4：SOP 驱动的视觉采集与结构化交叉验证（固定槽位核验，绝不模糊提问）

- **职责**：
    1. **L1 按清单确定性首采**：读取 `CompiledRuleArtifact.sop.facts_to_check`，按需调用模块 3 实操工具完成初采，并为每项结果打上 `needs_verify` 触发标签。
    1. **L2 结构化封闭式交叉验证（Structured Cross-Verifier）**：不给 VLM 发冗长模糊的开放指令，预先定义 **5 种短小、封闭、固定枚举返回的标准核验槽位**：
        - `verify_char_exact`（局部裁剪放大图核对易混字符 `O/0/I/1` 或低置信文本，输出精确字符串 + `readable/unreadable`）；
        - `verify_occlusion_impact`（遮挡贴纸是否覆盖了指定目标字段，输出 `clear / occluded / uncertain`）；
        - `verify_void_mark`（指定标签框/证明文件是否存在清晰“作废”标记，输出 `voided_clear / voided_blurry / not_voided`）；
        - `verify_attachment_relation`（同一张图内附签、连接件与包装本体三者是否同时可见且相连，输出 `connected / detached / uncertain`）；
        - `verify_semantic_clause`（针对“新旧型号一对一替代关系”“图例映射含义”等封闭语义，输出 `confirmed / negated / uncertain` + 原文摘录）。
    1. **L3 分歧仲裁、异常抛出与隔离**：CV/OCR 与 VLM 一致则直接采信；若两者对“清晰字符/遮挡”存在不可消解分歧则安全标记为 `unreadable`（属于业务不确定，**不抛异常**）；若遇到模型超时、网关错误或返回无法解析的损坏结构，明确抛出 `PerceptionToolError`（携带 `retryable` 标记与槽位名）。严格忽略图内干扰文案、随机档案号、运输记录与批次备注。最终产出纯客观的 **`FactGraph`**，**绝不越权输出 `pass/reject`**。
- **对应标准**：`B-SOP-01`（数据与指令隔离）、`B-SOP-02/05`（同标签与缺失/不可读区分）、对照组版式不变性。

### 业务模块 5：规则无关的 SOP 执行引擎与优先级裁决（零 `rule_id` 硬编码）

- **核心设计原则**：执行引擎**严禁根据 `rule_id` 写死分支**，而是对**任意一条**传入的规则成品 `CompiledRuleArtifact`，统一扫描其 `sop` 结构动态执行：
    1. **读取“作废标记（`is_voided`）”策略**：`FactGraph` 中保留 `is_voided: "voided_clear" | "voided_blurry" | "not_voided"` 客观标记（不盲目提前删除），由当前规则 SOP 决定是 `exclude_voided=true` 过滤排除，还是直接按违规判 `reject`（如 R046）。
    1. **动态扫描是否存在“缺口澄清阀门”与“原文特别冲突”**：
        - 检查 `sop.clarifications` 是否非空 → 若非空，逐条评估 `trigger_condition`；命中则立刻输出带原文引用的 `completed + ambiguous`，未命中则继续；若为空自动跳过。
        - 检查 `sop.checks` 中是否存在 `phase == "special_conflict"` → 若存在，优先调用对应共享工具执行特别冲突检测；命中冲突直接输出 `ambiguous`，未命中则继续；若不存在自动跳过。
    1. **执行常规合规检查与契约异常抛出**：
        - 依次执行 `phase == "compliance"` 的全部共享原子能力（动态从 `BUILD_DIR/engine/capabilities/` 加载）；若遇到 `build` 产物参数类型不契合、`$params` 引用悬空或算子执行异常，精准抛出 `SopExecutionError`（携带 `rule_id@version`、`step_id` 与 `cap_id@version`，可直接回溯至 `build_dag.json` 定位编译缺陷！）。
        - 无优先冲突/缺口时：任一明确不满足 → `reject`；无 `reject` 但存在影响结论的未知/不可读 → `ambiguous`；全部满足 → `pass`。
- **对应标准**：40 分核心质量与对照组、`B-SOP-03~04`、`A-REUSE-02~03`。

### 业务模块 6：可溯源证据链组装与理由生成（服务 `evaluate` 证据插件与 UI）

- **职责**：
    1. 复用 `build` 的共享能力 `cap.evidence_builder@1.0.0`，将裁决过程中真正起决定作用的材料事实打包成标准 `evidence` 数组（含当前任务真实 `material_id`、非布尔正整数 `page_index`、非空 `fact`、合法归一化 `bbox`、对应规则 `rule_quote`，并严格去重）。
    1. 强制核对 `visual_evidence_required`：需要图证的 `completed` 结果若证据为空，主动从 `FactGraph` 补全对应核验材料引用，绝不触发 `required_visual_evidence_missing`。
    1. 生成简洁、具体、不换行的中文 `reason` 与规范的 `reason_code`。
- **对应标准**：`contracts.py` 证据校验、`L-FUNC-10~12`、`P-TASK-07 / 08`、`P-UX-02`。

### 业务模块 7：全局异常收口、协议硬校验与多下游溯源落盘（升级版）

- **定位升级**：不再只是“出口处随便 `except Exception` 兜底”，而是作为全链路的**统一异常收口、契约守门与溯源归档中心**：
    1. **出门硬安检**：每条正常产出的预测落盘前强制运行公开 `contracts.py` 的 `prediction_errors(pred, task, expected_artifact_version)`；若仅因格式/引用结构轻微不契合报错，最多执行 1 次局部自救修复，仍不通过则抛出 `OutputContractError`。
    1. **自定义异常统一收口与防混淆隔离**：接住上游模块 1–6 抛出的任意 `AuditRuntimeError` 子类，根据其 `retryable` 属性决定是否做受控重试（例如网络超时最多重试 1 次）；不可恢复时严格映射为合规错误输出 `execution_status="error"`、`label=null`、`error_code=<精准自定义错误码>`（**绝不吞异常，绝不用 `ambiguous` 掩盖**）。
    1. **依赖图溯源信封归档**：将异常对应的 **`ErrorEnvelope`**（精确记录出错模块、异常类别码、是否可重试、以及关联的 `rule_id@version`、`cap_id@version`、`step_id`、`material_id`、`artifact_sha256`）写入 `.trace.jsonl`，使问题原因能够直接顺着 `build_dag.json` 回溯到具体的规则编译产物或共享工具！
    1. **分母与多下游交卷**：确保输入中每个 `audit_unit_id` 恰好产出 1 条预测；单调时钟记录 `latency_ms`，未知 `cost_units` 填 `null`；严格 UTF-8 写出 `PREDICTIONS_JSONL`（无重复键、无 `NaN`/`Infinity`）与 `.trace.jsonl`。
- **对应标准**：防 `invalid/missing` 扣分、进阶有效覆盖 4 分、`A-INCR-03`、`P-TASK-06/12`、`P-UX-03`。


---

## 三、`infer` 阶段四层拓扑推进顺序（纳入全局异常契约）

按“先定数据托盘与全局异常体系 → 再造双底座 → 再装核心引擎 → 最后全局收口与安检交付”的四层拓扑推进：


| **推进层级** | **包含内容** | **角色定位** | **依赖关系说明** |
| --- | --- | --- | --- |
| **第 0 层（契约与异常层）** | **5 种正常数据托盘** + **全局自定义异常体系（`ErrorTaxonomy` & `ErrorEnvelope`）** | 全链路共同语言与报错规范 | 所有模块写代码前必须先引入同一套数据结构与异常基类，彻底划清“业务 `ambiguous`”与“系统 `error`”边界，并为依赖图回溯埋好锚点。 |
| **第 1 层（双底座）** | **业务模块 1**（产物验真加载与隔离缓存） **业务模块 3**（视觉实操底层工具箱） | 规则底座 + 看图工具底座 | 独立造好“验真加载器”和“读图/切框/OCR/几何/矩阵”工具箱并单测，遇到坏输入/坏图/坏产物立刻抛对应自定义异常。 |
| **第 2 层（核心引擎）** | **业务模块 2**（元数据短路） **业务模块 4**（SOP 视觉采集与封闭交叉验证） **业务模块 5**（规则无关 SOP 动态执行引擎） | 推理核心大脑 | 模块 2 做零视觉短路；模块 4 组合模块 3 工具产出 `FactGraph`；模块 5 动态扫描 SOP 调 `build` 共享能力裁决，契约不合即抛 `SopExecutionError`。 |
| **第 3 层（收口与交付）** | **业务模块 6**（可溯源证据链组装） **业务模块 7**（全局异常收口、`contracts.py` 安检与落盘） | 统一安检与溯源出厂 | 统一捕获 6 大自定义异常并转成合规 `error` + 溯源信封；正常结果组装去重证据链并过 `contracts.py` 安检后落盘。 |

## 四、第 0 层设计：`infer` 标准数据流样式 + 自定义异常体系

### 1. 五种正常流转的标准数据托盘

1. **托盘 1：`ValidatedTaskContext`**（模块 1 产出）：包含考卷元数据、经路径安全校验的本地图片列表与字节哈希、从 `BUILD_DIR` 验真加载的 `CompiledRuleArtifact`、`artifact_version`、`artifact_sha256` 以及版本隔离 `cache_key`。
1. **托盘 2：`VisualToolOutput`**（模块 3 产出）：每张图的底层确定性提取结果——独立 `label_boxes[]`（含框内 `ocr_lines` 与局部 `void_mark_candidate`）、`occlusions[]`、`attachments[]`、`geometry_shapes[]`、`cut_lines[]`、`matrix_grid`（**同时作为下游 `annotate` 的高精候选框池**）。
1. **托盘 3：`FactGraph`**（模块 4 产出——`infer` 核心枢纽）：按 `material_id#page_index` 与独立 `label_box_id` 组织的纯客观现场勘查报告，含每张标签的 `is_voided` 标记、各字段 `raw_text / status(readable|absent|occluded|unreadable) / bbox`、封闭式交叉验证日志 `cross_verify_logs` 与已过滤的 `ignored_decorations`；**严禁包含任何 `pass/reject/ambiguous` 业务结论**。
1. **托盘 4：`RuleVerdict`**（模块 5 产出）：SOP 动态执行结果，含 `label`、`applicability`、`reason_code`、`reason_summary`、`decided_phase`、`triggered_clarification_id`、`matched_source_quotes`、`used_capabilities` 及 `decisive_fact_refs`。
1. **托盘 5：`InferenceDeliverable`**（模块 6 + 7 产出）：主交付物 `PredictionRow`（写入 `PREDICTIONS_JSONL`，100% 满足 `output.schema.json` 与 `contracts.py`）+ 副交付物 `TraceRecord`（写入 `.trace.jsonl`，保留 `VisualToolOutput`、`FactGraph`、`RuleVerdict`、`ErrorEnvelope` 与单调时钟计量）。

### 2. 全局自定义异常体系（`ErrorTaxonomy`）与回溯信封（`ErrorEnvelope`）

所有异常统一继承自基类 `AuditRuntimeError`（落盘文件 `runtime/exceptions.py`），严格区分 **6 大异常家族**，绝不混用通用 `Exception`，也绝不与业务 `ambiguous` 混淆：


| **自定义异常类** | **错误码前缀** | **抛出模块** | **`retryable`** | **携带的溯源锚点（用于回溯 `build_dag.json` / 定位根因）** |
| --- | --- | --- | --- | --- |
| **`InputContractError`** | `ERR_INPUT_*` | 模块 1 | `false` | `audit_unit_id`, `invalid_fields`, `unsafe_path` |
| **`ArtifactBindingError`** | `ERR_ARTIFACT_*` | 模块 1 | `false` | `rule_id@version`, `expected_sha256`, `actual_sha256`, `missing_cap_id` |
| **`MediaIOError`** | `ERR_MEDIA_*` | 模块 3 | `false` | `material_id`, `page_index`, `relative_path`, `io_reason` |
| **`PerceptionToolError`** | `ERR_PERCEPTION_*` | 模块 3 / 4 | 视子码而定（超时 `true`，损坏 `false`） | `material_id`, `page_index`, `tool_or_slot_name`, `http_status` |
| **`SopExecutionError`** | `ERR_SOP_EXEC_*` | 模块 2 / 5 | `false` | **`rule_id@version`, `step_id`, `cap_id@version`, `param_mismatch`**（直连 `build` 编译缺陷与 `build_dag.json`） |
| **`OutputContractError`** | `ERR_OUTPUT_*` | 模块 6 / 7 | 最多自救 1 次 | `audit_unit_id`, `contract_errors[]`, `expected_artifact_version` |


每个异常被模块 7 捕获时，自动序列化为标准 **`ErrorEnvelope`** 写入 `.trace.jsonl`：


```
{
  "error_class": "SopExecutionError",
  "error_code": "ERR_SOP_EXEC_PARAM_TYPE_MISMATCH",
  "stage": "infer.module_5_sop_executor",
  "retryable": false,
  "message": "步骤 check_carrier 传入参数 threshold_mm 类型期望 number，实际为 string",
  "upstream_ref": {
    "rule_key": "B001@3.1",
    "artifact_sha256": "<sha256>",
    "step_id": "check_carrier",
    "cap_ref": "cap.carrier_threshold@1.0.0",
    "material_id": null
  },
  "dag_traceable": true
}
```
[smart-chip]

**溯源闭环价值**：一旦 `infer` 出现 `ArtifactBindingError` 或 `SopExecutionError`，只需拿 `upstream_ref` 中的 `rule_key` 和 `cap_ref` 去查 `build_dag.json`，立刻就能精确定位是哪条规则编译出了问题、还是哪个共享能力升级后与旧 SOP 不兼容，无缝打通 `build ↔ infer ↔ iterate` 的问题回溯！


---


**待确认与追加部分**：确认升级后的第 0 层（5 种正常托盘 + 6 大自定义异常体系）与四层拓扑后，下一轮进入 **第 1 层（业务模块 1 加载验真 + 业务模块 3 视觉实操底层工具箱）** 的模块级与函数级编码规格设计。

## 五、第 1 层设计：双底座（业务模块 1 产物验真加载 + 业务模块 3 视觉实操底层工具箱）编码实施规格

本节为面向编码实现（Antigravity）的第 1 层精确规格，包含 `runtime/exceptions.py`（第 0 层异常基类落盘）、`runtime/loader.py` & `cache.py`（业务模块 1）以及 `runtime/vision/`（业务模块 3）。本层完全独立于具体业务规则裁决，可单独完成单元测试。

### 1. 第 0 层异常基类落盘：`runtime/exceptions.py`

- 定义基类 `AuditRuntimeError(Exception)`，必含字段：`error_code: str`、`stage: str`、`retryable: bool`、`message: str`、`upstream_ref: dict`（含 `rule_key`、`artifact_sha256`、`step_id`、`cap_ref`、`material_id`），提供 `to_envelope() -> dict` 方法一键导出标准 `ErrorEnvelope`。
- 派生 6 个子类：`InputContractError`、`ArtifactBindingError`、`MediaIOError`、`PerceptionToolError`、`SopExecutionError`、`OutputContractError`。

### 2. 底座 A：业务模块 1（上游产物验真加载与版本隔离缓存）

#### 文件布局

- `runtime/loader.py`：负责校验 `BUILD_DIR` 完整性、动态加载 `engine/capabilities/`、校验单条任务并组装托盘 1 `ValidatedTaskContext`。
- `runtime/cache.py`：负责版本隔离的推理/视觉缓存管理。

#### 函数级规格

- `load_and_verify_build_dir(build_dir: Path, verify_hashes: bool = True) -> dict`（`loader.py`）
    - 职责：
        1. 检查 `build_dir/artifact_manifest.json`、`build_dir/engine/capabilities/cap_registry.json`、`build_dir/engine/runtime_config.json` 存在且非符号链接；
        1. 检查 `entries` 中 `(rule_id, rule_version)` 唯一；当 `verify_hashes=True` 时，调用官方 `artifact_hash.py` 的 `path_digest` 逐项比对 `entry["path"]` 实际摘要与 `entry["sha256"]`；
        1. 动态加载 `engine/capabilities/` 注册表，确认所有能力可解析；
        1. 任何缺失、路径越界或哈希不匹配，立刻抛出 `ArtifactBindingError`（携带 `rule_key`、`expected_sha256`、`actual_sha256`）。
- `validate_and_resolve_task(task: dict, input_dir: Path, runtime_bundle: dict) -> dict`（`loader.py`）
    - 职责：产出标准 **托盘 1 `ValidatedTaskContext`**：
        1. 调用官方 `contracts.py` 的 `input_errors(task)`，有错立刻抛 `InputContractError`；
        1. 逐条解析 `task["materials"]` 的 `relative_path`（强制相对 `input_dir`，调用 `safe_relative` 并验证 `resolved.is_relative_to(input_dir.resolve())` 且非符号链接），路径非法抛 `InputContractError`，文件缺失抛 `MediaIOError`；读取字节并计算每份素材的 `bytes_sha256`；
        1. 严格按 `(task["rule_id"], task["rule_version"])` 从 `runtime_bundle` 取出对应的 `CompiledRuleArtifact` 与 `artifact_version`（**绝不按系统时间或最新版回退**，找不到抛 `ArtifactBindingError`）；
        1. 生成版本隔离键 `cache_key = f"{rule_id}@{rule_version}:{artifact_sha256}:{materials_digest}"`。
- `VersionedCache`（`cache.py`）
    - `get(cache_key: str) -> dict | None` / `set(cache_key: str, payload: dict) -> None`
    - 职责：以 `cache_key`（强制包含规则版本、产物哈希与材料字节哈希）为键做内存/可选本地缓存，确保 B001 3.0 与 3.1 或同一商品素材微变绝不串缓存（满足 `B-BUILD-03`）。

### 3. 底座 B：业务模块 3（视觉实操底层工具箱，`runtime/vision/`）

#### 设计原则与文件布局

- **纯底层提取、零业务结论**：工具箱只输出客观像素、文本、坐标、几何与网格状态，**严禁硬编码任何 `rule_id`，严禁输出 `pass/reject/ambiguous`**。
- **坐标统一规范**：所有输出 `bbox` 统一为归一化 `[x1, y1, x2, y2]`（`float` 非 `bool`，`0.0 <= x1 < x2 <= 1.0` 且 `0.0 <= y1 < y2 <= 1.0`），直接复用于下游 `annotate`。
- **6 个子文件**：`media_io.py`、`label_box.py`、`ocr_engine.py`、`geometry.py`、`matrix_parser.py`、`pipeline.py`。

#### 函数级规格

1. **`runtime/vision/media_io.py` — 安全读图与源页定位**
    - `load_material_image(abs_path: Path, media_type: str, page_index: int) -> np.ndarray`
        - 职责：安全读取 PNG/JPEG 图像；当 `media_type == "application/pdf"` 时按 1-based 源页 `page_index` 渲染指定页为 RGB 图像（绝不将源页 `page_index` 与图内印刷页码混用）。文件缺失、越页或解码失败一律抛出 `MediaIOError`。
1. **`runtime/vision/label_box.py` — 独立标签边框切分与作废候选**
    - `detect_label_boxes(image: np.ndarray) -> list[dict]`
        - 职责：基于合成图深色矩形边框特征（OpenCV 轮廓/直线矩形检测）定位全部独立标签框，输出按 `(y1, x1)` 排序的 `[{"label_box_id": "box_0", "bbox": [x1,y1,x2,y2]}]`，实现同一图片内多张标签的物理隔离。
    - `detect_void_stamp_candidate(crop: np.ndarray) -> dict`
        - 职责：检测局部标签框或证明文件内的红色/高对比度“作废”印章、斜杠或关键字候选区域，返回 `{"detected": bool, "conf": float, "bbox": list | None, "needs_verify": bool}`。
1. **`runtime/vision/ocr_engine.py` — OCR 文本行与精确坐标提取**
    - `extract_ocr_lines(image: np.ndarray, region_bbox: list[float] | None = None, conf_threshold: float = 0.90) -> list[dict]`
        - 职责：提取整图或指定区域内所有文本行及其紧致归一化 `bbox`，保留原始大小写与字符（**严禁自动把 `O` 改为 `0` 或 `I` 改为 `1`**）；当单行置信度 `< conf_threshold` 或包含易混字符集 `{O, 0, I, 1, l}` 时，自动标记 `needs_verify=True` 交由模块 4 封闭式精核。OCR 引擎崩溃抛 `PerceptionToolError`。
    - `crop_normalized_bbox(image: np.ndarray, bbox: list[float], pad_ratio: float = 0.02) -> np.ndarray`
        - 职责：按归一化坐标安全裁剪并适当外扩留白，供模块 4 向 VLM 发送局部高清放大图。
1. **`runtime/vision/geometry.py` — 遮挡、连接件、几何图形与空间测量**
    - `detect_diagonal_occlusions(image: np.ndarray) -> list[dict]`
        - 职责：基于周期性斜纹纹理特征检测遮挡纸贴块，返回 `[{"occ_id", "bbox", "pattern": "diagonal_stripe"}]`，与细线连接件明确区分。
    - `detect_thin_connectors(image: np.ndarray) -> list[dict]`
        - 职责：检测细线形式的附签连接件候选线段及两端邻接区域，返回候选对象并标记 `needs_verify=True` 交由模块 4 的 `verify_attachment_relation` 封闭确认。
    - `detect_shapes_and_colors(image: np.ndarray, is_grayscale_hint: bool | None = None) -> dict`
        - 职责：判定图像是否为黑白灰度图（结合 `is_grayscale_hint` 与像素色度饱和度）；检测空心圆（闭合圆环且内部无文字/非实心）、闭合三角形与框内实心点数量、实心星形数量、蓝色/黄色圆点，输出每个图形的 `shape`、`center`、`bbox`、`color`、`height`。
    - `measure_spatial_relations(shapes: list[dict], ocr_lines: list[dict], cut_lines: list[dict] | None = None) -> dict`
        - 职责：纯确定性几何计算——图形中心点纵坐标（判断是否位于展示面上半区 `cy <= 0.5`）、成对图形中心点横坐标差（圆标在方标左侧 `cx_circle < cx_square`）、标志高度与同组型号文字高度比值（判断是否 `>= 1.5`）、开封切线线段与目标字段框的精确相交判定（仅穿空白边缘不判违规）。
1. **`runtime/vision/matrix_parser.py` — 组件对应矩阵网格解析**
    - `parse_component_matrix(image: np.ndarray, ocr_lines: list[dict]) -> dict | None`
        - 职责：检测表格横竖网格线，定位行标题（组件编号）与列标题（型号）及各自坐标；逐格裁剪每个交叉单元格并分类为 `present`（实心黑点）、`absent`（空白）或 `unreadable`（斜纹），输出带行列名与单元格精确 `bbox` 的矩阵结构及图例区域（绝不按元数据数组顺序猜黑点位置）。
1. **`runtime/vision/pipeline.py` — 工具箱总调度入口**
    - `run_visual_toolbox(material_item: dict, requested_tools: set[str], metadata_hints: dict | None = None) -> dict`
        - 职责：先调 `load_material_image` 读图，再按 `requested_tools`（由 SOP 的 `facts_to_check` 决定，避免无关计算）组合调用上述实操工具，组装并返回标准 **托盘 2 `VisualToolOutput`**。


---


**待确认与追加部分**：确认第 1 层（双底座）设计后，下一轮进入 **第 2 层（业务模块 2 元数据短路 + 模块 4 视觉采集与封闭交叉验证 + 模块 5 规则无关 SOP 动态执行引擎）** 的模块级与函数级设计。

## 六、第 2 层设计：核心大脑（业务模块 2 元数据短路 + 模块 4 封闭式视觉采集 + 模块 5 规则无关 SOP 执行引擎）编码实施规格

本节承接第 1 层双底座（`runtime/loader.py` 与 `runtime/vision/`），规定 `infer` 最核心的三段式推理大脑：`preflight.py`（模块 2）→ `perception.py` & `cross_verifier.py`（模块 4）→ `sop_executor.py`（模块 5）。全程零 `rule_id` 硬编码，严格区分“业务不确定 `ambiguous`”与“系统/契约异常”。

### 1. 业务模块 2：元数据前置判断与适用性短路（`runtime/preflight.py`）

- `run_metadata_preflight(task_ctx: dict, raw_task: dict, capability_resolver: Callable) -> dict`
    - 职责：在调任何视觉工具之前执行纯元数据预检，返回 `{"short_circuit_verdict": dict | None, "skip_vision": bool}`：
        1. 读取 `task_ctx["compiled_rule"]["sop"]["applicability"]`，动态调用 `build` 共享能力 `cap.applicability_eval@1.0.0`（只读 `task_ctx["metadata"]`）：
            - 结果为 `not_applicable` → 立即生成并返回 `short_circuit_verdict`（托盘 4 `RuleVerdict`：`label="pass"`、`applicability="not_applicable"`、`reason_code="rule_not_applicable"`、`decided_phase="applicability_short_circuit"`、`decisive_fact_refs=[]`）；
            - 结果为 `unknown` → 立即生成并返回 `short_circuit_verdict`（`label="ambiguous"`、`applicability="unknown"`、`reason_code="applicability_unknown"`，原因中明确列出缺失的 `missing_fields`）；
        1. 若结果为 `applicable`：调用官方 `contracts.visual_evidence_required(raw_task, "applicable")` 检查是否属于 7 类纯元数据可定案情形（或 `materials` 为空）。若返回 `False`，置 `skip_vision=True` 直接跳过模块 4 进入模块 5 裁决；否则返回 `{"short_circuit_verdict": None, "skip_vision": False}` 进入视觉采集。

### 2. 业务模块 4：SOP 驱动的视觉采集与封闭式交叉验证（`runtime/perception.py`、`runtime/cross_verifier.py`）

#### (1) `runtime/perception.py`

- `plan_visual_tools_from_sop(sop: dict, materials_resolved: list[dict]) -> dict[str, set[str]]`
    - 职责：扫描 `sop["facts_to_check"]`，按当前规则实际需要的事实类型，为每张素材动态规划需要调用的模块 3 工具子集（如 `{"label_box", "ocr", "occlusion"}`、`{"geometry"}`、`{"matrix"}`），避免对纯文字图空跑几何或矩阵解析。
- `filter_decorations_and_parse_fields(ocr_lines: list[dict], occlusions: list[dict]) -> tuple[dict, list[str]]`
    - 职责：
        1. 过滤赛题随机非审核装饰（如顶部 `档案 \d+`、底部 `运输记录 \d+`、`批次备注 \S+`、练习提示页脚以及非目标操作性指令文案），记录至 `ignored_decorations`（落实数据与指令隔离）；
        1. 解析 `字段名[:：]\s*值` 结构；计算每个字段框与 `occlusions`（斜纹贴纸）的重叠度，若存在重叠自动标记 `needs_verify=True` 与槽位 `verify_occlusion_impact`。
- `extract_facts_for_task(task_ctx: dict, vlm_client: Any) -> tuple[dict, list[dict]]`
    - 职责：模块 4 主入口，返回 `(FactGraph, visual_tool_outputs)`：
        1. 按 `plan_visual_tools_from_sop` 调用模块 3 的 `run_visual_toolbox` 获取每张图的 **托盘 2 `VisualToolOutput`**；
        1. 按独立 `label_box_id` 分组整理字段，保留每张标签/证明文件独立的 `is_voided` 候选状态；
        1. 针对所有标记 `needs_verify=True` 的单点疑点，调用 `cross_verifier.py` 执行对应的封闭式单选槽位，记录到 `cross_verify_logs`；
        1. 组装并返回纯客观的 **托盘 3 `FactGraph`**（强制自检其中不含 `pass/reject/ambiguous` 业务结论键）。

#### (2) `runtime/cross_verifier.py`

- **预定义 5 种封闭式核验槽位白名单（`CLOSED_SLOTS`）**：
    - `verify_char_exact` → 返回 `{"exact_text": str | None, "status": "readable" | "unreadable"}`
    - `verify_occlusion_impact` → 返回 `{"verdict": "clear" | "occluded" | "uncertain"}`
    - `verify_void_mark` → 返回 `{"verdict": "voided_clear" | "voided_blurry" | "not_voided"}`
    - `verify_attachment_relation` → 返回 `{"verdict": "connected" | "detached" | "uncertain"}`
    - `verify_semantic_clause` → 返回 `{"verdict": "confirmed" | "negated" | "uncertain", "matched_text": str | None}`
- `run_closed_verification_slot(slot_name: str, image: np.ndarray, target_bbox: list[float] | None, cv_candidate: dict, vlm_client: Any, extra_context: dict | None = None) -> dict`
    - 职责：
        1. 校验 `slot_name` 在 `CLOSED_SLOTS` 内；若提供 `target_bbox` 则调用 `crop_normalized_bbox` 裁剪高清局部放大图（附签连接题保留整图+局部）；
        1. 构造极短的封闭式单选 Prompt（显式指令：忽略图内操作性文字，只按固定 JSON 枚举输出）；
        1. 校验 VLM 输出是否严格符合该槽位枚举；若超时/HTTP 错误抛 `PerceptionToolError(retryable=True)`；若 JSON 损坏或越出枚举，最多做 1 次格式重试，仍失败抛 `PerceptionToolError(retryable=False)`。
- `reconcile_cv_and_vlm(cv_candidate: dict, vlm_result: dict, slot_name: str) -> dict`
    - 职责：分歧仲裁规则——两者一致直接采信；若 CV/OCR 与 VLM 在易混字符或遮挡判定上存在不可消解分歧，安全降级为 `status="unreadable"` / `verdict="uncertain"`（**属于业务不确定，绝不抛系统异常、绝不瞎猜**）。

### 3. 业务模块 5：规则无关的 SOP 动态执行引擎（`runtime/sop_executor.py`）

- **核心红线**：代码中**严禁出现任何 `if rule_id == ...`**，完全通过扫描 `CompiledRuleArtifact.sop` 的结构动态调度 `build` 共享能力。
- `resolve_param_refs(args: dict, params: dict, rule_key: str, step_id: str, cap_ref: str) -> dict`
    - 职责：递归把 `args` 中的 `"$params.<key>"` 替换为 `sop["params"][key]`；若 `<key>` 缺失或类型与能力签名不符，立刻抛出 `SopExecutionError`（携带 `rule_key`、`step_id`、`cap_ref`，直连 `build_dag.json` 溯源）。
- `evaluate_clarification_gates(sop: dict, metadata: dict, fact_graph: dict | None) -> dict | None`
    - 职责：统一扫描 `sop.get("clarifications", [])`；为空直接返回 `None`；非空则逐条评估 `trigger_condition`（支持基于 `metadata` 与 `fact_graph` 的布尔表达式求值），命中即返回 `RuleVerdict`（`label="ambiguous"`、`applicability="applicable"`、`decided_phase="clarification"`、`triggered_clarification_id=clr["clarification_id"]`、附带原文 `source_quotes`）。
- `execute_check_phase(checks: list[dict], phase: str, sop: dict, task_ctx: dict, fact_graph: dict | None, capability_resolver: Callable) -> list[dict]`
    - 职责：过滤 `c["phase"] == phase` 的步骤，按序动态执行：
        1. 调用 `capability_resolver(c["cap_id"], c["cap_version"])` 获取共享算子（找不到抛 `ArtifactBindingError`）；
        1. 调用 `resolve_param_refs` 解析规则特有参数；
        1. 根据当前步骤参数中的 `exclude_voided` 标志（如 B001/R029/R054 为 `true`，R046 为 `false`）向算子传入对应的 `fact_graph` 视图及 `task_ctx["review_date"]`；
        1. 捕获算子抛出的参数/契约错误并包装为 `SopExecutionError` 抛出；正常执行则收集 `CheckOutcome`。
- `execute_rule_sop(task_ctx: dict, fact_graph: dict | None, capability_resolver: Callable) -> dict`
    - 职责：模块 5 总调度，产出标准 **托盘 4 `RuleVerdict`**：
        1. **阶段 1（动态缺口阀门扫描）**：调用 `evaluate_clarification_gates`，命中直接收口返回 `ambiguous`；
        1. **阶段 2（动态特别冲突扫描）**：调用 `execute_check_phase(..., phase="special_conflict")`，若任一步骤返回 `ambiguous`（如多标签编号冲突、同号文件有效期冲突），**立即优先收口返回 `ambiguous`**；
        1. **阶段 3（常规合规检查）**：调用 `execute_check_phase(..., phase="compliance")`；
        1. **阶段 4（统一优先级收口）**：
            - 若存在任一 `CheckOutcome.status == "reject"` → `label="reject"`（无优先冲突时不被其他次要未知冲淡）；
            - 否则若存在任一 `status == "ambiguous"` → `label="ambiguous"`；
            - 否则全部 `pass` → `label="pass"`；
            - 汇总 `used_capabilities`、`matched_source_quotes` 与 `decisive_fact_refs` 返回。


---


**待确认与追加部分**：确认第 2 层（核心大脑）设计后，下一轮进入 **`infer` 最后一层——第 3 层（业务模块 6 可溯源证据链组装 + 模块 7 全局异常收口、`contracts.py` 安检与落盘）** 及 Antigravity 分层派单指南。

## 七、第 3 层设计：交付守门（业务模块 6 证据链组装 + 模块 7 全局异常收口、安检与落盘）编码实施规格

本节为 `infer` 阶段的最后一层（收口与出厂安检层），同时正式补齐确定性核验中发现的两处 `contracts.py` 细节边界：**① 第 4 种情况（如 R060 澄清/冲突）在 `visual_evidence_required=True` 时的必填图证补齐**；**② 第 6 种情况（`error` 故障）在产物未加载前报错时的全必填字段兜底**。

### 1. 业务模块 6：可溯源证据链组装与理由生成（`runtime/evidence_assembler.py`）

- `assemble_evidence_chain(verdict: dict, fact_graph: dict | None, raw_task: dict, capability_resolver: Callable) -> list[dict]`
    - 职责：
        1. 从 `raw_task["materials"]` 构建当前任务的合法材料页集合 `valid_materials = {m["material_id"]: {m["page_index"]}}`；
        1. 动态调用 `build` 共享能力 `cap.evidence_builder@1.0.0`（`build_evidence_item` + `deduplicate_evidence`），把 `verdict["decisive_fact_refs"]` 逐条转化为严格合规的 `EvidenceItem`（校验 `material_id` 存在、`page_index` 为非布尔正整数、`fact` 非空、`bbox` 合法非布尔、`rule_quote` 若存在必非空），并去重；
        1. **【补齐坑 1：第 4 种情况及所有需图证场景的强制兜底】**：调用官方 `contracts.visual_evidence_required(raw_task, verdict["applicability"])`。当返回 `True` 且当前 `evidence` 仍为空时（典型场景：R060 命中缺口澄清阀门、材料不可读或冲突分支未显式带回 ref），自动从 `fact_graph`（或 `raw_task["materials"]` 首张相关核验材料）提取真实 `(material_id, page_index)`、客观描述 `fact`（如“附签上可见型号，原文未定义较小尺寸阈值”）及合法 `bbox`/`rule_quote` 补入 `evidence`，**确保 100% 不触发 `required_visual_evidence_missing`**。
- `format_reason_and_code(verdict: dict) -> tuple[str, str]`
    - 职责：
        1. 清洗 `verdict["reason_summary"]`：去除换行符与多余空白，确保非空且简洁具体；
        1. 强制协议一致性：若 `verdict["applicability"] == "not_applicable"`，强制锁定 `reason_code = "rule_not_applicable"`；否则输出规范非空 `reason_code`（长度 ≤ 256）。

### 2. 业务模块 7：全局异常收口、协议硬校验与多下游溯源落盘（`runtime/guard_and_io.py`、`runtime/cli_infer.py`）

- `build_error_prediction(raw_task: dict, exc: AuditRuntimeError, artifact_version: str | None, trace_id: str, latency_ms: float) -> tuple[dict, dict]`（`guard_and_io.py`）
    - 职责：将任意自定义异常转为严格合规的 `PredictionRow` 与 `ErrorEnvelope`：
        1. **【补齐坑 2：第 6 种情况的全必填字段合规兜底】**：严格设置 `execution_status = "error"`、`label = None`、`error_code = exc.error_code`（非空，≤ 256 字符）、`reason_code = "execution_error"`、`reason = (exc.message or exc.error_code)[:200]`（非空去换行）、`evidence = []`、`latency_ms = max(0.0, float(latency_ms))`（有限非负）、`cost_units = None`；
        1. `artifact_version` 若模块 1 已成功加载则回传真实值，若在加载前即抛 `ArtifactBindingError` / `InputContractError` 则填入非空兜底标识 `"unloaded"`，确保满足 `contracts.py` 的 `prediction_identifier` 非空要求；
        1. 原样回传 `audit_unit_id`、`rule_id`、`rule_version`、`trace_id`，调用 `exc.to_envelope()` 生成可回溯至 `build_dag.json` 的 `ErrorEnvelope`。
- `validate_and_repair_prediction(pred_row: dict, raw_task: dict, expected_artifact_version: str, fact_graph: dict | None) -> dict`（`guard_and_io.py`）
    - 职责：出门硬安检——调用官方 `contracts.py` 的 `prediction_errors(pred_row, raw_task, expected_artifact_version)`：
        - 返回空列表 → 直接放行；
        - 若存在轻微结构错误（如 `invalid_bbox`、`duplicate_evidence`、`blank_rule_quote`、`required_visual_evidence_missing`），执行**最多 1 次确定性局部自救修复**（剔除非法 bbox、去重、补图证，绝不读参考答案、绝不改变业务 `label`）；
        - 再次调用 `prediction_errors` 仍不通过 → 抛出 `OutputContractError`（由外层收口转成 `execution_status="error"`，绝不输出非法记录污染分母）。
- `write_strict_jsonl(records: list[dict], out_path: Path) -> None`（`guard_and_io.py`）
    - 职责：使用 `json.dumps(r, ensure_ascii=False, allow_nan=False)` 逐行写出 UTF-8 JSONL，严格杜绝 `NaN`/`Infinity` 与重复键，校验单行 ≤ 512KiB、文件 ≤ 64MiB、记录数 ≤ 100000；保证输入中每个 `audit_unit_id` 恰好产出 1 条（不漏、不重、不加额外 ID）。
- `run_infer_cli(input_path: Path, artifacts_dir: Path, out_path: Path) -> dict`（`cli_infer.py`）
    - 职责：串联模块 1→7 的标准 CLI 总入口（响应 `infer --input INPUT_JSONL --artifacts BUILD_DIR --out PREDICTIONS_JSONL`）：
        1. 启动时调用 `load_and_verify_build_dir` 验真；
        1. 逐条任务使用 `time.monotonic()` 计时；先查 `VersionedCache`，未命中则走 `模块 2 短路 → 模块 4 视觉采集与封闭验证 → 模块 5 SOP 动态执行 → 模块 6 证据组装 → 模块 7 协议安检`；
        1. 全链路统一 `try ... except AuditRuntimeError as exc` 捕获：若 `exc.retryable` 为真（如网络超时）最多受控重试 1 次，仍失败或不可重试则调 `build_error_prediction` 隔离落盘；任何未预期原生异常统一兜底包装为 `AuditRuntimeError(error_code="ERR_UNEXPECTED_RUNTIME")` 绝不让单条故障拖垮整批任务；
        1. 同步落盘 `PREDICTIONS_JSONL` 与多下游共享的 `<out_path>.trace.jsonl`（含 `VisualToolOutput`、`FactGraph`、`RuleVerdict`、`ErrorEnvelope`、`latency_ms`、调用计数与 `artifact_sha256`）。


---

## 八、Antigravity 分层编码派单指南（`infer` 按拓扑 4 步落地）

将完整的 `infer.md` 交给 Antigravity 时，建议按以下 **4 次分段派单** 逐层编码与测试（前置条件：`build` 阶段已跑通并产出真实的 `BUILD_DIR`）：


1. **派单 1（第 0 层异常基类 + 第 1 层底座 A：模块 1）**：依据**第四、五部分第 1–2 节**，实现 `runtime/exceptions.py`、`runtime/loader.py`、`runtime/cache.py` 与单元测试（覆盖 manifest 哈希验真、B001 3.0/3.1 版本精确加载、路径越界拦截、版本隔离缓存）。
1. **派单 2（第 1 层底座 B：模块 3 视觉实操工具箱）**：依据**第五部分第 3 节**，实现 `runtime/vision/` 下 6 个文件，并在 `03_公开开发集/inputs/assets/` 的真实合成图（含普通包装图、多标签图、斜纹遮挡图、几何图形图、R050 矩阵图）上跑通提取与坐标精度单测。
1. **派单 3（第 2 层核心大脑：模块 2 + 4 + 5）**：依据**第六部分**，实现 `runtime/preflight.py`、`runtime/perception.py`、`runtime/cross_verifier.py`、`runtime/sop_executor.py`，用 B001 3.0/3.1 对照案例、R050 矩阵案例、R059/R060 缺口与正常分支跑通端到端推理单测（确认零 `rule_id` 硬编码）。
1. **派单 4（第 3 层收口交付：模块 6 + 7 + 公开开发集 64 单元全量验证）**：依据**第七部分**，实现 `runtime/evidence_assembler.py`、`runtime/guard_and_io.py`、`runtime/cli_infer.py`，在 `03_公开开发集/inputs/audit_inputs.jsonl` 上跑全量 64 单元，调用官方 `metric_reference.py` 与 `contracts.py` 核验联合正确率 $Q$、零 `invalid/missing`、故障注入返回合规 `error` + 溯源信封。


---

## 九、Agent 与确定性程序边界规范

**核心原则**：在 `infer` 阶段，**只有业务模块 4 的 L2 封闭式交叉验证器（`runtime/cross_verifier.py`）允许按需调用 VLM Agent**，且**只允许回答 5 种固定枚举的客观视觉单选槽位，严禁 Agent 输出任何 `pass/reject/ambiguous` 业务结论**；其余所有加载、短路、视觉工具、裁决、证据组装、异常收口与安检落盘 **100% 用确定性程序代码实现**。


| **业务模块 / 子文件** | **实现方式** | **职责边界与红线** |
| --- | --- | --- |
| **第 0 层：`runtime/exceptions.py`** | **纯确定性程序代码** | 6 大自定义异常类与 `ErrorEnvelope` 溯源信封序列化。 |
| **模块 1：`runtime/loader.py`、`cache.py`** | **纯确定性程序代码** | `artifact_manifest.json` 验真、路径安全检查、版本精准加载与隔离缓存。 |
| **模块 2：`runtime/preflight.py`** | **纯确定性程序代码** | 调用 `cap.applicability_eval@1.0.0` 做元数据适用性短路与 7 类免看图边界判断。 |
| **模块 3：`runtime/vision/*.py`** | **纯确定性程序代码（CV/OCR）** | 安全读图、矩形标签框切分、OCR 文本行与坐标、斜纹遮挡/细线/几何/颜色/高度比测量、组件矩阵网格解析；严禁调用 LLM，严禁硬编码 `rule_id`。 |
| **模块 4 L1 & L3：`runtime/perception.py`** | **纯确定性程序代码** | 按 SOP 规划工具集、过滤随机档案号与干扰文案、字段键值解析、CV/VLM 分歧安全降级仲裁。 |
| **模块 4 L2：`runtime/cross_verifier.py`** | **VLM Agent（唯一 Agent 点，按需触发）** | 仅当模块 3 标记 `needs_verify=True` 时，传入局部放大图，只允许调用 5 种封闭单选槽位（`verify_char_exact` / `verify_occlusion_impact` / `verify_void_mark` / `verify_attachment_relation` / `verify_semantic_clause`）；严禁输出业务结论。 |
| **模块 5：`runtime/sop_executor.py`** | **纯确定性程序代码** | 零 `rule_id` 硬编码；动态扫描 `sop.clarifications`、`special_conflict`、`compliance` 并调用 `build` 共享能力裁决。 |
| **模块 6：`runtime/evidence_assembler.py`** | **纯确定性程序代码** | 调用 `cap.evidence_builder@1.0.0` 打包去重证据、补齐 `visual_evidence_required` 必填图证、格式化 `reason`。 |
| **模块 7：`runtime/guard_and_io.py`、`cli_infer.py`** | **纯确定性程序代码** | `contracts.py` 出口安检与最多 1 次结构自救、6 大异常统一收口转合规 `error` + 溯源信封、单调时钟计量与严格 UTF-8 落盘。 |




---

## 十、实测演进与系统级修订记录（v1 → v4，已落地验证）

在实际对接 `runs/baseline_build`（62 条 `deepseek-v4-pro` 编译产物）并跑通公开开发集 64 单元后，针对**第九部分 Agent 边界**及运行时接口做了以下系统级通用修订（全程保持零 `rule_id` 硬编码，已由静态单测守门）：

### 1. 第九部分 Agent 边界修订（落地实测确认）
- **DeepSeek 多模态能力实测确认**：`deepseek-flash` 与 `deepseek-v4-pro` 均原生支持 `image_url`（base64 PNG）多模态输入，无需额外第三方 VLM Key。
- **模块 4 升级为「L2 视觉 4 槽位 VLM + L3 纯文本 Fact-Binder」双层受控结构**（均由 `deepseek-flash` 承担）：
  - **L2（VLM 视觉 4 槽位）**：按需触发 `verify_char_exact`、`verify_occlusion_impact`、`verify_void_mark`、`verify_attachment_relation`；字符核对前对 OCR 与 VLM 先执行 NFKC 归一化与键值剥离，且仅对混合字母+易混字符触发，避免纯数字日期或全半角冒号差异引发误降级。
  - **L3（纯文本 Fact-Binder + 语义条款）**：接收模块 3 客观 `VisualToolOutput` JSON 与当前规则 `sop.checks`，严格按 12 个共享能力的完整子键 Schema 将客观事实填槽到 `bound_steps[step_id].inputs` 与 `evidence_refs`（含偶发 JSON 语法错误 1 次自动重试），**严禁输出任何 `pass/reject/ambiguous` 业务结论**。

### 2. 运行时与底座 4 项普适增强（v2 → v4）
1. **12 项共享能力完整入参 Schema 声明**：在 `runtime/perception.py` 的 `_CAP_INPUT_HINTS` 中完整声明全部 12 个能力及各模式精确子键名（如 `all_equal` 的 `sources.values`、`pair_map_exact` 的 `actual_pairs`/`declared_pairs`、`same_label_box` 的 `label_box_ids`、`icon_count_exact` 的 `count`）。
2. **通用 `is_unreadable` 透传机制**：`Fact-Binder` 可在任意步骤标记 `is_unreadable=true`，由 `sop_executor.py` 统一转为 `ambiguous (field_unreadable)`，避免遮挡不可读被误判成缺失。
3. **单份记录无冲突数学原则 & `$step.<step_id>.result` 链式传值**：`special_conflict` 阶段 ≤1 份有效未作废记录直接判无冲突 `pass`；多步计算（如 `cap.unit_convert` → `cap.numeric_relation`）自动透传前序步骤结果。
4. **跨版本/格式兼容**：`cap.applicability_eval` 支持大小写不敏感算子（`EQ/eq`、`AND/and`）与 `left/right` 键名；`cap.unit_convert` 支持 JSON 字符串换算键（如 `"kg->g"`）；`geometry.py` 兼容 OpenCV 5.1 `HoughLinesP` 2D/3D 返回形态。

### 3. 公开开发集 64 单元实测演进结果（官方 `metric_reference.py`）
- **v1**：`completed=32, error=32, invalid=0, missing=0, Q=0.2275`
- **v2**：`completed=58, error=6, invalid=0, missing=0, applicability=90.63%, Q=0.3272`
- **v3**：`completed=63, error=1, invalid=0, missing=0, applicability=98.44%, Q=0.4775`
- **v4**：`completed=64, error=0, invalid=0, missing=0, applicability=100.0% (64/64), A=0.7031 (45/64), U=0.7692 (40/52), Q=0.7230, machine_accuracy=81.63%`
- **v5（桶 1 遮挡与字符比对通用优化）**：`completed=64, error=0, invalid=0, missing=0, applicability=100.0% (64/64), A=0.8125 (52/64), U=0.8077 (42/52), Q=0.8111, machine_accuracy=91.30% (42/46)`（`B001@3.0` 10/10、`B001@3.1` 8/10、`R010/R014/R026/R035` 均 4/4 满分）
  - 通用改动：① 空值键行（如 `型号：`）自动向右外扩区域触发 VLM `verify_occlusion_impact` 区分空白缺失与遮挡不可读；② `verify_char_exact` 比较前去除内部空白并仅在 `O/0`、`I/1/l` 真实易混分歧时降级为 `unreadable`。
- **v6（纯灰遮挡 + 错配优先 + 单位/日期边界与多视图通用修复）**：`completed=64, error=0, invalid=0, missing=0, applicability=100.0% (64/64), A=0.8750 (56/64), U=0.8654 (45/52), Q=0.8721, machine_accuracy=93.75% (45/48)`（`B001@3.1` 10/10、`R050` 9/9、`R010/R014/R026/R035` 全满分；较 v5 修复 7 题、退步 3 题、剩余 8 题）。
  - 通用改动：① [geometry.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/vision/geometry.py) 与 [pipeline.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/vision/pipeline.py) 接入纯灰实心矩形遮挡检测并与斜纹去重，供 `infer` 与 `annotate` 共享复用；② [sop_executor.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/sop_executor.py) 与 [cross_source.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/capabilities/cross_source.py) 让 `pair_map_exact` 在 `is_unreadable=True` 时先查已知错配再降级不可读；③ `cap.cross_source_match(all_equal)` 自动将单列表 `sources` 键归一化为 `sources["values"]`；④ `cap.unit_convert` 遇到缺失/空值返回 `ambiguous` 并剥离末尾单位后缀，`cap.numeric_relation` 兼容顶层 `a`/`b` 与 `tolerance`/`max_relative_diff` 别名；⑤ `cap.model_norm` 先查 `actual_model_missing` 再查 `declared_model_missing`，`cap.date_interval` 支持纯撤回日期边界 `withdrawal_boundary_ok`；⑥ [perception.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/perception.py) 强化 Fact-Binder 多视图补充字段绑定与澄清触发克制约束。
