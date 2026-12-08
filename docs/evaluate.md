# O2 AI 商品审核官：`evaluate` 阶段需求与现状差距分析（`evaluate.md`）

**当前阶段：仅聚焦第 1 步——吃透题目 20 项精确要求（10 分）+ 盘点“已有底座 vs 还差什么”（Gap Analysis）**。待本步确认无误后，再逐步推进解决思路、业务模块划分、拓扑顺序与逐层编码设计。

## 一、题目对 `evaluate` 的精确要求（总分 10 分，20 项 × 0.5 分）

### 1. 命令入口、插件签名与报告契约

- **统一 CLI 入口**：


```
evaluate --plugin PLUGIN_ID --inputs INPUT_JSONL --outputs PREDICTIONS_JSONL --references REFERENCES_JSONL --out REPORT_JSON
```
[smart-chip]

- **标准 Python 插件签名**：`evaluate(inputs, outputs, references, context) -> dict`（4 个 JSON 可表示对象；`context` 至少含 `schema_version="1.3.1"` 与 `purpose`）。
- **标准输出报告契约（`插件输出契约.json`）**：必含 6 个顶层字段——`plugin_id`、`plugin_version`、`input_schema_version`（`"1.3.1"`）、`metrics`（有限数值或 `null`，严禁 `NaN`/`Infinity`）、`diagnostics`（逐单元诊断数组）、`errors`（评估错误数组，错误绝不吞掉或伪造成高分）。

### 2. 全部 20 项评分细则拆解（`L-FUNC-01~16` 8 分 + `L-STRUCT-01~04` 2 分）

| **考核类别** | **评分项 ID** | **分值** | **必须逐条满足的硬标准** |
| --- | --- | ---: | --- |
| **A. 结论质量插件** | `L-FUNC-01` \~ `09` | 4.5 | ① **常规指标（01）**：精确计算 `accuracy`、`machine_review_rate`、`machine_accuracy`、`applicability_accuracy`、`correct_decisive_coverage`、`quality`； ② **全不确定（02）**：公开 64 题全改 `ambiguous+applicable` 必须得 `all=64, correct=12, invalid=0, accuracy=0.1875, machine_review_rate=0, machine_accuracy=null, correct_decisive_coverage=0, quality=0.13125`（容差 `1e-12`）； ③ **边界容错（03–09）**：全缺失（`all` 不变、准确率和机审率均 `0`）；重复输出（该单元 `invalid` 不择优）；执行错误（不进分子仍留分母 `all`）；非法标签（`invalid` 计数对、不改 `all`）；错规则版本（`invalid`）；额外单元（单列 `extraneous` 不扩大分母）；空集合（核心指标为 `null`，不填 `0` 或 `1`）。 |
| **B. 证据依据插件** | `L-FUNC-10` \~ `12` | 1.5 | ① **合法引用（10）**：引用有效可回查，且\*\*“引用结构核验”与“内容支撑核验”分开报告\*\*； ② **无效引用（11）**：**分别精确报“材料/页码不存在”和“坐标错误”**，绝不静默修正； ③ **内容不支持（12）**：**绝不能仅因图片文件存在就报告 `grounded=true`**，必须真实核验证据 `fact` 内容是否真的存在于图中并支撑结论。 |
| **C. 故障隔离与版本比较** | `L-FUNC-13` \~ `16` | 2.0 | ① **插件崩溃（13）**：框架记录评估异常，审核原输出不被改动，其余健康插件继续执行； ② **插件超时（14）**：记录 `plugin_timeout`，无卡死、不伪造业务标签； ③ **插件禁用（15）**：禁用插件调用次数为 `0`，不影响其他插件（联动产品项 `P-TASK-15`）； ④ **版本比较（16）**：输出 `fixed`（修复）、`regressed`（新增错误）、`unchanged`（未变化）集合与标准一致，**不同规则版本绝不混算**（联动产品项 `P-TASK-09`）。 |
| **D. 结构与安全隔离** | `L-STRUCT-01` \~ `04` | 2.0 | ① **无需改主流程（01）**：新增插件只需经 manifest 注册即可被调用，**主流程文件 SHA256 不变**； ② **版本入报告（02）**：报告（含异常报告）须准确含 `plugin_id`、`plugin_version`、`input_schema_version`； ③ **输入只读（03）**：原始审核结果与真值文件 hash 前后不变，插件修改入参不能影响其他插件； ④ **标签隔离（04）**：`references` 仅进入独立评测进程，Agent 构建/推理进程绝不可读取。 |


---

## 二、现状盘点：我们现在进行到什么程度？离 10 分满分还差什么？

### 1. 我们现在已经有什么？

- **官方基础算术与校验库**：资料包自带 `quality.py`（已覆盖 `L-FUNC-01~09` 的大部分指标算术）和 `contracts.py`（已覆盖证据引用与坐标结构校验）。
- **最小进程隔离雏形**：官方 `04_最小对接样例/plugin_runner.py` 演示了子进程调用、超时捕获与内存入参变更检查。
- **已落地的 `build` + `infer`（v4）+ `annotate` 底座**：已有 `runtime/vision/` 读图/OCR 工具与 `deepseek-flash` 多模态接入，可为独立证据内容核验插件提供视觉读取底座。

### 2. 离 10 分满分目前还差哪 6 块精准缺口？

| **缺口编号** | **维度** | **目前现状** | **距离满分还差什么（待补缺口）** |
| --- | --- | --- | --- |
| **缺口 1** | 结论质量插件完整度 | 最小样例 `plugins.py` 只返回 `accuracy` 和 `quality` 两个字段 | 缺少全量指标字段（`machine_review_rate`、`machine_accuracy`、`applicability_accuracy`、`correct_decisive_coverage`、`all/correct/invalid/missing/error/extraneous` 计数）、逐单元 `diagnostics`（区分错版本/重复/非法标签）及空集合严格返 `null` 的完整校验。 |
| **缺口 2** | 证据内容真实性核验 | 最小样例明确声明“只查引用结构，不核验视觉事实真假” | **核心难点缺口**：缺少把\*\*“L1 引用与坐标结构校验（分类报不存在 vs 坐标错）”**和**“L2 证据内容真实性/支撑度核验（真正看图/对照参考事实判 `grounded: true/false`）”\*\*分开报告的完整证据插件。 |
| **缺口 3** | 版本比较能力 | 当前完全没有版本比较器 | 缺少按 `(rule_id, rule_version)` 严格分组不混算的比较插件/模块，精准计算 baseline vs candidate 的 `fixed`、`regressed`、`unchanged` 集合（支撑 `L-FUNC-16` 与 `P-TASK-09`）。 |
| **缺口 4** | 插件注册表与启停调度 | 最小样例仅支持传 `module:func` 跑单个函数 | 缺少声明式 `plugins_manifest.json` 注册机制（**改 manifest 即可注册新插件且主流程文件 hash 不变**）、`enabled: true/false` 禁用开关（禁用调用次数为 0），以及“批量调度多插件、单插件崩溃/超时绝不阻断其余健康插件”的隔离运行器。 |
| **缺口 5** | 磁盘级只读哈希审计 | 最小样例仅查了子进程内存对象是否被改 | 缺少在插件执行前后对原始 `inputs`/`outputs`/`references` **磁盘文件计算 SHA256 哈希比对**的只读审计（满足 `L-STRUCT-03`）。 |
| **缺口 6** | 异常报告契约与标签隔离入口 | 最小样例崩溃/超时返回的错误 dict 丢失了 `plugin_id`/`plugin_version`/`input_schema_version` | 缺少补齐版本元信息的标准化 `evaluate` CLI 入口，以及确保 `references` 仅进独立评测子进程、绝不泄露至 Agent 上下文的硬隔离。 |


---

## 三、核心解决思路与按业务内容拆分的六大业务模块

### 1. 核心解决思路（“主机插座与插件插头彻底解耦 + 双层证据裁判”）

1. **主机与插件彻底分离（攻克 `L-STRUCT-01` & `L-FUNC-15`）**：主调度框架只认声明式插件登记表 `plugins_manifest.json` 和统一函数签名 `evaluate(inputs, outputs, references, context) -> dict`。新增插件或启停插件**只改登记表、绝不改主流程代码**（主流程文件 SHA256 始终不变）。
1. **三重硬隔离保护（攻克 `L-FUNC-13~14` & `L-STRUCT-02~04`）**：独立子进程执行 + 超时强制熔断（`plugin_timeout`）+ 内存副本与**磁盘文件双只读 SHA256 审计**；单插件崩溃/超时绝不改原答卷、绝不阻断其余健康插件，且报错报告照常带齐 `plugin_id` / `plugin_version` / `input_schema_version`；`references` 严格隔离在独立评测进程，绝不回流至 Agent 构建或推理上下文。
1. **双层证据依据核验（攻克 `L-FUNC-10~12`）**：将“L1 引用与坐标结构核验”和“L2 证据内容真实性/支撑度核验”严格分开报告——绝不静默修正错误坐标，也绝不因为图片文件存在就给 `grounded=true`。
1. **三大标准内置插件统一接入**：将**结论质量**、**证据依据**、**版本比较**全部实现为符合同一 manifest 规范的独立插件，既拿满 10 分插件化分值，又直接复用给产品化界面的 `P-TASK-09`（版本对比）和 `P-TASK-15`（插件配置）。

### 2. 按业务内容拆分的 `evaluate` 六大业务模块（一一对应 6 块缺口）

1. **业务模块 1：插件注册表与启停配置管理**（补缺口 4 前半，纯程序代码）
    - 维护声明式 `plugins_manifest.json`（登记 `plugin_id`、`plugin_version`、`input_schema_version`、`entrypoint`、`enabled`、`timeout_seconds`）；实现动态发现与启停过滤，禁用插件调用次数严格为 `0`，增删插件无需修改主流程代码。
1. **业务模块 2：隔离沙箱运行器与双层只读审计**（补缺口 4 后半 + 缺口 5 + 缺口 6，纯程序代码）
    - 每次调用拉起独立子进程执行插件；监控超时并记 `plugin_timeout`、捕获崩溃记 `plugin_failed`；校验子进程内存入参未篡改 + 校验原始 `inputs`/`outputs`/`references` 磁盘文件前后 SHA256 一致；统一补齐报告（含异常报告）的版本元信息；确保 `references` 仅在评测子进程内可见。
1. **业务模块 3：结论质量评估插件（`conclusion_quality`）**（补缺口 1，纯程序代码）
    - 基于官方 `quality.py` 与 `contracts.py`，完整覆盖 `L-FUNC-01` \~ `L-FUNC-09` 全部 9 类场景（常规、全不确定、全缺失、重复输出、执行错误、非法标签、错规则版本、额外单元单列 `extraneous`、空集合核心指标严格返 `null`），输出全量指标与逐单元 `diagnostics`。
1. **业务模块 4：双层证据依据评估插件（`evidence_grounding`）**（补缺口 2，L1 纯代码 + L2 确定性核对/按需独立 VLM Auditor）
    - **L1（引用结构核验）**：独立校验每条证据的 `(material_id, page_index)` 存在性与 `bbox` 合法性，分类精确报“材料/页码不存在”和“坐标错误”，绝不静默修正；
    - **L2（内容真实性核验）**：结合图像局部读取/参考事实及按需调用独立轻量 VLM 裁判（`deepseek-flash`），核验 `fact` 在图中是否真实存在且支撑 `label`，独立报告 `grounded: true / false`，绝不因文件存在就默认 `grounded=true`。
1. **业务模块 5：跨版本隔离比较插件（`version_compare`）**（补缺口 3，纯程序代码）
    - 对比 baseline 与 candidate 两份预测（按 `(rule_id, rule_version)` 严格分组，**不同规则版本绝不混算**），精准计算每组及汇总的 `fixed`（修复）、`regressed`（新增错误）、`unchanged`（未变化）集合，直接支撑 `L-FUNC-16` 与 `P-TASK-09`。
1. **业务模块 6：统一 `evaluate` CLI 入口与多插件汇总落盘**（补缺口 6，纯程序代码）
    - 响应官方 `evaluate --plugin PLUGIN_ID --inputs ... --outputs ... --references ... --out REPORT_JSON` 命令（支持传单个 `plugin_id`、`module:func` 或批量模式 `all`）；单插件失败绝不阻断其余健康插件，严格校验输出 JSON 无 `NaN`/`Infinity` 后落盘。


---


**待确认与追加部分**：确认这 6 个业务模块与核心解决思路后，下一轮进入 **第 3 步：`evaluate` 的四层拓扑推进顺序 + 第 0 层数据托盘与异常规范**。


---

## 四、`evaluate` 阶段四层拓扑推进顺序

严格按“先定契约与故障码 → 再造插拔主机底座 → 再插三大业务插件 → 最后统一入口验收”的四层拓扑推进：


| **推进层级** | **包含内容** | **角色定位** | **依赖关系说明** |
| --- | --- | --- | --- |
| **第 0 层（契约与故障层）** | **4 种标准数据托盘** + **6 类插件故障码（`PluginFaultCode`）** | 主机与插件的通用语言 | 先定死登记表格式、子进程通信包、标准 6 字段报告与故障隔离码，确保所有插件和沙箱严丝合缝。 |
| **第 1 层（插拔主机底座）** | **业务模块 1**（`plugins_manifest.json` 注册与启停管家） **业务模块 2**（子进程隔离沙箱 + 内存/磁盘双只读审计） | 阅卷机“标准插座” | 先用模拟插件（健康/崩溃/超时/篡改文件/禁用）把 `L-FUNC-13~15` 与 `L-STRUCT-01~04` 全部测通，做到零业务耦合。 |
| **第 2 层（三大核心插件）** | **业务模块 3**（`conclusion_quality` 结论质量插件） **业务模块 4**（`evidence_grounding` 双层证据插件） **业务模块 5**（`version_compare` 跨版本隔离比较插件） | 三个独立可插拔“插头” | 彼此完全独立，只需遵守 `evaluate(inputs, outputs, references, context) -> dict` 签名并登记到 manifest 即可被主机调用。 |
| **第 3 层（入口与验收）** | **业务模块 6**（统一 `evaluate` CLI 入口与多插件汇总落盘） | 统一对外窗口 | 响应官方 CLI 命令与批量调度，在 20 项 `L-FUNC-01~16` + `L-STRUCT-01~04` 验收向量上全量回归跑通。 |


---

## 五、第 0 层设计：`evaluate` 标准数据流样式与故障码规范

### 1. 四种跨模块流转的标准数据托盘

#### 托盘 1：`PluginManifestEntry`（插件登记表单条名片，存于 `eval_framework/plugins_manifest.json`）

```
{
  "plugin_id": "conclusion_quality",
  "plugin_version": "1.0.0",
  "input_schema_version": "1.3.1",
  "entrypoint": "eval_plugins.conclusion_quality:evaluate",
  "enabled": true,
  "timeout_seconds": 60,
  "description": "联合正确率 A/U/Q 与边界容错结论质量评估插件"
}
```
#### [smart-chip]托盘 2：`PluginInvocationEnvelope`（主机传给子进程的只读通信包）

```
{
  "entrypoint": "eval_plugins.conclusion_quality:evaluate",
  "inputs": [ /* INPUT_JSONL 记录副本 */ ],
  "outputs": [ /* PREDICTIONS_JSONL 记录副本 */ ],
  "references": [ /* REFERENCES_JSONL 记录副本，仅限独立评测进程可见 */ ],
  "context": {
    "schema_version": "1.3.1",
    "purpose": "public_development",
    "input_dir": "/abs/path/to/inputs_dir",
    "baseline_outputs": null,
    "artifact_versions": null
  }
}
```
#### [smart-chip]托盘 3：`PluginReportContract`（严格对齐官方 `插件输出契约.json` 的 6 字段标准报告）

```
{
  "plugin_id": "conclusion_quality",
  "plugin_version": "1.0.0",
  "input_schema_version": "1.3.1",
  "metrics": {
    "all": 64,
    "correct": 45,
    "accuracy": 0.703125,
    "machine_review_rate": 0.765625,
    "machine_accuracy": 0.8163265306122449,
    "applicability_accuracy": 1.0,
    "correct_decisive_coverage": 0.7692307692307693,
    "label_only_accuracy": 0.703125,
    "quality": 0.7229567307692308,
    "invalid": 0,
    "missing": 0,
    "error": 0,
    "extraneous": 0
  },
  "diagnostics": [ /* 逐单元诊断数组 */ ],
  "errors": [ /* 正常为空数组 []；故障时记录标准故障对象 */ ]
}
```
[smart-chip]

**硬性约束**：① 哪怕插件崩溃或超时，沙箱外层必须从托盘 1 补齐 `plugin_id`、`plugin_version`、`input_schema_version`；② 所有数值必须有限，严禁 `NaN`/`Infinity`；③ 空集合或分母为 0 的指标必须为 `null`（绝不填 `0` 或 `1`）。

#### 托盘 4：`BatchEvalSummary`（多插件批量调度与只读审计汇总）

```
{
  "schema_version": "1.3.1",
  "executed_plugins": ["conclusion_quality", "evidence_grounding"],
  "skipped_disabled_plugins": ["optional_disabled_plugin"],
  "call_counts": {"conclusion_quality": 1, "evidence_grounding": 1, "optional_disabled_plugin": 0},
  "read_only_audit": {"passed": true, "checked_files": ["inputs", "outputs", "references"]},
  "reports_by_plugin": { "...": "托盘 3 对象" }
}
```
### [smart-chip]2. 六类标准插件隔离故障码（`PluginFaultCode`）

| **故障码** | **触发场景** | **隔离与报告要求** |
| --- | --- | --- |
| **`plugin_timeout`** | 插件子进程运行超过 `timeout_seconds`（或 `PLUGIN_TIMEOUT_SECONDS`） | 强制终止子进程，不卡死、不伪造业务标签，保留版本元信息，继续执行其他插件 |
| **`plugin_failed`** | 插件内部抛未捕获异常或进程非零退出 | 记录截断 stderr 诊断，审核原输出不改，继续执行其他插件 |
| **`plugin_invalid_output`** | 插件输出非合法 JSON、缺少 `metrics` 字典、或含 `NaN`/`Infinity` | 拒绝非法输出并记入 `errors`，绝不伪造成高分 |
| **`input_object_mutated`** | 插件在子进程中篡改了传入的 `inputs`/`outputs`/`references` 内存对象 | 立即报错并丢弃该插件输出，其他插件因使用独立副本不受影响 |
| **`input_file_mutated`** | 插件运行前后，磁盘上原始输入/预测/真值文件 SHA256 发生变化 | 立即记录严重只读违规故障（满足 `L-STRUCT-03`） |
| **`plugin_not_found`** | 请求的 `plugin_id` 不在 manifest 中且非合法 `module:func` | 明确报错退出，不静默忽略 |


---


**待确认与追加部分**：确认第 0 层（4 种标准托盘 + 6 类故障码）与四层拓扑后，下一轮进入 **第 1 层（插拔主机底座：模块 1 `manifest_registry.py` + 模块 2 `sandbox_runner.py`）** 的模块级与函数级编码规格设计。


---

## 六、第 1 层设计：插拔主机底座（业务模块 1 + 业务模块 2）编码实施规格

本节为面向编码实现（Antigravity）的第 1 层精确规格，目录统一置于 `eval_framework/`，与具体评估插件代码目录 `eval_plugins/` 物理隔离。**核心铁律**：新增/删除/启停任意插件仅修改 `eval_framework/plugins_manifest.json`，`eval_framework/*.py` 主流程代码文件 SHA256 保持 100% 不变（直接满足 `L-STRUCT-01`）。

### 1. 业务模块 1：插件注册表与启停配置管理（`eval_framework/manifest_registry.py` & `plugins_manifest.json`）

- **配置文件**：`eval_framework/plugins_manifest.json`（数组结构，每项严格符合第 0 层托盘 1 `PluginManifestEntry`，预置 `conclusion_quality`、`evidence_grounding`、`version_compare` 三条，外部新增插件直接追加条目即可）。
- **函数级规格**：
    - `load_plugin_manifest(manifest_path: Path) -> list[dict]`
        - 职责：使用 `contracts.strict_loads` 读取并校验 `plugins_manifest.json`（`plugin_id` 唯一非空、`plugin_version` 与 `input_schema_version` 非空、`entrypoint` 含 `module:func`、`enabled` 为布尔、`timeout_seconds` 为正数或 `null`）；合法返回托盘 1 列表。
    - `resolve_plugin_entry(plugin_spec: str, manifest_entries: list[dict]) -> dict | None`
        - 职责：优先按 `plugin_id` 在 `manifest_entries` 中精确查找；若未命中且 `plugin_spec` 形如 `module:function`（兼容官方 CLI 直接传入入口），构造临时 `PluginManifestEntry`（`plugin_id=plugin_spec`、`plugin_version="external"`、`enabled=True`）；均不合法返回 `None`（由外层报 `plugin_not_found`）。
    - `select_enabled_plugins(manifest_entries: list[dict], requested_ids: list[str] | None = None) -> tuple[list[dict], list[dict]]`
        - 职责：按 `enabled` 开关过滤，返回 `(to_run, skipped_disabled)`；**被禁用的插件绝不进入执行队列，保证调用次数严格为 `0`**（满足 `L-FUNC-15` 与 `P-TASK-15`）。

### 2. 业务模块 2：隔离沙箱运行器与双层只读审计（`eval_framework/sandbox_runner.py`）

- **核心职责**：为单次插件调用提供独立子进程、超时强制熔断、崩溃隔离、内存对象+磁盘文件双只读 SHA256 审计、以及异常报告元信息自动补齐。
- **函数级规格**：
    - `snapshot_file_hashes(file_paths: dict[str, Path | None]) -> dict[str, str]`
        - 职责：调用官方 `artifact_hash.py` 的 `path_digest`，对传入的 `inputs`、`outputs`、`references`（以及可选 `baseline_outputs`）磁盘文件在插件执行前计算原始字节 SHA256 快照。
    - `verify_file_hashes_unchanged(before_hashes: dict[str, str], file_paths: dict[str, Path | None]) -> list[dict]`
        - 职责：插件执行完毕后重新计算上述磁盘文件 SHA256；若任意文件摘要发生变化，返回标准故障对象 `{"code": "input_file_mutated", "detail": "..."}`（满足 `L-STRUCT-03`）。
    - `make_fault_report(entry: dict, code: str, detail: str = "") -> dict`
        - 职责：构造严格符合第 0 层托盘 3（6 字段契约）的标准故障报告，**强制填齐 `plugin_id`、`plugin_version`、`input_schema_version`**、`metrics={}`、`diagnostics=[]`、`errors=[{"code": code, "detail": detail}]`（满足 `L-STRUCT-02`）。
    - `validate_plugin_report(obj: Any, entry: dict) -> tuple[dict | None, str | None]`
        - 职责：校验子进程返回对象为 `dict`、`metrics` 为 `dict`、`diagnostics` 与 `errors` 为 `list`，并且递归校验所有数值为有限数（拒绝 `NaN`/`Infinity`）；自动补齐缺失的 `plugin_id`/`plugin_version`/`input_schema_version`；非法返回 `(None, "plugin_invalid_output")`。
    - `run_plugin_isolated(entry: dict, inputs: list[dict], outputs: list[dict], references: list[dict], context: dict, watched_files: dict[str, Path | None] | None = None, timeout_override: float | None = None) -> dict`
        - 职责：
            1. 若 `entry["enabled"] is False`，直接返回未调用标记（调用次数为 `0`）；
            1. 若提供 `watched_files`，先调用 `snapshot_file_hashes` 记录执行前磁盘指纹；
            1. 确定最终超时：优先取 `timeout_override` 或环境变量 `PLUGIN_TIMEOUT_SECONDS`，其次取 `entry["timeout_seconds"]`；
            1. 组装 **托盘 2 `PluginInvocationEnvelope`**，通过 `subprocess.run([sys.executable, "-B", __file__, "--worker"], input=..., timeout=...)` 在独立子进程运行；
            1. **异常隔离收口**：`TimeoutExpired` → 立即返回 `make_fault_report(entry, "plugin_timeout")`；子进程非零退出 → 若 stderr 标记入参篡改返回 `input_object_mutated`，否则返回 `plugin_failed`；输出解析失败或含 `NaN` → 返回 `plugin_invalid_output`；
            1. **磁盘只读复核**：子进程结束后调用 `verify_file_hashes_unchanged`，若发现原文件被篡改，立即将 `input_file_mutated` 追加进 `errors` 并清空不可信 `metrics`；
            1. 返回标准 **托盘 3 `PluginReportContract`**。
    - `_worker_main()`（子进程入口 `--worker`）
        - 职责：仅在隔离子进程内运行——从 stdin 读取 `PluginInvocationEnvelope`；用 `importlib` 动态加载 `module:func`；执行前对 `[inputs, outputs, references, context]` 做 `json.dumps(..., sort_keys=True)` 内存快照；调用插件函数；执行后再次序列化比对内存快照，若被篡改立刻以特定错误码退出；最后以 `allow_nan=False` 将结果输出至 stdout。


---

## 七、第 2 层设计：三大核心独立插件（业务模块 3 + 4 + 5）编码实施规格

本节三大插件统一放在 `eval_plugins/` 目录下，彼此完全独立，均严格实现标准签名 `evaluate(inputs, outputs, references, context) -> dict` 并通过 `eval_framework/plugins_manifest.json` 注册。

### 1. 业务模块 3：结论质量评估插件（`eval_plugins/conclusion_quality.py` — 纯程序代码）

- **覆盖评分项**：`L-FUNC-01` \~ `L-FUNC-09`（4.5 分）。
- **函数级规格**：
    - `evaluate(inputs: list[dict], outputs: list[dict], references: list[dict], context: dict) -> dict`
        - 职责：
            1. **空集合特判（`L-FUNC-09`）**：若 `len(references) == 0`，直接返回 `all=0` 且所有核心比率指标（`accuracy`、`machine_review_rate`、`machine_accuracy`、`applicability_accuracy`、`correct_decisive_coverage`、`label_only_accuracy`、`quality`）严格为 `None`（绝不填 `0` 或 `1`），`diagnostics` 记录 `{"note": "empty_reference_set"}`；
            1. **全量指标计算（`L-FUNC-01~08`）**：调用官方 `quality.metric(references, outputs, inputs, artifact_versions=context.get("artifact_versions"))`，将全部指标与计数（`all`、`correct`、`accuracy`、`machine_review_rate`、`machine_accuracy`、`applicability_accuracy`、`correct_decisive_coverage`、`label_only_accuracy`、`quality`、`invalid`、`missing`、`error`、`extraneous`、`unidentified_invalid_records`）完整映射至 `metrics`；
            1. **逐单元诊断明细**：按 `references` 中每个预定 `audit_unit_id` 生成诊断项 `{"audit_unit_id", "rule_id", "rule_version", "expected_label", "expected_applicability", "outcome", "joint_correct", "issues"}`，清晰区分重复输出（`duplicate_output`）、错规则版本（`wrong_unit_rule_or_version`）、非法标签（`invalid_label`）、执行错误（`error`）与缺失（`missing`）；额外单元仅计入 `extraneous` 并单列说明，绝不扩大分母 `all`；
            1. 返回严格符合第 0 层托盘 3 的 6 字段报告（`plugin_id="conclusion_quality"`、`plugin_version="1.0.0"`、`input_schema_version="1.3.1"`）。

### 2. 业务模块 4：双层证据依据评估插件（`eval_plugins/evidence_grounding.py` — L1 纯代码 + L2 确定性核对/按需独立 VLM）

- **覆盖评分项**：`L-FUNC-10` \~ `L-FUNC-12`（1.5 分）。
- **核心铁律**：**L1 引用结构核验与 L2 内容真实性核验严格分开报告；绝不静默修正错误坐标；绝不因图片文件存在就报 `grounded=True`**。
- **函数级规格**：
    - `check_evidence_reference_structure(pred: dict, task: dict) -> dict`（L1 纯确定性）
        - 职责：
            1. 构建当前任务合法材料页集合 `valid_pages = {(m["material_id"], m["page_index"]) for m in task["materials"]}`；
            1. 逐条检查 `pred["evidence"]`：**独立分类记录**——`(material_id, page_index)` 不在 `valid_pages` 记入 `missing_material_errors`；`bbox` 存在且未通过 `contracts.bbox_ok`（越界、反向、空框、布尔值）记入 `invalid_bbox_errors`（**绝不静默修正**）；空白 `fact` 或重复证据记入 `other_structure_errors`；
            1. 调用 `contracts.visual_evidence_required(task, pred.get("applicability"))`，若为真且 `evidence` 为空记入 `required_visual_evidence_missing`；
            1. 返回 `{"reference_valid": bool, "missing_material_errors": list, "invalid_bbox_errors": list, "other_structure_errors": list}`。
    - `verify_evidence_content_grounding(pred: dict, task: dict, ref: dict | None, input_dir: Path | None, vlm_client: Any | None) -> dict`（L2 内容支撑度核验）
        - 职责：
            1. 若 L1 `reference_valid` 为 `False` → 直接返回 `{"grounded": False, "content_verdict": "reference_invalid", "detail": "引用结构不合法"}`；
            1. 若 `pred["execution_status"] == "completed"` 且 `not visual_evidence_required(task, pred.get("applicability"))` 且 `not pred["evidence"]` → 返回 `{"grounded": True, "content_verdict": "metadata_only_valid"}`；
            1. **L2-A 确定性事实验证（离线优先）**：
                - 若 `ref` 中含参考事实/关键字段（如 `facts` / `gold_facts` / `expected_facts`）或可提取的显式实体（型号、`QLAB-\d{6}` 编号、日期、数值），与 `pred["evidence"][*]["fact"]` 做 NFKC 规范化比对：若发现关键实体明确矛盾（如参考事实为 `EDU-753` 而 `fact` 宣称 `EDU-999`）→ 立刻判 `grounded=False, content_verdict="contradicted_by_reference"`；
                - 若 `input_dir` 可读且对应图片存在：复用 `runtime/vision/` 的 `load_material_image` + `extract_ocr_lines`（若有合法 `bbox` 则优先校验该裁剪框内文本），核对 `fact` 中宣称的显式编号/型号/日期是否真实出现于图中——若与图内清晰文字冲突或完全不存在 → 判 `grounded=False, content_verdict="unsupported_by_image_ocr"`；若全部关键宣称均被图内文字或参考事实明确证实且逻辑支撑 `label` → 判 `grounded=True, content_verdict="supported_deterministic"`；
            1. **L2-B 按需独立 VLM 裁判（仅当确定性无法确认视觉语义且配置了 `deepseek-flash` 时触发）**：
                - 仅传入证据引用的图片（或红框裁剪放大图）+ `fact` 文本 + `label`，向独立 VLM 提问封闭三选一：`{"verdict": "supported" | "contradicted" | "unsupported", "reason": str}`；仅 `verdict == "supported"` 判 `grounded=True`；
            1. **离线防伪红线**：若既无确定性文本/事实命中、又无可用 VLM，**严禁因文件存在默认 `True`**，必须返回 `grounded=False, content_verdict="unverified_unsupported"`。
    - `evaluate(inputs: list[dict], outputs: list[dict], references: list[dict], context: dict) -> dict`
        - 职责：逐单元运行 L1 与 L2，分开汇总 `metrics`（`total_units`、`reference_valid_count`、`reference_valid_rate`、`missing_material_count`、`invalid_bbox_count`、`grounded_count`、`grounded_rate`，空集合比率返 `None`），并在 `diagnostics` 中逐条分开报告 `reference_check` 与 `content_check`。

### 3. 业务模块 5：跨版本隔离比较插件（`eval_plugins/version_compare.py` — 纯程序代码）

- **覆盖评分项**：`L-FUNC-16`（0.5 分）+ 产品项 `P-TASK-09`（0.5 分）。
- **核心铁律**：严格按 `(rule_id, rule_version)` 分桶比较，**不同规则版本（如 B001 3.0 与 3.1）绝不混算**。
- **函数级规格**：
    - `compare_rule_version_bucket(bucket_refs: list[dict], bucket_tasks: list[dict], base_preds: list[dict], cand_preds: list[dict], base_ver: dict | None, cand_ver: dict | None) -> dict`
        - 职责：在单个 `rule_id@rule_version` 桶内分别调用 `quality.metric` 得到 `base_correct = set(base_m["correct_ids"])` 与 `cand_correct = set(cand_m["correct_ids"])`，精确计算：
            - `fixed = sorted(cand_correct - base_correct)`
            - `regressed = sorted(base_correct - cand_correct)`
            - `unchanged = sorted(set(bucket_uids) - set(fixed) - set(regressed))`
            - 同时返回该桶的 `baseline_quality`、`candidate_quality` 与 `delta_quality`。
    - `evaluate(inputs: list[dict], outputs: list[dict], references: list[dict], context: dict) -> dict`
        - 职责：读取 `candidate_outputs = outputs` 与 `baseline_outputs = context.get("baseline_outputs")`（若缺失则在 `errors` 中明确报错）；按 `f"{r['rule_id']}@{r['rule_version']}"` 将全部单元严格分桶调用 `compare_rule_version_bucket`；在 `metrics` 输出总计 `fixed_count`、`regressed_count`、`unchanged_count`，在 `diagnostics` 输出按 `rule_id@rule_version` 隔离的逐桶明细与 `fixed_ids` / `regressed_ids` / `unchanged_ids`。


---


**待确认与追加部分**：确认第 2 层（三大核心插件）设计后，下一轮进入 **`evaluate` 最后一层——第 3 层（模块 6 统一 CLI 入口与多插件汇总）+ Agent/纯代码边界表 + Antigravity 3 步派单指南**。


---

## 八、第 3 层设计：统一 CLI 入口与多插件汇总落盘（业务模块 6 `eval_framework/cli_evaluate.py`）编码实施规格

- **文件位置**：`eval_framework/cli_evaluate.py`（并接入主入口 `evaluate` 子命令）。
- **核心职责**：响应官方 CLI 协议，支持单插件运行与多插件批量隔离调度，确保 `references` 严格锁死在独立评测进程内（满足 `L-STRUCT-04`）。
- **函数级规格**：
    - `run_single_plugin_cli(plugin_spec: str, inputs_path: Path, outputs_path: Path, references_path: Path, out_path: Path, manifest_path: Path, baseline_outputs_path: Path | None = None, timeout: float | None = None) -> dict`
        - 职责：响应官方命令 `evaluate --plugin PLUGIN_ID --inputs INPUT_JSONL --outputs PREDICTIONS_JSONL --references REFERENCES_JSONL --out REPORT_JSON`（可选扩展 `--baseline-outputs` 供 `version_compare` 插件使用）：
            1. 加载 `plugins_manifest.json`，调用 `resolve_plugin_entry(plugin_spec, entries)`；若未找到，写入含 `plugin_not_found` 的标准 6 字段报告并返非零码；
            1. 若该插件在 manifest 中 `enabled == False`，**不启动子进程（调用次数 = 0）**，在报告中明确记录 `skipped_disabled=True`；
            1. 使用 `contracts.read_rows` 读取 `inputs`、`outputs`、`references`（只读加载），构造 `context`（`schema_version="1.3.1"`、`purpose="evaluation"`、`input_dir=str(inputs_path.parent.resolve())`、可选 `baseline_outputs`）；
            1. 调用 `sandbox_runner.run_plugin_isolated`（开启磁盘级 `watched_files` SHA256 只读审计），将返回的托盘 3 `PluginReportContract` 经 `write_strict_json_report` 落盘。
    - `run_batch_plugins(manifest_path: Path, inputs_path: Path, outputs_path: Path, references_path: Path, out_dir: Path, requested_ids: list[str] | None = None, baseline_outputs_path: Path | None = None) -> dict`
        - 职责：按 manifest 批量调度多个插件（支撑 `L-FUNC-13~15`、`P-TASK-15`）：
            1. 调用 `select_enabled_plugins` 过滤出 `to_run` 与 `skipped_disabled`（禁用插件 `call_counts[pid] = 0`）；
            1. 逐个调用 `run_plugin_isolated`——**单插件崩溃（`plugin_failed`）、超时（`plugin_timeout`）或非法输出（`plugin_invalid_output`）绝不中断循环，其余健康插件继续执行并正常产出报告**；
            1. 汇总全部报告、调用计数与磁盘只读审计结果，输出标准 **托盘 4 `BatchEvalSummary`**。
    - `write_strict_json_report(report: dict, out_path: Path) -> None`
        - 职责：使用 `json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)` 严格 UTF-8 落盘，彻底杜绝 `NaN`/`Infinity`。
- **标签隔离硬约束（`L-STRUCT-04`）**：`builder/` 与 `runtime/`（`build`/`infer`/`annotate`）代码树中严禁 import `eval_framework` 或读取任何 `references` 目录路径；可通过静态 import 扫描单测永久守门。


---

## 九、Agent 与确定性程序边界规范（编码必守红线）

**核心原则**：在 `evaluate` 阶段，**主机框架、登记表、隔离沙箱、磁盘只读审计、结论质量插件、版本比较插件、证据 L1 引用结构校验与 L2-A 确定性核对均为 100% 纯确定性程序代码**；**唯一按需调用独立 VLM Agent 的点仅限 `eval_plugins/evidence_grounding.py` 的 L2-B 视觉语义核验**（仅当确定性 OCR/参考事实无法确认复杂视觉语义且配置了模型时触发，绝不修改任何原答卷）。


| **业务模块 / 子文件** | **实现方式** | **职责边界与红线** |
| --- | --- | --- |
| **模块 1：`eval_framework/manifest_registry.py`** | **纯确定性程序代码** | `plugins_manifest.json` 加载、动态解析与 `enabled` 开关过滤（禁用调用次数为 `0`）；增删插件不动主代码。 |
| **模块 2：`eval_framework/sandbox_runner.py`** | **纯确定性程序代码** | 独立子进程执行、超时熔断、崩溃隔离、内存+磁盘双只读 SHA256 审计、强制补齐报错报告版本字段。 |
| **模块 3：`eval_plugins/conclusion_quality.py`** | **纯确定性程序代码** | 基于官方 `quality.py`，覆盖 `L-FUNC-01~09` 全部边界，空集合核心指标严格返 `null`。 |
| **模块 4 L1 & L2-A：`eval_plugins/evidence_grounding.py`** | **纯确定性程序代码** | 分离报告引用结构（分类报材料不存在 vs 坐标错，绝不静默修正）与确定性 OCR/参考事实核对。 |
| **模块 4 L2-B：`eval_plugins/evidence_grounding.py`** | **按需独立 VLM Agent（唯一 Agent 点，`deepseek-flash`）** | 仅当 L2-A 确定性无法判定复杂视觉语义且已配置模型时触发封闭三选一（`supported/contradicted/unsupported`）；离线无模型时绝不默认 `grounded=True`。 |
| **模块 5：`eval_plugins/version_compare.py`** | **纯确定性程序代码** | 按 `rule_id@rule_version` 严格分桶不混算，精准计算 `fixed`/`regressed`/`unchanged`。 |
| **模块 6：`eval_framework/cli_evaluate.py`** | **纯确定性程序代码** | 统一 CLI 入口、多插件批量容错调度、严格无 `NaN` 落盘、静态守门 `L-STRUCT-04` 标签隔离。 |


---

## 十、Antigravity 分层编码派单指南（`evaluate` 按拓扑 3 步落地 + 20 项全量验收）

1. **派单 1（第 1 层插拔主机底座：模块 1 + 模块 2）**：依据**第六部分**，实现 `eval_framework/plugins_manifest.json`、`manifest_registry.py`、`sandbox_runner.py`，编写模拟测试插件（健康插件、崩溃插件、死循环超时插件、篡改内存入参插件、篡改磁盘文件插件、禁用插件）跑通单测，验证 `L-FUNC-13~15` 与 `L-STRUCT-01~03`（确认仅修改 manifest 新增测试插件时，`eval_framework/*.py` 文件 SHA256 完全不变！）。
1. **派单 2（第 2 层三大核心插件：模块 3 + 4 + 5）**：依据**第七部分**，实现 `eval_plugins/conclusion_quality.py`、`evidence_grounding.py`、`version_compare.py` 并注册进 manifest，编写针对性单测验证：
    - `L-FUNC-01~09` 全部 9 个向量（重点核对 `L-FUNC-02` 公开 64 题全不确定精确等于 `accuracy=0.1875, machine_review_rate=0, machine_accuracy=null, quality=0.13125` 容差 `1e-12`，以及 `L-FUNC-09` 空集合全返 `null`）；
    - `L-FUNC-10~12`（合法引用、材料不存在 vs 坐标错分开报错不静默修正、文件存在但 `fact` 与图/事实矛盾时必须报 `grounded=False`）；
    - `L-FUNC-16`（B001 `3.0` 与 `3.1` 混合输入时按规则版本严格分桶输出 `fixed`/`regressed`/`unchanged`）。
1. **派单 3（第 3 层统一入口与端到端 20 项验收：模块 6）**：依据**第八部分**，实现 `eval_framework/cli_evaluate.py` 并接入主入口 `evaluate` 子命令，执行全部 20 项（`L-FUNC-01~16` + `L-STRUCT-01~04`）自动化集成验收测试，并静态校验 `builder/` 与 `runtime/` 代码树零读取 `references`（`L-STRUCT-04`）。


---

## 附录：实现修订与 20 项验收记录（v6 同步）

1. **官方算术库接入**：将官方校验工具 `quality.py` 冻结接入 [engine/official/quality.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/official/quality.py)（仅调整包内相对导入路径），保证所有指标算术与官方严格一致。
2. **沙箱非法输出守门修订**：[sandbox_runner.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/eval_framework/sandbox_runner.py) 的 `--worker` 在捕获 `NaN`/不可序列化输出时通过 `__PLUGIN_INVALID_OUTPUT__` 哨兵退出码精准映射为 `plugin_invalid_output`（而非笼统 `plugin_failed`）。
3. **证据核验性能优化与边界补充**：[evidence_grounding.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/eval_plugins/evidence_grounding.py) 在存在 `bbox` 时优先裁剪局部区域跑 OCR 并在未命中时惰性回落全图 OCR，同时支持引用 `task["review_date"]` 与 `task["metadata"]`；[plugins_manifest.json](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/eval_framework/plugins_manifest.json) 中 `evidence_grounding` 超时设为 `300s`。
4. **20 项全量验收与实测对比**：
   - `L-FUNC-01~16` 与 `L-STRUCT-01~04` 自动化单测及 AST 标签隔离静态扫描（[test_evaluate_phase1_host.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_evaluate_phase1_host.py)、[test_evaluate_phase2_plugins.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_evaluate_phase2_plugins.py)、[test_evaluate_phase3_e2e_20items.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/tests/test_evaluate_phase3_e2e_20items.py)）全部通过，全仓库 58/58 回归通过；
   - 公开 64 题实测对比 `v5 -> v6`（`conclusion_quality` + `version_compare`）：`Q=0.8721`，`fixed=7, regressed=3, unchanged=54`（`read_only_audit.passed=true`）。
