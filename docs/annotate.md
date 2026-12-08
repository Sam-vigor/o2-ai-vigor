# O2 AI 商品审核官：`annotate` 阶段需求与现状差距分析（`annotate.md`）

**当前阶段：仅聚焦第 1 步——吃透题目要求 + 盘点“已有底座 vs 还差什么”（Gap Analysis）**。待本步需求与缺口全部确认无误后，再逐步推进模块划分、拓扑顺序与逐层设计。

## 一、题目对 `annotate` 的精确要求

### 1. 命令接口与输入输出

```
annotate --input INPUT_JSONL --targets TARGETS_JSONL --artifacts BUILD_DIR --out ANNOTATIONS_JSONL
```
[smart-chip]

- **输入 1：`INPUT_JSONL` + 同目录 `assets/` 图片**：与 `infer` 完全一致的审核任务（含 `audit_unit_id`、`rule_id`、`rule_version`、`review_date`、`metadata`、`materials`）。
- **输入 2：`TARGETS_JSONL`（42 个标注目标）**：每行指定一个局部提取任务，固定 8 个字段：
    - `annotation_id`（目标唯一 ID）、`audit_unit_id`（所属审核单元）、`material_id`（目标图片 ID）、`page_index`（源页码，正整数）；
    - `target`（中文提取指令，例如“提取指定材料中的型号完整文本行，包含字段名。不可读时value=null，框选该行或其遮挡区域”，或矩阵交叉格“输出图例对应的有记录/无记录”）；
    - `value_type="string_or_null"`、`normalization="unicode_nfkc_strip"`、`bbox_format="normalized_xyxy"`。
- **输入 3：`BUILD_DIR`**：与 `infer` 相同的冻结活动产物目录。
- **输出**：
    - `ANNOTATIONS_JSONL`：每个目标严格 8 个字段（`annotation_id`, `audit_unit_id`, `material_id`, `page_index`, `value`, `status`, `label`, `bbox`）；
    - 失败目标另存 `<out>.errors.json`（严禁伪造 `unreadable` 或编造答案）。

### 2. 评分标准与 6 项硬红线（总分 7 分，42 个目标）

得分公式：$7 \times \text{全部 6 项同时正确的目标数} / 42$。错任何 1 项本题 0 分：


1. **`value` 与 JSON 类型**：双方先 `NFKC + strip()`，之后**内部字符、标点、空格、大小写必须完全一致**（严禁把业务规则里“型号忽略大小写/连字符”用到标注值上！）；要求含字段名必须含字段名（如 `"型号:EDU-753"`，冒号两侧零空格）；矩阵格仅输图例状态字；不可读时 `value` 必为 JSON `null`。
1. **`status`（3 选 1）**：
    - `value`：目标可读且**本目标自身**合法；
    - `unreadable`：目标不可读，此时 `value` 必须为 `null`；
    - `invalid_value`：目标可读但**本目标自身**违反明确格式或取值约定（如 `"材料编号:QLAB-75382"` 少 1 位数字）；**同图其他字段违规绝不能把本目标标成 `invalid_value`**。
1. **`label`（3 选 1：`pass` / `reject` / `ambiguous`，不允许 `null`）**：该 `audit_unit_id` 在**整条规则和全部材料下**的全局审核结论，不是单看这个局部目标对不对。
1. **标识符与源页码**：4 个标识原样回传，`page_index` 为非布尔正整数，且 `(material_id, page_index)` 真实属于该任务。
1. **`bbox` 精定位**：归一化 `[x1, y1, x2, y2]`（非布尔、`0 <= x1 < x2 <= 1`、`0 <= y1 < y2 <= 1`），与标准答案框 **$\text{IoU} \ge 0.5$**（若被遮挡，公开样例要求框选整行含字段名与遮挡块区域）。
1. **无缺失、无重复、无伪造**：缺失/重复/未知目标不计分，真正执行故障记入 `.errors.json`。


---

## 二、现状盘点：基于已跑通的 `build` + `infer`（v4），我们现在有什么、还差什么？

| **能力维度** | **我们现在已经有什么（`build` + `infer` v4 已有）** | **完成 `annotate` 现在还差什么（待补缺口）** |
| --- | --- | --- |
| **1. 全局 `label` 推理** | 已有跑通的 `infer` v4 管道（64 单元 0 报错、`Q=0.7230`）与 `VersionedCache` | ① 缺少按 `audit_unit_id` 批量去重复用 `infer` 的轻量适配层； ② 缺少上游 `infer` 返回 `execution_status="error"` 时的拦截分流机制（因为标注输出不允许 `label=null`）。 |
| **2. 文本行与坐标定位** | 已有 `runtime/vision/` 的读图、独立标签框、OCR 文本行与紧致 `bbox`、矩阵网格解析 | ① **缺纯灰色实心矩形遮挡块检测**（目前只有斜纹遮挡检测，公开标注样例 2 用的是纯灰实心块）； ② **缺“同行文字 + 遮挡块”水平合并框**（公开样例 2 的标准 `bbox` 圈的是 `型号：` + 右侧灰块整行，单独圈哪半边都可能 IoU < 0.5）； ③ 缺把上述候选框统一编号并渲染给模型做精准定位的机制。 |
| **3. 局部 `target` 指令理解与值提取** | 已有 `deepseek-flash` 原生多模态接入能力与 4 个视觉核验槽位 | ① 缺少针对 `TARGETS_JSONL` 中任意中文 `target` 指令（如“含字段名完整行” vs “矩阵交叉格图例状态字”）的定向提取能力； ② **缺 OCR 冒号两侧多余空格清洗**（OCR 易吐 `"型号 : EDU-753"`，而真值归一化后要求 `"型号:EDU-753"` 零空格，同时严禁改动大小写和连字符）。 |
| **4. 目标级 `status` 判定** | 已有 `build` 共享工具箱（`QLAB-\d{6}`、日期、批次、正整数等格式校验算子） | 缺少**仅针对单个目标字段自身**的独立 `status` 判定器（把“本字段格式非法 `invalid_value`”与“同图其他字段违规导致整条规则 `reject`”彻底隔离开）。 |
| **5. 标注协议安检与入口** | 已有 `contracts.py` 的 `annotation_errors` 与 `validate_annotations.py` 官方脚本 | 缺少 `annotate` CLI 入口、`TARGETS_JSONL` 联合校验、`annotation_errors` 出口安检及 `.errors.json` / `.trace.jsonl` 失败隔离落盘。 |

## 三、五大业务模块划分（一一对应 5 块缺口，已确认）

1. **业务模块 1：任务/目标联合接入、`infer` 结论复用与上游故障拦截**（补缺口 1，纯程序代码）
    - 校验 `INPUT_JSONL`、`TARGETS_JSONL` 与 `BUILD_DIR`；按 `audit_unit_id` 去重复用 `infer` 管道获取全局 `label` 与 `VisualToolOutput`；若上游 `infer` 返回 `execution_status="error"`，直接将该单元对应的全部 `annotation_id` 拦截写入 `.errors.json`，绝不伪造 `label`。
1. **业务模块 2：SoM 高精候选框池构建与同行遮挡合并**（补缺口 2，纯程序代码）
    - 复用 `runtime/vision/` 底座，补齐**纯灰色实心矩形遮挡块检测**与**同行文字 + 遮挡块水平合并**；汇总 `text_line`、`occlusion`、`merged_occluded_line`、`matrix_cell` 四类精准框，统一编号 `[C0, C1, ...]` 并在内存中渲染 SoM 选框图。
1. **业务模块 3：按 `target` 指令选号与精确抄字**（补缺口 3，**本阶段唯一 Agent 点：`deepseek-flash`**）
    - 输入 `target` 指令 + SoM 选框图 + 候选文本表，让 VLM 只做封闭选号与原样抄字（含矩阵图例状态字与 `O/0/I/1` 局部放大精核）；坐标直接取选中候选框的像素级 `bbox`，严禁碰全局 `label`。
1. **业务模块 4：文本精洗与目标级 `status` 确定性复核**（补缺口 3 清洗 + 缺口 4，纯程序代码）
    - 不可读强制锁定 `status="unreadable"` 且 `value=null`；可读时执行 `unicode_nfkc_strip` 并清洗冒号两侧多余空格（死守大小写和连字符）；调 `build` 共享算子**只查本目标这一个字段自身**，精准区分 `value` 与 `invalid_value`。
1. **业务模块 5：协议安检、失败隔离与双账本落盘**（补缺口 5，纯程序代码）
    - 组装 8 字段记录并逐条过官方 `contracts.py` 的 `annotation_errors` 硬安检（轻微格式瑕疵最多自救 1 次）；合格写入 `ANNOTATIONS_JSONL`，真正失败写入 `<out>.errors.json`，完整过程写入 `<out>.trace.jsonl`。


---

## 四、`annotate` 阶段四层拓扑推进顺序

延续 `build` 与 `infer` 的“先定托盘与异常红线 → 再造双底座 → 再装核心提取与复核 → 最后安检交卷”四层拓扑推进：


| **推进层级** | **包含模块** | **角色定位** | **依赖关系说明** |
| --- | --- | --- | --- |
| **第 0 层（契约与异常层）** | **4 种标准数据托盘** + **异常分流契约** | 全链路数据与报错规范 | 先定死模块间交接的数据格式，以及“凡上游/工具异常一律分流 `.errors.json`、绝不伪造 `unreadable`”的死红线。 |
| **第 1 层（底座复用层）** | **业务模块 1**（`infer` 复用与故障拦截） **业务模块 2**（SoM 候选框池与同行合并） | 结论底座 + 坐标底座 | 直接复用 `build` 与 `infer` 底座；写完即可在公开样例 3 张图上单独验证整行合并框 $\text{IoU} \ge 0.85$ 与上游故障拦截。 |
| **第 2 层（核心提取与复核）** | **业务模块 3**（VLM 选号抄字） **业务模块 4**（冒号清洗与单字段 `status` 复核） | 定位大脑 + 确定性裁判 | 模块 3 只管选号和原样抄字；模块 4 复用 `build` 共享算子只查本目标自身合法性，防同图其他字段污染。 |
| **第 3 层（安检与交付）** | **业务模块 5**（`annotation_errors` 硬安检与三文件落盘） | 出厂安检门 | 过官方 `contracts.py` 与 `validate_annotations.py` 校验，确保公开样例拿满 `7/7`。 |


---

## 五、第 0 层设计：`annotate` 标准数据流样式与异常分流契约

### 1. 四种跨模块流转的标准数据托盘

#### 托盘 1：`AnnotationUnitContext`（业务模块 1 产出，按 `audit_unit_id` 去重缓存）

```
{
  "audit_unit_id": "uf2a3e6a350a73203392741fcddc25a7d",
  "raw_task": { "...": "..." },
  "global_label": "ambiguous",
  "infer_pred": { "...": "..." },
  "visual_tool_outputs_by_material": {
    "m81dd90e4bd2f9f50276c7ce1a647f6f1#1": { "/* 来自 infer 托盘 2 VisualToolOutput */": "..." }
  },
  "compiled_rule": { "/* 来自 build 托盘 3 */": "..." },
  "artifact_version": "v1.0.0"
}
```
[smart-chip]

*(若该* *`audit_unit_id`* *在* *`infer`* *阶段返回* *`execution_status="error"`**，则不产生此托盘，直接将该单元名下所有* *`annotation_id`* *写入失败分流队列。)*

#### 托盘 2：`SoMCandidatePool`（业务模块 2 产出，按 `material_id#page_index` 去重缓存）

```
{
  "material_id": "m81dd90e4bd2f9f50276c7ce1a647f6f1",
  "page_index": 1,
  "image_size": [1440, 1080],
  "candidates": [
    {"cid": "C0", "kind": "text_line", "bbox": [0.116, 0.182, 0.172, 0.228], "ocr_text": "型号 :", "meta": {"conf": 0.96}},
    {"cid": "C1", "kind": "occlusion", "bbox": [0.180, 0.184, 0.242, 0.227], "ocr_text": null, "meta": {"pattern": "solid_gray"}},
    {"cid": "C2", "kind": "merged_occluded_line", "bbox": [0.116, 0.182, 0.242, 0.228], "ocr_text": "型号 : [OCCLUDED]", "meta": {"merged_from": ["C0", "C1"]}},
    {"cid": "C3", "kind": "text_line", "bbox": [0.116, 0.258, 0.371, 0.302], "ocr_text": "材料编号 : QLAB-753826", "meta": {"conf": 0.99}}
  ],
  "som_image_bytes": "<PNG bytes with [C0],[C1],[C2],[C3] drawn>"
}
```
#### [smart-chip]托盘 3：`GroundedTargetDraft`（业务模块 3 产出）

```
{
  "annotation_id": "public-annotation-2",
  "audit_unit_id": "uf2a3e6a350a73203392741fcddc25a7d",
  "material_id": "m81dd90e4bd2f9f50276c7ce1a647f6f1",
  "page_index": 1,
  "selected_cids": ["C2"],
  "resolved_bbox": [0.116, 0.182, 0.242, 0.228],
  "raw_value": null,
  "visual_readability": "unreadable",
  "target_kind": "full_field_line",
  "vlm_trace": { "...": "..." }
}
```
#### [smart-chip]托盘 4：`AnnotationDeliverable`（业务模块 4 + 5 产出）

- **主交卷行 `AnnotationRow`**（写入 `ANNOTATIONS_JSONL`，严格 8 字段）： `{"annotation_id", "audit_unit_id", "material_id", "page_index", "value", "status", "label", "bbox"}`
- **失败隔离行 `AnnotationErrorRecord`**（写入 `<out>.errors.json`）： `{"annotation_id", "audit_unit_id", "error_class", "error_code", "stage", "message", "upstream_error_envelope"}`
- **留痕行 `AnnotationTraceRecord`**（写入 `<out>.trace.jsonl`）：记录 `global_label` 来源、选中 `cid`、清洗前后 `value` 对比、单字段 `status` 校验依据与单调时钟耗时。

### 2. 异常与失败分流契约（复用 `runtime/exceptions.py`）

- 直接复用 `infer` 第 0 层的 `AuditRuntimeError` 六大异常家族（`InputContractError`、`ArtifactBindingError`、`MediaIOError`、`PerceptionToolError`、`SopExecutionError`、`OutputContractError`）。
- **核心分流红线**：
    1. `annotate` 输出协议没有 `execution_status="error"` 字段，且 `label` 严禁为 `null`；
    1. 因此，无论是上游 `infer` 返回 `error`，还是模块 1–5 任意一步抛出 `AuditRuntimeError`（在受控重试 1 次后仍失败），**严禁把异常伪造成 `status="unreadable"` 或编造 `label` 塞进 `ANNOTATIONS_JSONL`**，必须统一封装为 `AnnotationErrorRecord` 写入 `<out>.errors.json`，并把完整 `ErrorEnvelope` 留存到 `<out>.trace.jsonl` 以便溯源。


---


**待确认与追加部分**：确认第 0 层（4 种标准托盘 + 异常分流契约）与四层拓扑后，下一轮进入 **第 1 层底座（模块 1 + 模块 2）及第 2、3 层的逐层模块/函数级编码规格与派单指南**。

## 六、第 1 层设计：双底座复用层（业务模块 1 + 业务模块 2）编码实施规格

本节为面向编码实现（Antigravity）的第 1 层精确规格，包含 `runtime/annotate/context_loader.py`（模块 1）与 `runtime/annotate/som_pool.py`（模块 2）。设计中重点嵌入了**全题型泛化机制**（不仅覆盖公开 3 个文本行样例，还原生支持纯灰/斜纹遮挡、多行折行合并、组件矩阵交叉格、图形/图标目标以及未知新样式的前景边缘吸附兜底）。

### 1. 业务模块 1：任务/目标联合接入、`infer` 复用与故障拦截（`runtime/annotate/context_loader.py`）

- **核心职责**：复用 `runtime/loader.py` 与 `infer` v4 主干，零重复推理，严格拦截上游 `error`。
- **函数级规格**：
    - `load_and_validate_targets(tasks_path: Path, targets_path: Path) -> tuple[dict[str, dict], list[dict], list[dict]]`
        - 职责：调用 `contracts.read_rows` 严格加载 `INPUT_JSONL` 与 `TARGETS_JSONL`；逐条校验 `TARGETS_JSONL` 是否满足 `annotation_task.schema.json`（8 个必填字段、`value_type=="string_or_null"`、`normalization=="unicode_nfkc_strip"`、`bbox_format=="normalized_xyxy"`、非布尔正整数 `page_index`、`annotation_id` 唯一、`audit_unit_id` 存在且 `(material_id, page_index)` 真实属于该任务）；非法或重复目标直接封装为 `AnnotationErrorRecord` 收入 `init_errors`，不阻断其余合法目标。
    - `resolve_unit_infer_contexts(tasks_by_id: dict[str, dict], needed_unit_ids: set[str], input_dir: Path, build_dir: Path) -> tuple[dict[str, dict], dict[str, dict]]`
        - 职责：
            1. 调用 `runtime/loader.py` 的 `load_and_verify_build_dir(build_dir)` 验真冻结产物；
            1. 仅对 `needed_unit_ids`（去重后的商品单元集合）调用 `infer` v4 单单元推理入口（复用 `VersionedCache`），获取每个单元的 `PredictionRow` 与底层 `VisualToolOutput`；
            1. 若某单元 `infer` 返回 `execution_status == "completed"` 且 `label in ("pass", "reject", "ambiguous")`：组装 **托盘 1 `AnnotationUnitContext`** 存入 `unit_contexts[uid]`；
            1. 若某单元 `infer` 返回 `execution_status == "error"`：将其 `ErrorEnvelope` 记入 `failed_units[uid]`，后续直接把该单元名下全部 `annotation_id` 分流至 `<out>.errors.json`（严禁填假 `label`）。

### 2. 业务模块 2：全题型泛化 SoM 高精候选框池构建（`runtime/annotate/som_pool.py`）

- **核心职责**：复用 `runtime/vision/`，并补齐纯灰遮挡、同行合并、矩阵格与图形候选，确保面对隐藏集 42 个任意题型均能提供高精候选框（$\text{IoU} \ge 0.85$）与通用兜底。
- **函数级规格**：
    - `detect_solid_gray_occlusions(image: np.ndarray, label_boxes: list[dict] | None = None) -> list[dict]`
        - 职责：【实图补强】检测低饱和度、内部像素方差极小且与背景（浅灰底/米白底/纯白标签底）存在清晰边界的纯灰色实心矩形遮挡块（如 `public-annotation-2`），输出 `[{"occ_id", "bbox", "pattern": "solid_gray"}]`；并与 `geometry.py` 的斜纹遮挡块合并去重。
    - `merge_same_line_text_and_occlusion(ocr_lines: list[dict], occlusions: list[dict], y_overlap_min: float = 0.45, max_x_gap: float = 0.08) -> list[dict]`
        - 职责：【实图补强】扫描同一水平带内紧邻的 OCR 字段前缀框（如 `型号 :`）与遮挡块（斜纹或纯灰），计算最小外接合并框 `[min(x1), min(y1), max(x2), max(y2)]`，生成 `kind="merged_occluded_line"` 候选框（同时保留独立 `text_line` 与独立 `occlusion` 框，兼顾“整行框选”与“纯遮挡块框选”两种出题口径）。
    - `extract_matrix_cell_candidates(matrix_grid: dict | None) -> list[dict]`
        - 职责：【矩阵泛化】当 `VisualToolOutput.matrix_grid` 非空时，将所有行列交叉单元格转为 `kind="matrix_cell"` 候选框，并在 `meta` 中附带 `row_label`（组件编号）、`col_label`（型号）与初步格内状态（`present` / `absent` / `unreadable`），直接支撑 R050 矩阵标注题。
    - `extract_shape_and_region_candidates(visual_output: dict) -> list[dict]`
        - 职责：【图形/区域泛化】将 `geometry_shapes`（空心圆、三角点、星形、圆点等）与独立 `label_boxes` 也转为低优先级补充候选框（`kind="geometry_shape"` / `kind="label_box"`），应对隐藏集可能出现的非文本目标标注。
    - `snap_bbox_to_foreground(image: np.ndarray, rough_bbox: list[float], pad_ratio: float = 0.01) -> list[float]`
        - 职责：【未知新样式泛化兜底】当模块 3 遇到候选池漏检、由 VLM 返回粗框 `fallback_bbox` 时，在粗框局部区域内基于非背景前景像素紧致边界做像素级微调吸附，并强制钳制至合法 `[0, 1]` 范围（`x1 < x2, y1 < y2`），防止漂移。
    - `build_som_candidate_pool(image: np.ndarray, visual_output: dict, material_id: str, page_index: int, target_hint: str | None = None) -> dict`
        - 职责：
            1. 汇总上述全部候选框（`text_line`、`occlusion`、`merged_occluded_line`、`matrix_cell`，按需附加 `geometry_shape`），按 `(y1, x1)` 稳定排序并统一分配编号 `C0, C1, C2...`；
            1. 在内存图像副本上绘制高对比度细框与不遮挡文字的编号标签，编码为 PNG 字节；
            1. 返回标准 **托盘 2 `SoMCandidatePool`**（按 `(material_id, page_index)` 缓存，同图多目标零重复渲染）。

## 七、第 2 层设计：核心提取与复核层（业务模块 3 + 业务模块 4）编码实施规格

本节承接第 1 层双底座（`context_loader.py` 与 `som_pool.py`），规定 `annotate` 的局部视觉选号抄字（唯一 Agent 点）与确定性文字精洗/单字段状态裁判。

### 1. 业务模块 3：受控视觉选号与精确抄字（`runtime/annotate/grounding_agent.py` — **唯一 Agent 点**）

- **模型约定**：复用 `infer` v4 已验证的 `deepseek-flash` 原生 `image_url`（base64 PNG）多模态能力，无需额外第三方 VLM Key。
- **函数级规格**：
    - `build_grounding_prompt(target_row: dict, som_pool: dict) -> list[dict]`
        - 职责：构造紧凑的结构化定位请求，向 VLM 提供 `target_row["target"]`、带编号的 `som_image_bytes` 以及精简候选清单 `[{"cid", "kind", "ocr_text", "meta"}]`；明确约束：① 优先从候选编号中单选或多选（多行折行文案可多选相邻框）；② 严格遵循 `target` 指令决定是否含字段名或仅输出矩阵图例状态字；③ 被遮挡/模糊严禁猜测文字，必须返回 `raw_value=null` 与 `visual_readability="unreadable"`；④ 仅候选池确无对应框时才填写 `fallback_bbox`；⑤ 严禁输出或干预全局 `label`。
    - `merge_selected_bboxes(selected_cids: list[str], candidates: list[dict]) -> list[float] | None`
        - 职责：纯确定性计算所有选中 `cid` 的最小外接归一化框 `[min(x1), min(y1), max(x2), max(y2)]`（单选即原样取像素级精准框，多选自动支持多行折行合并）。
    - `ground_target_with_som(target_row: dict, som_pool: dict, orig_image: np.ndarray, vlm_client: Any, max_retries: int = 1) -> dict`
        - 职责：
            1. 调用 `deepseek-flash` 获取严格 JSON：`{"selected_cids": list[str], "raw_value": str | null, "visual_readability": "readable" | "unreadable", "target_kind": "full_field_line" | "value_only" | "matrix_cell" | "phrase" | "other", "fallback_bbox": list | null}`；
            1. 若超时/HTTP 错误抛 `PerceptionToolError(retryable=True)`；若 JSON 损坏或字段缺失重试 `max_retries` 次，仍失败抛 `PerceptionToolError(retryable=False)`；
            1. 坐标解析：优先调 `merge_selected_bboxes`；若 `selected_cids` 为空且 `fallback_bbox` 合法，调用 `som_pool.snap_bbox_to_foreground` 做像素边缘吸附兜底；仍无合法框抛 `PerceptionToolError(retryable=False)`；
            1. 易混字符精核：当 `visual_readability == "readable"` 且 `raw_value` 非空、包含 `{O, 0, I, 1, l}` 时，调用 `crop_normalized_bbox` 裁剪局部高清图做 1 次字符精核；
            1. 组装并返回 **托盘 3 `GroundedTargetDraft`**。

### 2. 业务模块 4：文本精洗与目标级 `status` 确定性复核（`runtime/annotate/status_verifier.py` — 纯程序代码）

- **函数级规格**：
    - `normalize_annotation_value(raw_value: str | None, target_row: dict, visual_readability: str, target_kind: str) -> str | None`
        - 职责：
            1. 若 `visual_readability == "unreadable"` 或 `raw_value is None` → 强制返回 `None`；
            1. 执行 `unicodedata.normalize("NFKC", raw_value).strip()`；
            1. 【补齐真值坑 2】当 `target_kind == "full_field_line"`（含字段名完整行）时，清洗**首个字段分隔冒号**两侧多余空白（`re.sub(r"\s*:\s*", ":", s, count=1)`，注意绝不破坏值内部的 `https://` 等协议冒号），确保 `"型号 : EDU-753"` → `"型号:EDU-753"`；**严禁改变英文字母大小写、连字符或数字**；
            1. 当 `target_kind == "matrix_cell"` 时，去除多余装饰，仅保留图例对应的状态文字（如 `"有记录"` / `"无记录"`）。
    - `verify_target_status(value: str | None, visual_readability: str, target_row: dict, compiled_rule: dict, capability_resolver: Callable) -> str`
        - 职责：纯确定性判定本目标自身的 `status`（`value` / `unreadable` / `invalid_value`）：
            1. 若 `visual_readability == "unreadable"` 或 `value is None` → 直接返回 `"unreadable"`；
            1. 解析 `target_row["target"]` 指向的具体字段值（若含字段名则剥离首个 `:` 之前的字段名，仅取右侧字段值做校验），动态调用 `build` 共享能力箱中对应的格式/日期/数值校验算子（如材料编号验 `^QLAB-\d{6}$`、批次号验 `YYYYMMDD-NNN` + 公历合法性、日期验公历合法性、整件数验正整数+“件”、支持地址验 `https://`+主机名、矩阵格验合法图例状态）；
            1. **单目标隔离铁律**：仅当**本目标自身**明确违反格式或取值约定时返回 `"invalid_value"`，否则返回 `"value"`；**严禁受同图其他字段违规或全局 `label == "reject"` 的影响**。


---

## 八、第 3 层设计：安检与落盘层（业务模块 5 `cli_annotate.py`）编码实施规格

- **文件位置**：`runtime/annotate/cli_annotate.py`（并接入主入口 `annotate` 子命令）。
- **函数级规格**：
    - `validate_and_finalize_annotation(draft: dict, value: str | None, status: str, target_row: dict, unit_ctx: dict) -> dict`
        - 职责：
            1. 严格拼装 8 字段 `AnnotationRow`：原样回传 `annotation_id`、`audit_unit_id`、`material_id`、`page_index`（确保非布尔正整数），`label = unit_ctx["global_label"]`，填入 `value`、`status`、`bbox`；
            1. 调用官方 `contracts.py` 的 `annotation_errors(row, target_row, unit_ctx["raw_task"])` 做硬安检；
            1. 若仅出现轻微坐标越界或浮点钳制瑕疵，执行最多 1 次确定性自救（严禁修改 `value`、`status`、`label` 语义）；再次校验仍不通过则抛出 `OutputContractError`。
    - `run_annotate_cli(input_path: Path, targets_path: Path, artifacts_dir: Path, out_path: Path) -> dict`
        - 职责：响应 `annotate --input INPUT_JSONL --targets TARGETS_JSONL --artifacts BUILD_DIR --out ANNOTATIONS_JSONL`：
            1. 调用模块 1 加载并联合校验任务与目标，去重复用 `infer` 拿大局 `label` 与 `VisualToolOutput`；上游 `infer` 失败的单元对应目标直接记入 `errors`；
            1. 按 `(material_id, page_index)` 缓存调用模块 2 构建 `SoMCandidatePool`；
            1. 逐目标用 `time.monotonic()` 计时，走 `模块 3 选号抄字 → 模块 4 精洗与单字段状态复核 → 模块 5 安检`；统一捕获 `AuditRuntimeError`（`retryable=True` 最多重试 1 次，仍失败则封装为 `AnnotationErrorRecord` 写入 `errors`，**严禁伪造 `unreadable` 或编造答案**）；
            1. 严格 UTF-8 写出 `ANNOTATIONS_JSONL`（无重复键、无 `NaN`/`Infinity`、无重复 `annotation_id`）、`<out>.errors.json` 与 `<out>.trace.jsonl`。


---

## 九、Agent 与确定性程序边界规范（编码必守红线）

**核心原则**：在 `annotate` 阶段，**只有业务模块 3（`runtime/annotate/grounding_agent.py`）允许调用 VLM Agent（`deepseek-flash`）**，且只负责看 SoM 选框图做选号与原样抄字；其余所有大局结论复用、候选框切分与合并、冒号清洗、单字段 `status` 判定、协议安检与落盘 **100% 用确定性程序代码实现**。


| **业务模块 / 子文件** | **实现方式** | **职责边界与红线** |
| --- | --- | --- |
| **模块 1：`runtime/annotate/context_loader.py`** | **纯确定性程序代码** | `INPUT_JSONL`/`TARGETS_JSONL` 联合校验、按单元去重复用 `infer` 拿全局 `label`、拦截上游 `error` 分流 `.errors.json`。 |
| **模块 2：`runtime/annotate/som_pool.py`** | **纯确定性程序代码（CV/OCR）** | 复用 `runtime/vision/`、检测纯灰+斜纹遮挡、同行文字与遮挡合并、提取矩阵格与图形框、渲染 SoM 编号图、前景边缘吸附兜底。 |
| **模块 3：`runtime/annotate/grounding_agent.py`** | **VLM Agent（唯一 Agent 点，`deepseek-flash`）** | 仅负责看 SoM 选框图与 `target` 指令做选号（含多行合并与降级粗框）与原样抄字/可读性判断；严禁碰全局 `label`。 |
| **模块 4：`runtime/annotate/status_verifier.py`** | **纯确定性程序代码** | 强制 `unreadable → null`、清洗字段分隔冒号两侧多余空格（保护 `https://` 与大小写/连字符）、调 `build` 共享算子仅校验本目标自身判 `value` vs `invalid_value`。 |
| **模块 5：`runtime/annotate/cli_annotate.py`** | **纯确定性程序代码** | 调用官方 `annotation_errors` 硬安检、异常分流写 `.errors.json`（绝不伪造 `unreadable`）、严格 UTF-8 落盘三文件。 |


---

## 十、Antigravity 分层编码派单指南（`annotate` 按拓扑 3 步落地）

1. **派单 1（第 1 层双底座：模块 1 + 模块 2）**：依据**第六部分**，实现 `runtime/annotate/context_loader.py` 与 `som_pool.py`，在 `03_公开开发集/标注样例/` 3 张真图上跑单测，验证：① 纯灰遮挡块检出且与同行 `型号：` 自动合并；② 3 个样例候选池中均存在与 `annotation_gold.jsonl` 的 $\text{IoU} \ge 0.85$ 的候选框；③ 模拟上游 `infer` 返回 `error` 时目标被正确拦截进失败队列。
1. **派单 2（第 2 层核心：模块 3 + 模块 4）**：依据**第七部分**，实现 `grounding_agent.py`（接 `deepseek-flash`）与 `status_verifier.py`，单测验证：① 冒号空白清洗（`"型号 : EDU-753"` → `"型号:EDU-753"`，且 `https://example.com` 不被破坏、大小写与连字符不变）；② `"材料编号:QLAB-75382"` 精准判 `invalid_value`；③ 遮挡样例精准判 `unreadable + null`；④ 同图其他字段违规绝不把正常目标判成 `invalid_value`。
1. **派单 3（第 3 层安检验收 + 泛化压力测试：模块 5）**：依据**第八部分**，实现 `cli_annotate.py` 并接入主入口 `annotate` 子命令；① 在 `03_公开开发集/标注样例/` 上端到端运行，调用官方 `02_协议与评分/校验工具/validate_annotations.py` 验证 **`score7 = 7.0`（3/3 全对，`issues=[]`, `missing=[]`）**；② 从公开开发集 64 题中抽选 R050 组件矩阵格、斜纹遮挡、多行折行警示语、日期/批次号自拟 8–10 个泛化目标跑通压力测试。


---

## 附录：实现修订与端到端验收记录（v6 同步）

1. **视觉底座共享去重**：将 `detect_solid_gray_occlusions` 下沉至公共视觉层 [geometry.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/vision/geometry.py)，[som_pool.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/annotate/som_pool.py) 直接复用，消除 `infer` 与 `annotate` 间的重复实现。
2. **协议命名与局部精核对接**：[grounding_agent.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/annotate/grounding_agent.py) 直接复用 [cross_verifier.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/cross_verifier.py) 的 `run_closed_verification_slot("verify_char_exact", ...)` 完成易混字符局部精核；[cli_annotate.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/annotate/cli_annotate.py) 严格对齐官方 `04_最小对接样例/app.py` 命名，写出 `<out>.errors.json` 与 `<out>.trace.jsonl`。
3. **文本行盒高对齐**：[som_pool.py](file:///e:/Desktop/SHIEYIN比赛/产品审核官/o2-ai-vigor/runtime/annotate/som_pool.py) 对紧致字墨框增加轻微行高内边距对齐，公开 3 样例候选框 IoU 分别达到 `0.9204`、`0.7730`、`0.8530`。
4. **端到端验收结果**：
   - 官方 `validate_annotations.py` 实测：`score7 = 7.0`（3/3 全对，`issues=[]`, `missing=[]`, `error_count=0`）；
   - 10 题多题型泛化压测（非法公历日期、单目标隔离、纯灰遮挡、箭头对应关系、R050 矩阵格）：10/10 完成且 `validate_annotations.py` 0 异常。
