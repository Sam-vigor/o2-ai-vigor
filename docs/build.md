# O2 AI 商品审核官：`build` 阶段总体规格与架构蓝图（`build.md`）

本文档汇总并备份目前**已确认**的 `build` 阶段需求、业务模块划分、拓扑推进顺序与各层设计。后续每确认一层设计，都会持续追加到本文档中，作为最终编码实现的统一依据。

## 一、当前现状 vs 赛题要求（已确认）

### 1. 当前手里有什么？（原始输入）

运行 `build --rules RULES_JSONL --config CONFIG_JSON --out BUILD_DIR` 时，程序仅能读取两份输入（严禁读取任何参考答案）：

1. **`rules.jsonl`**：62 条自然语言中文规则（`B001@3.0`、`B001@3.1` + `R001@3.0`～`R060@3.0`）。
1. **`config.json`**：《规则总则 3.0》、《规则口径补充说明》以及模型名称等配置（API 密钥走环境变量，不写入产物）。

### 2. 官方最小样例现状 vs 赛题满分目标

| **维度** | **当前现状（最小样例）** | **赛题要求目标** |
| --- | --- | --- |
| **规则内容** | 原封不动把 62 段中文抄进一个 `policy.json` | 拆解为结构化**判定 SOP**，附带原文引用，且推理引擎真实读取执行（三者一致） |
| **工程治理** | 与规则文本混在一起，无治理标准 | 独立分离出**建设 Policy**（能力复用、数据/标注、模型配置、评估插件、质量门槛、晋升/回滚） |
| **共性逻辑** | 62 条各自为战或全甩给大模型裸算 | 抽离独立有版本的**共享原子能力**（型号、日期、单位、证据等），规则参数存产物，共用代码不硬编码 `rule_id` |
| **缺口规则** | R059/R060 无特殊处理 | 产出**可运行的澄清产物**：缺口分支按原文澄清判 `ambiguous`，正常分支照常判定 |
| **版本与变更** | 单版本覆盖，无变更分析 | **B001 3.0/3.1 共存**；基于真实依赖图做影响分析与**选择性重建**；支持历史版本回滚 |
| **批量与交付** | 遇错崩溃、无台账、无断点续跑 | 完整 **60 条建设台账 CSV**；坏规则报行号隔离；中断可续跑；官方 `artifact_hash.py` 防自引用封存 |

## 二、按业务内容拆分的六大业务模块需求（已确认）

1. **业务模块 1：建立结构化判定 SOP**（`B-SOP-01~05`，5 分；`P-TASK-08`）
    - 将自然语言规则结构化为适用条件、检查事实、归一化规则、判定优先级、缺失与不可读区分；附带 `source_quotes` 与原文哈希，保证原文引用、结构化表达、运行依赖三者一致。
1. **业务模块 2：建设独立工程 Policy**（`B-SOP-06`，1 分）
    - 与 `sop` 清晰分离，记录原子能力与复用决策、数据与标注要求、模型与工具配置、评估插件、质量门槛、晋升与回滚条件。
1. **业务模块 3：共享内容与原子能力建设**（`A-REUSE-01~02`，2 分）
    - 沉淀独立有版本的共享能力（必含：型号归一化、日期合法性与比较、统一证据对象、单位换算）；规则特有参数保存在产物中，禁止在共享逻辑硬编码 `rule_id`；留存真实跨规则复用证据。
1. **业务模块 4：规则语义缺口澄清建设**（`A-REUSE-03`，1 分；覆盖分）
    - 专攻 R059（同级冲突）与 R060（未定义“较小”阈值）：缺口分支输出带原文引用的 `completed + ambiguous`（不报错、不借用其他规则阈值），不依赖缺口的正常分支照常判定。
1. **业务模块 5：多版本管理、变更影响分析与增量重建**（`B-BUILD-03~04`，2 分；`A-INCR-02`，1 分；`P-TASK-13/14`）
    - B001 3.0 与 3.1 共存互不覆盖；缓存键含版本与材料哈希；基于真实依赖图计算传递受影响集合，受影响规则重建、无关规则复用原哈希；支持干净环境抽样 10 条重建与版本回滚。
1. **业务模块 6：批量建设管理、容错恢复与合规封存**（`B-BUILD-01~02`，2 分；`A-INCR-01/03`，2 分；有效覆盖 4 分；`P-TASK-01~06/10~11/16`）
    - 完整 60 条台账（严格对齐官方 11 列 CSV 模板）；坏规则精准报行号隔离且不影响合法 60 条；批量中断续跑、单条构建与幂等重试；单调时钟耗时计量与 trace 一致；严格使用 `artifact_hash.py` 生成无自引用的 `artifact_manifest.json`；对象持久化支持 UI 重启恢复。

## 三、`build` 阶段四层拓扑推进顺序（已确认）

不按 1→6 编号顺序硬推，而是按“底座 → 核心装配 → 外围加固”的真实依赖拓扑逐层推进：

| **推进层级** | **对应内容** | **角色定位** | **依赖关系说明** |
| --- | --- | --- | --- |
| **第 0 层（契约层）** | 数据流样式 & 规则原子拆解模型 | 全系统通用数据契约 | 规定所有模块之间传递的数据样式，以及规则如何拆成标准原子。 |
| **第 1 层（内核底座）** | **业务模块 3**：共享内容与原子能力建设 | 垫底积木库 | 先把 62 条规则共用的底层能力造好并编好版本，供上层按需调用。 |
| **第 2 层（核心装配）** | **业务模块 1（结构化 SOP）+ 业务模块 2（独立工程 Policy）** | 核心业务成型 | 基于模块 3 的能力底座，将自然语言规则拆解并装配为可执行 SOP 与独立 Policy。 |
| **第 3 层（外围扩展与加固）** | **业务模块 4（R059/R060 澄清）→ 模块 5（多版本与增量依赖图）→ 模块 6（批量台账、容错与封存）** | 规则补充、升级机制与交付外壳 | 在核心模型之上补齐缺口分支、长出依赖图增量能力、套上稳健的批量调度与哈希封存外壳。 |

## 四、第 0 层设计：规则原子级拆解与数据流样式（已确认）

### 1. 规则的 4 类标准原子零件

将任意一条自然语言规则拆解为 4 种机器可直接执行的最小零件，把 SOP（模块 1）与共享能力（模块 3）牢牢连接起来：

1. **适用条件原子（`ApplicabilityAtom`）**：仅读取申报 `metadata`，决定规则是否适用（`applicable` / `not_applicable` / `unknown`），支持“已知假条件直接短路”。
1. **事实提取原子（`FactQueryAtom`）**：声明需要从哪类材料、哪一面提取哪些客观字段或视觉特征（如同一标签框内的型号/编号、作废标记、几何图标、遮挡物），只采事实不做裁决。
1. **核验算子原子（`CheckAtom`）**：连接模块 1 与模块 3 的核心桥梁，结构为 `共享能力ID@版本 + 本条规则特有参数 + 原文引用(source_quote) + 异常语义`。例如 B001 3.0/3.1 与 R022 共用同一个 `cap.carrier_threshold`，仅传入参数 `100` 或 `80`。
1. **裁决流与澄清原子（`DecisionOrder` & `ClarificationAtom`）**：规定各 `CheckAtom` 的判定优先级（如 B001 冲突优先于一般违规），并为 R059/R060 预留条件触发的澄清插槽。

### 2. `build` 流水线上的 4 种标准数据托盘（数据流样式）

1. **托盘 1：`RuleInputPacket`（原始规则包）**
    - 经逐行清洗去重后产出：`{line_no, rule_id, rule_version, title, rule_text, required_metadata, material_role_candidates, source_sha256}`。
    - 格式损坏或字段缺失的坏行不进入此托盘，直接分流到 `ImportErrorRecord`（含行号与错误码）。
1. **托盘 2：`CapabilityCard`（共享能力名片，模块 3 产出）**
    - `{cap_id, version, category, description, input_schema, params_schema, code_sha256}`，作为“标准工具菜单”供模块 1/2 编译时调用。
1. **托盘 3：`CompiledRuleArtifact`（单条规则成品包，模块 1 + 2 + 4 产出）**
    - 严格对齐官方 `SOP与建设policy空模板.json`，每条规则独立落盘为 `{rule_id}@{rule_version}.json`：
        - `rule_id`、`rule_version`、`source_quotes`
        - `sop`：`applicability`、`facts_to_check`、`params`、`checks`、`decision_order`、`clarifications`
        - `build_policy`：`atomic_capabilities`、`reuse_decisions`、`data_requirements`、`labeling_plan`、`model_and_tool_config`、`evaluation_plugins`、`quality_gates`、`resource_budget`、`promotion_conditions`、`rollback_conditions`
        - `artifact`：`version`、`source_hash`、`dependencies`（记录每项依赖的 `cap_id@version` 及 `code_sha256`，直接支撑模块 5 的依赖图）
1. **托盘 4：`BuildBundleMeta`（总交付清单，模块 5 + 6 产出）**
    - 包含 `build_dag.json`（真实依赖图）、`impact_analysis.json`（变更影响报告）、`ledger_60.csv`（60 条建设台账）和 `artifact_manifest.json`（调用官方 `artifact_hash.py` 生成的防自引用哈希清单）。

## 五、第 1 层设计：业务模块 3（共享原子能力底座）编码实施规格

本节为面向编码实现（如 Antigravity）的精确规格，包含目录布局、统一返回契约、全部 12 个共享能力的模块划分与函数级定义。

### 1. 模块级设计原则与目录布局

- **目录位置**：`engine/capabilities/`（纳入 `BUILD_DIR/engine/` 子目录以便统一哈希封存）。
- **编码红线**：
    1. **严禁硬编码 `rule_id`**：所有算子只能依赖通用输入数据与显式传入的 `params`，绝不允许出现 `if rule_id == ...`。
    1. **纯确定性实现**：本模块不调用任何 LLM/网络接口，保证同输入 100% 同输出。
    1. **统一返回契约 `CheckOutcome`**（除辅助纯函数外，所有核验类算子均返回此字典/dataclass）：

```
{
  "status": "pass | reject | ambiguous",
  "reason_code": "string (非空)",
  "reason": "string (非空中文具体说明)",
  "evidence": [ /* EvidenceItem 列表 */ ],
  "capability_ref": "cap_id@version"
}
```
- [smart-chip]**8 个子文件与 12 个共享能力映射**：

| **文件路径** | **能力 ID（初始版本 `1.0.0`）** | **典型复用规则** |
| --- | --- | --- |
| `engine/capabilities/evidence.py` *(必查)* | `cap.evidence_builder` | 全部 62 条 |
| `engine/capabilities/text_model.py` *(必查)* | `cap.text_norm`、`cap.model_norm` | B001、R007、R008、R010–R012、R045、R053 |
| `engine/capabilities/date_ops.py` *(必查)* | `cap.date_interval` | B001、R014、R017、R042、R044、R048、R058 |
| `engine/capabilities/unit_numeric.py` *(必查)* | `cap.unit_convert`、`cap.numeric_relation` | R037–R041、R051、R056 |
| `engine/capabilities/format_phrase.py` | `cap.pattern_format`、`cap.fixed_phrase` | B001、R013–R018、R031–R036、R055 |
| `engine/capabilities/carrier_spatial.py` | `cap.carrier_threshold`、`cap.spatial_visual` | B001(3.0/3.1)、R001–R006、R019–R030、R057 |
| `engine/capabilities/cross_source.py` | `cap.cross_source_match` | B001、R008–R011、R043、R045–R054 |
| `engine/capabilities/applicability.py` + `registry.py` | `cap.applicability_eval` + 注册表管理 | 全部 62 条 |

### 2. 函数级设计规格

#### (1) `evidence.py` — 统一证据对象（`cap.evidence_builder@1.0.0`）

- `validate_bbox(bbox: list[float] | None) -> tuple[bool, str | None]`
    - 当 `bbox` 非 `None` 时：必须为长度 4 的列表；每个元素为有限数值且**严禁为 `bool`**（必须显式判断 `not isinstance(v, bool)`）；满足 `0.0 <= x1 < x2 <= 1.0` 且 `0.0 <= y1 < y2 <= 1.0`。
- `build_evidence_item(material_id: str, page_index: int, fact: str, bbox: list[float] | None = None, rule_quote: str | None = None, valid_materials: dict[str, set[int]] | None = None) -> dict`
    - 校验 `page_index` 为非布尔正整数（`isinstance(page_index, int) and not isinstance(page_index, bool) and page_index >= 1`）；校验 `fact.strip()` 非空；若提供 `valid_materials`，校验 `material_id` 存在且 `page_index` 在该材料合法页码集合中。
- `deduplicate_evidence(items: list[dict]) -> list[dict]`
    - 按 `(material_id, page_index, fact, tuple(bbox or ()))` 保持顺序去重，避免协议禁止的重复证据对象。

#### (2) `text_model.py` — 文本与型号归一化（`cap.text_norm@1.0.0`、`cap.model_norm@1.0.0`）

- `normalize_text(text: str) -> str`
    - 执行 `unicodedata.normalize("NFKC", text).strip()`，保留内部大小写、空格与标点。
- `normalize_model(model: str) -> str`
    - 先调用 `normalize_text`，再对 ASCII 拉丁字母转大写、移除半角空格 `" "` 与半角连字符 `"-"`；**严禁将 `O`/`0` 或 `I`/`1` 等价替换**。
- `compare_model(actual: str | None, declared: str | None, reject_wildcard: bool = True, evidence: list[dict] | None = None) -> dict`
    - `actual` 或 `declared` 为空/不可读时按缺失或未知返回；若 `reject_wildcard=True` 且 `actual` 含 `*`/`?`/“系列”/“全部型号”等通配表达直接返回 `reject`；否则比对 `normalize_model(actual) == normalize_model(declared)`，返回标准 `CheckOutcome`。

#### (3) `date_ops.py` — 共享日期能力（`cap.date_interval@1.0.0`）

- `parse_strict_date(date_str: str, fmt: str = "%Y-%m-%d") -> datetime.date | None`
    - 先 `normalize_text`，严格按格式正则+`datetime.strptime` 解析，拦截非法公历日期（如 `2026-02-30`、`2026-13-01`）。
- `check_date_in_closed_interval(target_date: str, start_date: str | None, end_date: str | None, evidence: list[dict] | None = None) -> dict`
    - 缺失任一日期、任一日期非法、或 `start > end` 均返回 `reject`；校验 `start <= target <= end`（闭区间含起止日）；**严禁调用 `date.today()` 或系统时间**。
- `check_date_plus_days(target_date: str, base_date: str | None, max_days: int, evidence: list[dict] | None = None) -> dict`
    - 校验 `base <= target <= base + timedelta(days=max_days)`（闭区间）。
- `check_withdrawal_boundary(review_date: str, withdrawal_date: str | None, issue_date: str | None, start_date: str | None, end_date: str | None, evidence: list[dict] | None = None) -> dict`
    - 若 `withdrawal_date` 存在且合法：当 `issue_date` 存在合法且 `withdrawal_date < issue_date` 时返回 `ambiguous`；当 `review_date >= withdrawal_date` 返回 `reject`；当 `review_date < withdrawal_date` 复用 `check_date_in_closed_interval`。

#### (4) `unit_numeric.py` — 单位换算与数值关系（`cap.unit_convert@1.0.0`、`cap.numeric_relation@1.0.0`）

- `convert_unit(value: str | int | float, from_unit: str, to_unit: str, allowed_conversions: dict[tuple[str, str], str]) -> Decimal | None`
    - 全程使用 `decimal.Decimal` 精确算术，拒绝任何不在 `allowed_conversions`（如 `("L","mL"):"1000"`、`("kg","g"):"1000"`、`("cm","mm"):"10"`）中的单位换算。
- `check_numeric_relation(values: dict, operator: str, params: dict, evidence: list[dict] | None = None) -> dict`
    - 支持 5 种精确模式：`exact_equal`（零容差相等）、`le_positive`（均 `>0` 且 `a <= b`）、`in_closed_range`（`low <= target <= high`）、`sum_percent_100`（所有项非空、均在 `[0, 100]`、严禁把缺失当 0、合计恰好 `Decimal("100")`）、`relative_tolerance`（均 `>0` 且 `abs(a - b) <= max(a, b) * Decimal(str(params["max_rel_diff"]))`，恰好相等判 `pass`）。

#### (5) `format_phrase.py` — 格式与固定文案（`cap.pattern_format@1.0.0`、`cap.fixed_phrase@1.0.0`）

- `check_regex_format(raw: str | None, pattern: str, require_exact_case: bool = True, date_prefix_fmt: str | None = None, evidence: list[dict] | None = None) -> dict`
    - 先 `normalize_text`；按正则校验（支持 `QLAB-\d{6}`、`^\d{8}-\d{3}$` + 联合调用 `parse_strict_date`、`^[1-9]\d*件$`、`^https://[^\s/]+`、大小写精确前缀 `OLD-`/`NEW-`）。
- `check_fixed_phrases(texts: list[str], required: list[str] | None = None, forbidden_pairs: list[tuple[str, str]] | None = None, ordered_steps: list[str] | None = None, allow_line_break: bool = False, case_sensitive: bool = True, evidence: list[dict] | None = None) -> dict`
    - 统一处理固定警示语（允许换行时仅去换行符不做同义词扩展）、互斥文案冲突（同时出现即 `reject`）、步骤严格有序不重复不缺失、双语成对非空字段。

#### (6) `carrier_spatial.py` — 载体阈值与空间几何（`cap.carrier_threshold@1.0.0`、`cap.spatial_visual@1.0.0`）

- `check_carrier_threshold(size_mm: float | None, threshold_mm: float, on_outer_package: bool, on_attached_tag: bool, tag_connected: bool | None, evidence: list[dict] | None = None) -> dict`
    - `size_mm` 为 `None` 返回 `ambiguous`；`size_mm >= threshold_mm` 必须 `on_outer_package=True` 否则 `reject`；`size_mm < threshold_mm` 时若 `on_outer_package=True` 则 `pass`，否则若 `on_attached_tag=True` 需检查 `tag_connected`（`True→pass`、`False→reject`、`None→ambiguous`）。
- `check_spatial_geometry(visual_facts: dict, mode: str, params: dict, evidence: list[dict] | None = None) -> dict`
    - 基于视觉层输出的结构化坐标与属性执行确定性几何裁决：`upper_half`（中心点 `cy <= 0.5`，正好中线允许）、`left_of`（`cx_a < cx_b`）、`min_height_ratio`（`h_mark >= ratio * h_text`）、`no_cut_line_cross`（开封切线线段与字段框不相交，仅穿空白边允许）、`icon_count_exact`、`same_label_box`（两字段属同一可辨认边框内）。

#### (7) `cross_source.py` — 跨源一致性与冲突检测（`cap.cross_source_match@1.0.0`）

- `filter_valid_records(records: list[dict]) -> list[dict]`
    - 过滤清晰标注 `is_voided=True` 的作废标签/作废证明文件（作废旧件不作为有效证据，也不能单独满足要求）。
- `detect_valid_conflicts(records: list[dict], group_key: str, compare_fields: list[str], evidence: list[dict] | None = None) -> dict`
    - 检测同一分组下（如同一包装多张未作废标签的 `material_number` 不同，或两份未作废同号证明文件的有效期/联系方名称不同）是否存在冲突，存在则返回 `status="ambiguous"` 供优先级树提前拦截。
- `check_cross_source_consistency(sources: dict, mode: str, params: dict, evidence: list[dict] | None = None) -> dict`
    - 支持：`all_equal`（三方编号一致）、`set_equal_models`（套装组件型号集合相等）、`pair_map_exact`（`component_id ↔ model` 逐项精确配对）、`member_in_list`（覆盖型号列表含申报型号且无通配符）、`unique_nonempty`（多件序列号互不相同）、`int_in_closed_range`（数字批次号去前导零后位于闭区间内）。

#### (8) `applicability.py` & `registry.py` — 适用性短路与能力注册中心

- `evaluate_applicability(expr: dict | None, metadata: dict) -> tuple[str, list[str]]`
    - `expr` 为 `None` 或 `{"op": "always_true"}` 直接返回 `("applicable", [])`；
    - 递归求值 `AND` / `OR` / 比较算子（`eq`/`ne`/`gt`/`ge`/`lt`/`le`/`in`）；
    - **关键短路规则**：`AND` 中只要任一子条件明确为 `False`，即使其他字段在 `metadata` 中缺失也立即返回 `("not_applicable", [])`；无假项但有缺失字段则返回 `("unknown", missing_fields)`；全真返回 `("applicable", [])`。
- `register_capability(cap_id: str, version: str, category: str, description: str, input_schema: dict, params_schema: dict)`（装饰器）
    - 将算子函数绑定元信息并登记至内存全局注册表。
- `export_capability_catalog(capabilities_dir: Path, out_path: Path | None = None) -> list[dict]`
    - 枚举全部已注册能力，调用官方 `artifact_hash.py` 对每个能力所在 `.py` 文件计算真实字节 `code_sha256`，生成标准**托盘 2（`CapabilityCard`）列表**（排序确定），可选写入 `engine/capabilities/cap_registry.json`。
- `resolve_capability(cap_id: str, version: str) -> Callable`
    - 按 `(cap_id, version)` 精确查找算子，不存在时抛出 `KeyError`，确保 `B-BUILD-02` 依赖可解析且不静默降级。

**待确认与追加部分**：第 2 层（模块 1 结构化 SOP + 模块 2 独立工程 Policy）设计 → 第 3 层（模块 4 / 5 / 6）设计。

## 六、第 2 层设计：业务模块 1（结构化判定 SOP）与业务模块 2（独立工程 Policy）编码实施规格

本节承接第 1 层（`engine/capabilities/`），规定如何把单条原始规则（托盘 1 `RuleInputPacket`）结合共享能力菜单（托盘 2 `CapabilityCard`），装配成严格符合官方模板的单条规则成品包（托盘 3 `CompiledRuleArtifact`）。

### 1. 模块级设计原则与文件布局

- **目录位置**：`builder/`（编译期代码，不混入 `engine/capabilities/` 运行时共享能力库）。
- **核心文件划分**：
    - `builder/sop_compiler.py`：封装 **Rule-Compiler Agent** 调用、单调时钟耗时计量、trace 记录与 Generate–Verify–Retry 双环。
    - `builder/sop_validator.py`：纯确定性静态校验器（守门员），强制校验原文溯源、能力存在性、参数签名匹配、SOP 与 Policy 物理分离。
    - `builder/policy_builder.py`：纯确定性工程 Policy 装配器，基于全局默认治理配置 + 本条规则实际依赖自动派生 `build_policy` 并组装最终的 `CompiledRuleArtifact`。
    - `builder/prompts/compile_sop.md`：版本化的 Rule-Compiler Agent 系统提示词模板（显式包含数据与指令隔离、R059/R060 缺口识别约定、禁止脑补外部阈值）。
    - `builder/default_governance.json`：全局默认治理配置模板（评估插件清单、质量门槛 `quality_gates`、晋升/回滚条件、资源计量口径）。

### 2. 核心产物 Schema：托盘 3 `CompiledRuleArtifact`（落盘为 `engine/rules/{rule_id}@{rule_version}.json`）

严格对齐官方 `SOP与建设policy空模板.json`（**严禁输出 `template_only: true`**）：

```
{
  "rule_id": "B001",
  "rule_version": "3.0",
  "source_quotes": ["原文精确子串1", "原文精确子串2"],
  "sop": {
    "applicability": {
      "op": "AND",
      "children": [
        {"op": "eq", "field": "market", "value": "Q"},
        {"op": "eq", "field": "category", "value": "桌面灯"},
        {"op": "eq", "field": "power_mode", "value": "可充电"}
      ]
    },
    "facts_to_check": [
      {
        "fact_id": "pkg_label_fields",
        "target_roles": ["package_photos", "tag_photos"],
        "group_by_label_box": true,
        "fields": ["型号", "材料编号", "作废标记"],
        "visual_checks": ["tag_connection_if_tag"]
      }
    ],
    "evidence_requirements": [
      "必须保留所有有效可见证据的 material_id、page_index、fact 及可选 bbox",
      "清晰标注作废的旧标签或旧文件不作为有效证据"
    ],
    "normalization": [
      "cap.text_norm@1.0.0: Unicode NFKC + 首尾去空白",
      "cap.model_norm@1.0.0: 型号忽略拉丁大小写/半角空格/半角连字符，O/0 与 I/1 不等价"
    ],
    "params": {
      "small_package_threshold_mm": 100,
      "material_number_pattern": "^QLAB-\\d{6}$"
    },
    "checks": [
      {
        "step_id": "check_valid_conflict",
        "phase": "special_conflict",
        "cap_id": "cap.cross_source_match",
        "cap_version": "1.0.0",
        "args": {"mode": "detect_valid_conflicts"},
        "on_fail": "ambiguous",
        "source_quote": "同一包装的多份未作废标签存在不同的“材料编号”值..."
      },
      {
        "step_id": "check_carrier",
        "phase": "compliance",
        "cap_id": "cap.carrier_threshold",
        "cap_version": "1.0.0",
        "args": {"threshold_mm": "$params.small_package_threshold_mm"},
        "on_fail": "reject",
        "on_unknown": "ambiguous",
        "source_quote": "包装最长边不小于 100 毫米时..."
      }
    ],
    "decision_order": [
      "applicability",
      "special_conflict_or_clarification",
      "proven_non_compliance_reject",
      "decisive_unknown_ambiguous",
      "all_passed_pass"
    ],
    "label_conditions": {
      "pass": ["适用且全部 checks 通过，或适用条件明确为假(not_applicable)"],
      "reject": ["无优先冲突/缺口且任一 compliance check 明确不满足"],
      "ambiguous": ["适用条件未知，或命中优先冲突/缺口，或关键证据不可读"]
    },
    "clarifications": []
  },
  "build_policy": {
    "atomic_capabilities": ["cap.applicability_eval@1.0.0", "cap.model_norm@1.0.0", "cap.date_interval@1.0.0", "cap.carrier_threshold@1.0.0", "cap.cross_source_match@1.0.0", "cap.evidence_builder@1.0.0"],
    "reuse_decisions": [
      {
        "capability": "cap.carrier_threshold@1.0.0",
        "reused": true,
        "rule_specific_params": {"small_package_threshold_mm": 100},
        "rationale": "复用共享载体阈值算子，仅在规则产物中配置 100mm 参数，未修改共享逻辑"
      }
    ],
    "data_requirements": ["package_photos", "tag_photos", "certificate_pages"],
    "labeling_plan": {"normalization": "unicode_nfkc_strip", "bbox_format": "normalized_xyxy"},
    "model_and_tool_config": {"model": "<from_config_no_secret>", "temperature": 0},
    "evaluation_plugins": ["conclusion_quality", "evidence_grounding"],
    "quality_gates": {"regression_new_errors": 0, "repair_accuracy_non_decreasing": true, "new_execution_errors": 0},
    "resource_budget": {"clock": "monotonic", "unknown_cost_policy": "null_not_zero"},
    "promotion_conditions": ["保护集新增联合错误为0", "反馈集联合准确率不下降", "无新增error/invalid/missing"],
    "rollback_conditions": ["候选未通过回归门槛", "检测到版本或哈希不一致", "人工触发回滚至指定基线hash"]
  },
  "artifact": {
    "version": "v1.0.0",
    "source_hash": "<rule_source_sha256>",
    "dependencies": [
      {"cap_id": "cap.carrier_threshold", "version": "1.0.0", "code_sha256": "<file_sha256>"}
    ]
  }
}
```
### [smart-chip]3. 函数级设计规格

#### (1) `builder/sop_compiler.py` — Rule-Compiler Agent 编译模块

- `build_compiler_prompt(rule_packet: dict, general_text: str, supplement_text: str, capability_catalog: list[dict], validation_errors: list[str] | None = None) -> list[dict]`
    - 职责：组装给 Compiler Agent 的消息列表。将 `capability_catalog`（托盘 2 菜单）序列化注入，明确约束 Agent 只能选用已注册的 `cap_id@version`、必须把规则特有数字/文案抽进 `sop.params`、必须逐字摘录 `source_quotes`；若为重试轮次，将 `validation_errors` 精准附加到反馈消息中。
- `compile_sop_with_agent(rule_packet: dict, general_text: str, supplement_text: str, capability_catalog: list[dict], llm_client: Any, max_retries: int = 2) -> tuple[dict | None, list[dict], list[str]]`
    - 职责：执行 Generate–Verify–Retry 主循环。
        1. 使用 `time.monotonic()` 记录单次与总耗时；
        1. 调用 `llm_client` 获取结构化 JSON 响应，记录完整 `trace`（含 `attempt`、`latency_ms`、`call_count`、`raw_response`、`validation_errors`）；
        1. 每次生成后立即调用 `validate_sop_artifact` 做静态硬校验；
        1. 校验通过则立即返回 `(sop_payload, traces, [])`；超过 `max_retries` 仍失败则返回 `(None, traces, last_errors)`，**严禁伪装成编译成功**。

#### (2) `builder/sop_validator.py` — 确定性静态校验守门员

- `validate_source_quotes(quotes: list[str], rule_text: str, general_text: str, supplement_text: str) -> list[str]`
    - 职责：校验 `source_quotes` 非空，且每条引文经空白规范化后必须是 `rule_text`（或总则/补充说明）的真实子串，彻底杜绝 Agent 编造原文引用。
- `validate_capability_bindings(checks: list[dict], params: dict, capability_catalog: list[dict]) -> list[str]`
    - 职责：校验每个 `check` 引用的 `(cap_id, cap_version)` 都在 `capability_catalog` 中真实存在；校验 `$params.<key>` 引用在 `sop.params` 中存在；校验传参满足对应 `CapabilityCard.params_schema` 的类型要求。
- `validate_sop_artifact(payload: dict, rule_packet: dict, general_text: str, supplement_text: str, capability_catalog: list[dict]) -> list[str]`
    - 职责：汇总校验：① 必填顶层与 `sop` 字段齐全；② `sop` 内严禁出现 `build_policy` 专属字段（保障 `B-SOP-06` 分离）；③ `validate_source_quotes` 通过；④ `validate_capability_bindings` 通过；⑤ `decision_order` 合法且不颠倒默认优先级（B001 必须显式包含冲突优先阶段）；⑥ 检查 `required_metadata` 中的关键字段已被 `applicability` 或 `checks` 消费。返回错误列表（空列表表示通过）。
- `extract_runtime_dependencies(sop_payload: dict, capability_catalog: list[dict]) -> list[dict]`
    - 职责：扫描 `sop.applicability`、`sop.checks` 和统一证据能力，自动生成去重排序后的依赖清单 `[{"cap_id", "version", "code_sha256"}]`，确保“结构化 SOP ↔ 运行依赖”100% 一致。

#### (3) `builder/policy_builder.py` — 独立工程 Policy 装配器（业务模块 2）

- `load_global_governance_policy(config: dict, default_path: Path) -> dict`
    - 职责：加载默认治理配置，并从 `config` 中读取非敏感模型名（`model`）；**显式剥离任何 `api_key`、`token`、`secret` 字段**，防止密钥泄露进构建产物。
- `derive_rule_build_policy(rule_packet: dict, sop_payload: dict, dependencies: list[dict], capability_catalog: list[dict], global_policy: dict) -> dict`
    - 职责：纯确定性生成该规则专属的 `build_policy`：
        - `atomic_capabilities`：直接从 `dependencies` 映射为 `["cap_id@version", ...]`；
        - `reuse_decisions`：逐项列出本条规则复用的共享确定性能力、传入的 `sop.params` 参数和具体复用说明（**绝不笼统写“共用大模型”**）；
        - `data_requirements`：汇总 `rule_packet.material_role_candidates` 与 `sop.facts_to_check` 涉及的材料角色；
        - 合并 `global_policy` 中的 `labeling_plan`、`model_and_tool_config`、`evaluation_plugins`、`quality_gates`、`resource_budget`、`promotion_conditions`、`rollback_conditions`。
- `assemble_compiled_rule_artifact(rule_packet: dict, sop_payload: dict, build_policy: dict, dependencies: list[dict], artifact_version: str) -> dict`
    - 职责：组装完整的托盘 3（`CompiledRuleArtifact`），填入 `artifact.source_hash = rule_packet["source_sha256"]` 与 `artifact.dependencies`，执行最终结构校验（确认 `sop` 与 `build_policy` 完全独立、不含 `template_only`），准备落盘至 `engine/rules/{rule_id}@{rule_version}.json`。

## 七、第 3 层设计：业务模块 4、5、6（缺口澄清、依赖图增量、批量容错与封存）编码实施规格

本节为 `build` 阶段的外围扩展与工程加固层，直接建立在第 1 层（模块 3）和第 2 层（模块 1 & 2）之上，补齐特殊缺口规则、多版本增量重建与 60 条稳健交付封存。

### 1. 业务模块 4：规则语义缺口澄清建设（`A-REUSE-03`，专攻 R059 / R060）

- **文件位置**：`builder/clarification_handler.py`
- **澄清原子数据结构（嵌入 `CompiledRuleArtifact.sop.clarifications`）**：

```
{
  "clarification_id": "clr_r060_undefined_small",
  "gap_type": "peer_conflict | undefined_threshold",
  "trigger_condition": {
    "op": "AND",
    "children": [{"op": "eq", "field": "facts.model_carrier", "value": "attached_tag"}]
  },
  "result_label": "ambiguous",
  "reason_code": "rule_semantic_gap_clarification",
  "message": "原文未定义“较小”的尺寸范围，型号在附签上时无法据此判定是否满足例外条件，需澄清阈值定义。",
  "source_quotes": ["较小的练习盒可以把型号放在附签上，其他练习盒须把型号放在外包装。本规则及任务附件未定义“较小”的尺寸范围或判别方法。"],
  "non_gap_fallback": "continue_checks"
}
```
- [smart-chip]**函数级规格**：
    - `validate_clarification_branches(sop_payload: dict, rule_packet: dict) -> list[str]`
        - 职责：校验带语义缺口的规则（如 R059、R060）必须包含非空且可运行的 `clarifications` 列表；每条澄清项必须有精确 `source_quotes`（原文子串）、明确的 `trigger_condition`（绝不允许 `always_true` 一刀切扩散）、结果固定为 `completed + ambiguous`（严禁标记为 `execution_status=error`）；校验 `sop.params` 中**严禁出现未经原文授权的外借数值阈值**（如在 R060 中擅自填入 100 或 80）；校验 `sop.checks` 仍保留不依赖缺口的正常判定分支（R059 非蓝色练习盒、R060 型号已在外包装）。

### 2. 业务模块 5：多版本管理、变更影响分析与增量重建（`B-BUILD-03~04`、`A-INCR-02`、`P-TASK-13/14`）

- **文件位置**：`builder/dag_manager.py`、`builder/version_manager.py`
- **三层真实依赖图结构（落盘为 `BUILD_DIR/build_dag.json`）**：
    - `nodes`：包含三类节点——`rule_source`（`rule_id@ver` + `source_sha256`）、`capability`（`cap_id@ver` + `code_sha256`）、`rule_artifact`（`rule_id@ver` + `artifact_sha256`）。
    - `edges`：`rule_source -> rule_artifact`、`capability -> rule_artifact`（直接从每份 `CompiledRuleArtifact.artifact.dependencies` 汇总生成）。
- **函数级规格**：
    - `build_dependency_graph(compiled_artifacts: list[dict], capability_catalog: list[dict]) -> dict`
        - 职责：基于本次所有规则成品包和共享能力目录，构造标准化的三层有向无环图 `build_dag.json`。
    - `compute_impact_analysis(prev_dag: dict | None, curr_rule_packets: list[dict], curr_capability_catalog: list[dict], prev_rules_dir: Path | None) -> dict`
        - 职责：对比新旧 `source_sha256` 与 `code_sha256`，在依赖图上执行**反向传递闭包**计算，输出 `impact_analysis.json`：
            - `changed_sources` / `changed_capabilities`
            - `affected_rules`（精确等于传递依赖受影响集合）
            - `reused_rules`（不受影响的规则集合）
            - `regression_scope`（覆盖全部直接与间接依赖受影响规则）
            - `version_diffs`（如 B001 `3.0` vs `3.1` 自动做结构化 diff，精准输出仅 `params.small_package_threshold_mm: 100 -> 80` 变更，列出所有复用的未变能力，绝不捏造其他规则变更）。
    - `reuse_unchanged_rule(rule_key: str, prev_build_dir: Path, curr_build_dir: Path) -> dict`
        - 职责：对 `reused_rules` 中的规则，直接从 `prev_build_dir/engine/rules/{rule_key}.json` 原样复制字节到新目录并校验 SHA256 与旧记录完全一致，状态记为 `reused`。
    - `VersionRegistry`（`builder/version_manager.py`，持久化为外部 `version_registry.json`）：
        - `register_build_release(build_dir: Path, root_sha256: str, parent_sha256: str | None, note: str) -> dict`
        - `activate_version(version_id: str) -> dict`（原子切换活动指针 `active_build_dir` 与 `active_root_sha256`，激活前强制重新调用 `artifact_hash.py` 校验目标目录完整性）
        - `rollback_to_version(target_version_id_or_sha: str) -> dict`（将活动指针与运行依赖完整恢复到指定历史发布版本和 hash，绝不删改任何历史目录）。

### 3. 业务模块 6：批量建设管理、容错恢复与合规封存（`B-BUILD-01~02`、`A-INCR-01/03`、覆盖 4 分、`P-TASK-01~06/10~11/16`）

- **文件位置**：`builder/rule_loader.py`、`builder/job_store.py`、`builder/packager.py`、`builder/cli_build.py`
- **函数级规格**：
    - `load_rules_with_isolation(rules_path: Path, general_text: str, supplement_text: str) -> tuple[list[dict], list[dict]]`（`rule_loader.py`）
        - 职责：以 1-based 行号逐行读取 `RULES_JSONL`；捕获 JSON 损坏、重复键、缺 `rule_id`/`version`/`rule_text` 或空字符串等异常，写入 `import_errors`（含 `line_no`、`error_code`、`reason`、`raw_snippet`）；按 `(rule_id, version)` 去重（重复项记告警不产生双份活动记录）；为合法记录计算 `source_sha256`，返回 `(valid_packets, import_errors)`，**坏行绝不阻断合法 60 条**。
    - `BuildJobStore`（`job_store.py`，基于 SQLite 持久化 `build_state.db`）：
        - 持久化 4 类核心对象：`rules`、`build_jobs`、`artifact_versions`、`eval_iter_records`（保障 `P-TASK-16` 界面重启后完整恢复且 ID 不变）。
        - `create_or_resume_job(job_id: str | None, rule_packets: list[dict], out_dir: Path) -> str`：若传入已有中断 `job_id`，自动扫描跳过状态为 `built`/`reused` 的规则，仅将 `pending`/`running`/`failed` 加入待办队列续跑（`A-INCR-01`、`P-TASK-11`）。
        - `retry_single_rule(rule_id: str, rule_version: str) -> str`：单条幂等重试，生成唯一新 `task_id` 执行并保留旧失败记录在历史表（`P-TASK-04`、`P-TASK-10`）。
        - `update_rule_state(job_id: str, rule_key: str, status: str, meta: dict)`：每条规则完成后原子更新状态与单调时钟耗时 `build_seconds`、调用次数、错误码（失败必记 `failed` 与失败步骤，绝不伪装 `built`）。
    - `export_ledger_60(rule_records: dict[str, dict], out_csv: Path) -> None`（`packager.py`）
        - 职责：严格按官方 `60条建设台账模板.csv` 的 11 列顺序输出恰好 `R001`–`R060` 共 60 行： `rule_id,rule_version,build_status,artifact_version,artifact_sha256,trace_path,shared_capabilities,build_seconds,manual_edit_count,accuracy,machine_review_rate`。
        - `manual_edit_count` 必须与真实手工改动 diff 计数一致；`build_seconds` 严格来自 `time.monotonic()`；未知费用或未评测项严格留空/`null` 不填 `0`。
    - `seal_build_directory(build_dir: Path, compiled_records: list[dict], capabilities_dir: Path) -> dict`（`packager.py`）
        - 职责：执行两阶段防自引用封存：
            1. 递归清理 `build_dir` 下 `.DS_Store`、`__pycache__`、`*.pyc` 等临时杂文件；校验全目录无符号链接、无越界路径；
            1. 复制 `engine/capabilities/` 代码及 `cap_registry.json`、`engine/runtime_config.json`（不含密钥）；
            1. 直接调用官方 `artifact_hash.py` 的 `path_digest` 计算每条规则产物文件 `engine/rules/{rule_id}@{ver}.json` 的 SHA256，生成 `artifact_manifest.json`（每个 `(rule_id, rule_version)` 唯一，**绝不指向根目录自身**）写入 `build_dir` 根目录；
            1. 全部落盘后，再调用 `path_digest(build_dir)` 计算整个 `BUILD_DIR` 的根摘要返回给 `VersionRegistry`。
    - `run_build_cli(rules: Path, config: Path, out: Path, resume_job_id: str | None = None, prev_build_dir: Path | None = None) -> dict`（`cli_build.py`）
        - 职责：串联 M1→M6 的标准 CLI 总入口，完整响应 `build --rules RULES_JSONL --config CONFIG_JSON --out BUILD_DIR`。

---

## 八、Antigravity 分层编码派单指南（按拓扑 3 步落地）

将本文档交给 Antigravity 时，建议按以下 **3 次分段派单** 逐层编码与测试，每层跑通后再派下一层：

1. **派单 1（第 1 层底座）**：依据本文档**第五部分**，实现 `engine/capabilities/` 下的 8 个文件与单元测试（覆盖 O/0、I/1、非法公历日、Decimal 单位换算、1% 容差、布尔 bbox/页码拦截、`AND` 短路、自动生成 `cap_registry.json` 并用官方 `artifact_hash.py` 算哈希）。
1. **派单 2（第 2 层核心装配 + 第 3 层模块 4）**：依据**第六部分**与**第七部分第 1 节**，实现 `builder/sop_compiler.py`、`sop_validator.py`、`policy_builder.py`、`clarification_handler.py`、`prompts/compile_sop.md`、`default_governance.json`，并用 `B001@3.0`、`B001@3.1`、`R059@3.0`、`R060@3.0` 跑通单条编译与静态校验测试。
1. **派单 3（第 3 层模块 5 & 6 + 端到端联调）**：依据**第七部分第 2、3 节**，实现 `dag_manager.py`、`version_manager.py`、`rule_loader.py`、`job_store.py`、`packager.py`、`cli_build.py`，完成 5 项端到端验收测试：① 全量 62 条干净重建 + 官方 `artifact_hash.py` 校验；② 注入坏规则行验证行号隔离；③ 中途强杀进程验证断点续跑；④ 模拟改 B001 3.0→3.1 与改单个共享能力验证传递影响分析与选择性重建（无关规则 hash 不变）；⑤ 激活与回滚至历史发布版本。


---

## 附录：Layer 1 共享能力演进与实测修订记录（v6 同步）

1. **`cap.cross_source_match@1.0.0`（[cross_source.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/capabilities/cross_source.py)）**：`pair_map_exact` 新增 `has_unreadable` 参数支持——先检查已读键对是否与 `declared_pairs` 存在明确错配或多余项，只要存在明确矛盾直接判 `reject`（`pair_map_mismatch`）；仅当已读子集完全一致且 `has_unreadable=True` 时判 `ambiguous`（`pair_map_partial_unreadable`）。
2. **`cap.model_norm@1.0.0`（[text_model.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/capabilities/text_model.py)）**：调整缺失判别顺序——在确认 `actual_unreadable=False` 后先检查 `actual_model_missing`（明确缺失直接 `reject`），再检查 `declared_model_missing`（`ambiguous`）。
3. **`cap.date_interval@1.0.0`（[date_ops.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/capabilities/date_ops.py)）**：`check_withdrawal_boundary` 在合法 `withdrawal_date >= issue_date` 且 `review < withdrawal`、且未提供独立有效期区间时返回 `pass`（`withdrawal_boundary_ok`），避免纯撤回日期界定误报 `start_date_missing`。
4. **能力指纹与全量验收**：[cap_registry.json](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/engine/capabilities/cap_registry.json) 已同步更新各算子 SHA256 指纹；`runs/baseline_build`（62/62 规则，0 失败）与全仓库回归测试 58/58 全部通过。
