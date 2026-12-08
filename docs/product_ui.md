O2 AI 商品审核官：产品化 Web UI 工程设计规格书（`product_ui.md`）

**状态**：已定稿，覆盖全部 7 大章节（15 分精确要求与 6 块缺口 → 极简零踩坑核心思路与 6 大业务模块 → 四层拓扑与 L0 SQLite 四类持久化表/数据托盘/异常处置卡 → L0\~L3 函数级/API/5 视图交互设计 → 100% 确定性边界表 → Antigravity 4 波派工与 20 项满分验收闭环），采用 FastAPI + SQLite WAL + 原生 HTML/CSS/JS，可直接交付 Antigravity 落地。

# 一、题目对产品化 Web UI 的精确要求（总分 15 分）

### 1. 运行与验收总体约束（来自《学生赛题说明》与《验收项目与评分细则》）

- **本地一键启动即可**：无需部署公网服务，评委能按运行说明在本地启动并操作（不限定前端框架与视觉装饰风格）。
- **严格真实执行，杜绝静态假页面**：所有操作必须真实驱动后台 `build` / `infer`（v6）/ `annotate` / `evaluate` / `iterate` 进程与持久化存储，"无法运行的静态展示不算完成"。
- **严守标签隔离红线**：Web UI 调用 `evaluate` 时仍通过隔离评测进程运行，绝不把 `references` 真值泄漏到 `build` / `infer` / `iterate` 流程中。

### 2. 16 项客观操作任务（`P-TASK-01 ~ P-TASK-16`，每项 0.5 分，共 8 分，客观 0/1 计分）

| 业务域 | 任务 ID | 分值 | 任务名称 | 官方硬验收标准 |
| --- | --- | --- | --- | --- |
|  | `P-TASK-01` | 0.5 | 导入全部规则 | 60 个唯一规则 ID（R001–R060，含基础规则共存）和正确版本可见。 |
|  | `P-TASK-02` | 0.5 | 重复导入 | 重复导入后唯一记录仍为 60，无重复活动项（幂等去重）。 |
|  | `P-TASK-03` | 0.5 | 异常导入定位 | 显示具体行号或记录错误；合法结果仍可见（单条坏记录隔离）。 |
|  | `P-TASK-04` | 0.5 | 单条真实构建 | 任务 ID 可对应真正构建进程和产物（非假进度/假状态）。 |
|  | `P-TASK-05` | 0.5 | 批量状态可核对 | 各状态数量与组织方结果一一对应，总计 60。 |
|  | `P-TASK-06` | 0.5 | 失败过滤 | 与评委现场提供的坏记录数一致，原因与错误码对应。 |
|  | `P-TASK-10` | 0.5 | 重试幂等 | 仅一个有效新任务，旧记录保留（不重复并发、不覆盖历史）。 |
|  | `P-TASK-11` | 0.5 | 中断恢复 | 显示恢复状态并续跑，已完成记录不丢。 |
|  | `P-TASK-07` | 0.5 | 证据定位 | 展示正确材料与区域（bbox 高亮叠加），无错页。 |
|  | `P-TASK-08` | 0.5 | 规则原文追溯 | 显示指定版本和原文片段。 |
|  | `P-TASK-12` | 0.5 | 结果导出 | 导出文件行数、ID、版本、指标与后台完全一致。 |
|  | `P-TASK-09` | 0.5 | 结果对比 | 新增错误 / 修复 / 未变化数量与标准比较器一致。 |
|  | `P-TASK-13` | 0.5 | 候选激活 | 激活后新推理真实绑定候选版本。 |
|  | `P-TASK-14` | 0.5 | 版本回滚 | 回到指定基线版本和 hash（活动指针与运行产物同步恢复）。 |
|  | `P-TASK-15` | 0.5 | 插件配置 | 禁用插件调用次数为 0，其他健康插件仍有完整报告。 |
|  | `P-TASK-16` | 0.5 | 界面重启持久化 | 服务/界面重启后，**四类核心对象**（规则、构建任务、版本指针、插件/报告）可恢复且 **ID 不变**。 |

### 3. 4 项双评审体验（`P-UX-01 ~ P-UX-04`，每项 1.75 分，共 7 分，两位评委独立打 0/0.5/1 取均值）

| 体验项 ID | 分值 | 考核维度 | 官方固定观察清单（全部满足才拿满分 1.0） |
| --- | --- | --- | --- |
| `P-UX-01` | 1.75 | 任务可发现性 | 5 项固定入口一眼可找到：① `P-TASK-01` 导入全部规则、② `P-TASK-04` 单条真实构建、③ `P-TASK-07` 证据定位、④ `P-TASK-13` 候选激活、⑤ `P-TASK-14` 版本回滚。 |
| `P-UX-02` | 1.75 | 结果可解释性 | 同一指定审核结果详情中，5 项信息缺一不可：① 指定规则 ID/版本、② 所用规则原文、③ 结论与具体理由、④ 材料/源页及可用区域定位、⑤ 执行产物版本/哈希。 |
| `P-UX-03` | 1.75 | 异常操作反馈 | 3 个固定异常场景（① 坏规则导入、② 构建失败、③ 评估插件失败），每项必须清楚显示 **失败对象 + 原因 + 可继续的操作**。 |
| `P-UX-04` | 1.75 | 阅读与一致性 | 5 种固定关键视图/状态无障碍操作：① 规则管理、② 构建状态、③ 审核证据、④ 版本比较、⑤ 插件配置（可同页标签切换或独立页，重点是布局一致、信息无遮挡无错乱）。 |

## 二、现状盘点：基于已落地的 5 大核心 CLI 底座，还差什么？

### 1. 我们现在已经有什么？

- **`build`**：已完成 62 条规则编译、增量重建、60 条建设台账与 `VersionRegistry`（支持父版本血缘、激活与回滚）；
- **`infer`（v6）**：公开集 64 例 `Q=0.8721`、`error=0`、`applicability=100%`，可产出结构化审核结论、`FactGraph`、`.trace.jsonl` 及材料/页码/bbox 证据引用；
- **`annotate`**：42 目标视觉定位与遮挡检测已落地；
- **`evaluate`**：已完成插件化隔离执行框架（含插件禁用、崩溃/超时隔离与 `version_compare` 标准比较器）；
- **`iterate`**：已完成安全反馈迭代、零退化熔断与双份合规留痕设计。

### 2. 离 15 分满分目前还差哪 6 块精准缺口？

| 缺口编号 | 维度 | 目前现状 | 距离 15 分满分还差什么（待补缺口） |
| --- | --- | --- | --- |
| 缺口 1 | 统一持久化状态库与 ID 稳定性 | 5 大 CLI 各自读写散落文件，无统一后端状态存储 | 缺少持久化数据库（SQLite）统一托管**四类核心对象**（规则记录、构建/推理任务、版本与活动指针、插件配置与评测报告），确保服务重启后 100% 恢复且 **ID 不变**（`P-TASK-16`）。 |
| 缺口 2 | 规则导入解析、幂等去重与坏记录行号定位 | `build` 仅面向规整本地规则包 | 缺少面向评委现场导入（JSON/CSV/Markdown/混合包）的导入服务：需支持 60 条规则幂等去重（`P-TASK-01/02`）、精确捕获损坏行号/字段并隔离合法记录（`P-TASK-03`、`P-UX-03` 场景 1）。 |
| 缺口 3 | 真实后台构建调度、失败过滤、幂等重试与中断恢复 | 仅有同步命令行 `build`，无 Web 任务队列与进程追踪 | 缺少真实子进程任务调度器：将任务 ID 绑定真实构建进程与产物（`P-TASK-04`），精确汇总 60 条批量状态与按错误码过滤失败项（`P-TASK-05/06`），支持重试幂等保留旧记录（`P-TASK-10`）以及中断后自动标记恢复状态并续跑未完成项（`P-TASK-11`、`P-UX-03` 场景 2）。 |
| 缺口 4 | 证据多页 bbox 叠加画布、原文同屏追溯与一致导出 | `infer` v6 已输出 JSON 坐标与引用，但无可视化展示与导出接口 | 缺少将原图/源页与 bbox 精确叠加高亮、且在同屏内完整呈现 `P-UX-02` 全部 5 要素的证据工作台，以及与后台指标 100% 对齐的 CSV/JSONL 结果导出（`P-TASK-07/08/12`）。 |
| 缺口 5 | 版本对比、真实激活/回滚与插件控制面 | `evaluate` 比较器与 `VersionRegistry` 仅限 CLI | 缺少在界面直连 `version_compare` 展示新增错误/修复/未变化数量（`P-TASK-09`）、真实切换活动版本指针并让新推理立刻绑定候选/回滚基线 hash（`P-TASK-13/14`）、以及动态启停插件并清楚反馈插件崩溃/超时原因与后续操作（`P-TASK-15`、`P-UX-03` 场景 3）。 |
| 缺口 6 | 面向双评委的 5 视图统一工作台与一键启动包装 | 尚无前后端 Web 应用与评委运行入口 | 缺少信息架构清晰的前端工作台：首屏直达 `P-UX-01` 5 大核心入口、顶部/侧边统一导航覆盖 `P-UX-04` 5 大视图、3 类异常全部带"失败对象 + 原因 + 下一步操作按钮"，以及一键启动脚本与评委操作说明。 |

## 三、核心解决思路与业务模块划分

### 1. 核心解决思路：极简零踩坑架构 + 5 条工程铁律

- **极简零编译依赖技术栈（单进程一键启动）**：
    - **后端**：Python **FastAPI + Uvicorn + SQLite（WAL 模式）**，与现有 5 大 CLI 共享同一 Python 环境，零外部数据库部署，执行 `python app.py serve --port 8000` 即可直接打开。
    - **前端**：FastAPI 直接托管原生 HTML5 + CSS + 模块化 JS（零 `npm build`、完全离线可用），使用 **HTML5 Canvas** 做高精度证据框（bbox）绘制与源页切换。
- **"薄前端 + 厚后端 + 真进程"原则（杜绝静态假页面）**：网页上触发的构建、推理、对比、评测任务全部由后端真实拉起既有 CLI 子进程（记录真实 `pid`、日志、产物目录与 `artifact_sha256`），状态全部从 SQLite 实时读取。
- **SQLite 统一托管"四类核心对象" + 重启自愈（直击 `P-TASK-16` 与 `P-TASK-11`）**：在本地 `state/o2_console.db` 持久化托管规则库、任务与子项、版本与 `active_pointer`、插件配置与评估报告；服务启动钩子自动扫描上次异常退出遗留的 `running` 任务并标为 `interrupted_recoverable`，支持一键续跑且已完成子项零丢失。
- **"5 入口首屏直达 + 5 视图同框切换 + 3 异常自带退路"（直击 `P-UX-01 ~ P-UX-04` 7 分满分）**：顶部常驻露出 `P-UX-01` 5 大入口与 `P-UX-04` 5 大视图；审核证据固定三栏呈现 `P-UX-02` 5 要素；3 类异常统一渲染 `ActionableErrorCard`。
- **严守底座复用与标签隔离**：新推理一律调用 **`infer` v6** 并自动读取 `active_pointer`；版本对比一律调用 **`evaluate` 的 `version_compare`**；插件禁用透传给独立隔离的 `evaluate` 进程，绝不向 `build`/`infer`/`iterate` 泄漏 `references`。

### 2. 业务模块划分（6 大高内聚模块，精准闭合 6 块缺口与 20 个得分点）

| 模块编号 | 模块名称 | 对应缺口 | 覆盖得分点 | 核心职责 |
| --- | --- | --- | --- | --- |
| PM1 | 持久化状态库与重启自愈层 (`StateStore`) | 缺口 1 | `P-TASK-16`, `P-TASK-11` | SQLite 托管四类核心对象（规则、任务、版本指针、插件/报告），保证重启后完整恢复且 ID 不变；启动时自动标记中断任务为可恢复状态。 |
| PM2 | 规则导入解析与坏行隔离服务 (`RuleImportService`) | 缺口 2 | `P-TASK-01~03`, `P-UX-03` | 导入全部 60 条规则（含基础规则共存）；按 `(rule_id, rule_version)` 幂等去重；逐行校验坏记录并精确报出行号、失败对象与原因，同时保证合法记录正常入库可用。 |
| PM3 | 真实构建调度、幂等重试与续跑引擎 (`BuildJobScheduler`) | 缺口 3 | `P-TASK-04~06, 10, 11`, `P-UX-03` | 真实拉起 `build` 子进程并绑定 `job_id ↔ pid ↔ 产物`；精准统计 60 条批量状态与按错误码过滤失败项；实现幂等重试（保留旧记录、仅 1 个有效新任务）与中断续跑。 |
| PM4 | 审核证据定位、原文追溯与一致导出服务 (`EvidenceInspectorService`) | 缺口 4 | `P-TASK-07, 08, 12`, `P-UX-02` | 提供原图/源页流式访问、精确 bbox 坐标与指定版本规则原文片段检索；导出 CSV/JSONL 结果，保证行数、ID、版本、指标与后台 100% 一致。 |
| PM5 | 版本比较、真实激活/回滚与插件控制面 (`VersionAndPluginService`) | 缺口 5 | `P-TASK-09, 13, 14, 15`, `P-UX-03` | 调隔离 `evaluate` 执行 `version_compare`；切换活动版本指针实现真实候选激活与基线/hash 回滚；管理插件禁用开关（禁用零调用）并输出结构化插件异常反馈。 |
| PM6 | 5 视图统一工作台前端与一键启动器 (`WebConsoleUI`) | 缺口 6 | `P-UX-01~04` 全覆盖 | 零编译依赖原生 HTML/CSS/JS 单页工作台（FastAPI 托管）：5 大入口直达、5 大视图切换、Canvas 证据画框、3 类异常处置卡、以及评委本地一键启动入口。 |

## 四、四层拓扑推荐顺序与第 0 层数据规范

**编码原则**：严格按 **L0 → L1 → L2 → L3** 自底向上构建与测试；数据库采用 Python 标准库内置 **SQLite（WAL 模式）**，自动在本地目录创建 `state/o2_console.db`，**零外部数据库依赖、零额外安装部署**；全程严守 `references` 标签隔离红线。

### 1. 四层拓扑推荐顺序（DAG 依赖图）

```
L0（持久化表结构、API 数据托盘与统一异常卡底座）: ui/schemas.py + ui/state_store.py (PM1)
   ├── SQLite 四类持久化表: rules(+import_errors) / jobs(+job_items) / versions(+system_state) / plugins(+eval_reports)
   └── 核心托盘: RuleImportResponse / EvidenceDetailPayload / VersionComparePayload / ActionableErrorCard
         │
         ▼
L1（规则导入与真实后台构建调度层）: ui/rule_import_service.py (PM2) + ui/build_scheduler.py (PM3)
   ├── rule_import_service.py : 60 条幂等导入、损坏行号/字段精准定位与隔离
   └── build_scheduler.py     : 真实 build 子进程调度、60 条状态统计、失败过滤、幂等重试与中断续跑
         │
         ▼
L2（证据可视化、版本控制与插件隔离层）: ui/evidence_service.py (PM4) + ui/version_plugin_service.py (PM5)
   ├── evidence_service.py       : 原图/源页流、bbox 映射、原文追溯与后台一致 CSV/JSONL 导出
   └── version_plugin_service.py : 隔离调 evaluate(version_compare)、真实激活/回滚、插件开关控制
         │
         ▼
L3（FastAPI 路由、5 视图静态工作台与一键启动入口）: ui/api_server.py + ui/static/ (PM6) + app.py serve
   ├── api_server.py : REST API + 静态资源托管 + 启动自愈钩子（恢复中断任务与四类对象）
   └── ui/static/    : index.html + app.js + styles.css（5 入口直达 + 5 视图 + Canvas bbox 叠加 + 3 类异常卡）
```
### [smart-chip]2. 第 0 层 SQLite 四类核心持久化表规范（`ui/state_store.py`，直击 `P-TASK-16`）

#### 对象类 1：规则库（`rules` & `rule_import_errors`）

| 表名 | 核心字段 | 约束与对应验收点 |
| --- | --- | --- |
| `rules` | `rule_uid` (PK, `rule_id@rule_version`), `rule_id`, `rule_version`, `title`, `rule_group` (`base`|`advanced`), `source_path`, `source_sha256`, `raw_text`, `status` (`active`|`inactive`), `import_batch_id`, `updated_at` | `rule_uid` 唯一主键天然保障重复导入仍为 60 条唯一活动记录（`P-TASK-01/02`）且重启 ID 不变（`P-TASK-16`）。 |
| `rule_import_errors` | `error_id` (PK), `batch_id`, `source_file`, `line_no`, `record_ref`, `error_code`, `reason`, `created_at` | 精确记录坏规则行号与原因，不影响合法规则入库（`P-TASK-03`、`P-UX-03` 场景 1）。 |

#### 对象类 2：构建/推理任务与子项台账（`jobs` & `job_items`）

| 表名 | 核心字段 | 约束与对应验收点 |
| --- | --- | --- |
| `jobs` | `job_id` (PK), `job_type` (`build_single`|`build_batch`|`infer_run`|`eval_run`), `status` (`queued`|`running`|`completed`|`partial_failed`|`failed`|`interrupted_recoverable`), `pid`, `target_version_id`, `artifact_dir`, `artifact_sha256`, `log_path`, `parent_job_id`, `total_count`, `completed_count`, `failed_count`, `created_at`, `updated_at` | `pid` 与 `artifact_dir` 绑定真实构建进程（`P-TASK-04`）；`parent_job_id` 保留重试历史（`P-TASK-10`）；重启时未结束 `running` 自动转 `interrupted_recoverable`（`P-TASK-11`）。 |
| `job_items` | `item_id` (PK), `job_id` (FK), `rule_id`, `rule_version`, `status` (`pending`|`running`|`built`|`failed`|`skipped_reused`), `error_code`, `error_reason`, `artifact_path`, `updated_at` | 精确汇总 60 条各状态数量（`P-TASK-05`）、按 `error_code` 过滤失败项（`P-TASK-06`）、续跑跳过已 `built` 项（`P-TASK-11`）。 |

#### 对象类 3：版本注册表与唯一活动指针（`versions` & `system_state`）

| 表名 | 核心字段 | 约束与对应验收点 |
| --- | --- | --- |
| `versions` | `version_id` (PK), `version_label`, `artifact_dir`, `artifact_sha256`, `parent_artifact_sha256`, `source_type` (`build`|`iterate`), `is_active` (0/1), `created_at` | 与底层 `VersionRegistry` 强同步，记录完整基线/候选血缘与 64 位 hash。 |
| `system_state` | `state_key` (PK, 如 `"active_version_id"`), `state_value`, `updated_at` | 单一事实源控制当前活动版本：激活（`P-TASK-13`）与回滚（`P-TASK-14`）后，新发起的 `infer` v6 自动读取此处绑定目录。 |

#### 对象类 4：插件配置与评估报告（`plugins` & `eval_reports`）

| 表名 | 核心字段 | 约束与对应验收点 |
| --- | --- | --- |
| `plugins` | `plugin_id` (PK), `version`, `schema_version`, `enabled` (0/1), `entry_path`, `timeout_sec`, `updated_at` | 禁用状态 `enabled=0` 持久落盘并透传隔离 `evaluate` 进程，确保禁用插件调用数为 0（`P-TASK-15`）。 |
| `eval_reports` | `report_id` (PK), `report_type` (`eval_single`|`version_compare`), `base_version_id`, `candidate_version_id`, `summary_json`, `report_path`, `created_at` | 保存 `version_compare` 指标及各插件执行状态/崩溃超时明细（`P-TASK-09`、`P-TASK-16`、`P-UX-03` 场景 3）。 |

### 3. 第 0 层核心前后端数据托盘与统一异常卡（`ui/schemas.py`）

#### 托盘 1：`EvidenceDetailPayload`（1:1 锁死 `P-UX-02` 全部 5 要素）

| 字段名 | 类型 | 对应的 P-UX-02 必查要素 |
| --- | --- | --- |
| `audit_unit_id` |  | 审核单元唯一标识 |
| `rule_id` / `rule_version` |  | 要素 1：指定规则 ID 与版本 |
| `rule_spec_excerpt` |  | 要素 2：所用规则原文片段（支持定位对应版本全文） |
| `label` / `applicable` / `reason_code` / `reason_text` |  | 要素 3：审核结论与具体理由 |
| `evidences` |  | 要素 4：每项含 `material_id`、`source_page`、`image_url`、`bbox_xyxy`、`image_width`、`image_height`、`fact_text`（防错页、精准画框） |
| `artifact_version` / `artifact_sha256` |  | 要素 5：执行产物版本与 64 位防伪哈希 |

#### 托盘 2：`VersionComparePayload`（对齐 `P-TASK-09`）

- 字段：`report_id`、`base_version_id`、`base_sha256`、`candidate_version_id`、`candidate_sha256`、`fixed_count`（修复数）、`new_error_count`（新增错误数）、`unchanged_count`（未变化数）、`diff_items[]`（直接透传 `evaluate` 标准比较器结果，前端绝不二次重算）。

#### 托盘 3：`ActionableErrorCard`（统一异常处置卡，1:1 锁死 `P-UX-03` 全部 3 类异常）

| 字段名 | 类型 | 必填说明 |
| --- | --- | --- |
| `scene` |  | 对应官方 3 个固定异常场景。 |
| `failed_target` |  | **失败对象**：如 `"rules_upload.csv 第 17 行 (R017)"`、`"规则 R042@1.0 构建子任务"`、`"插件 evidence_checker@1.0"`。 |
| `error_code` |  | 规范错误码（如 `IMPORT_MALFORMED_ROW`、`BUILD_COMPILE_ERROR`、`PLUGIN_TIMEOUT` / `PLUGIN_CRASH`）。 |
| `reason` |  | 清晰可读的失败原因描述。 |
| `next_actions` |  | **可继续的操作**：① 坏规则导入 → 查看已成功导入的 60 条合法规则 / 下载错误行明细并重导；② 构建失败 → 单条幂等重试该规则 / 仅过滤查看全部失败项；③ 评估插件失败 → 查看其余健康插件完整报告 / 禁用该故障插件并重新评测。 |

## 五、L1 → L2 → L3 模块级、函数级与 API / 5 视图交互精确设计

### 1. L0 持久化底座核心函数（`ui/state_store.py`，PM1）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `init_db_and_recover_interrupted(db_path: Path) -> dict` | 开启 SQLite `WAL` 模式并幂等建表（绝不清空旧数据、绝不重排 ID）；扫描 `jobs.status == "running"` 且操作系统 `pid` 已不存在的记录，自动置为 `"interrupted_recoverable"`，同时将其下 `job_items.status == "running"` 回置为 `"pending"`（已 `"built"` 子项 100% 保留），直击 `P-TASK-11` 与 `P-TASK-16`。 |
| `upsert_rules_idempotent(rules: list[dict], batch_id: str) -> tuple[int, int]` | 按确定性主键 `rule_uid = f"{rule_id}@{rule_version}"` 执行 `INSERT ... ON CONFLICT(rule_uid) DO UPDATE`，返回 `(processed_count, unique_active_count)`，确保重复导入仍为 60 条唯一活动记录（`P-TASK-02`）。 |
| `get\_active\_version() -> dict | None`/`set\_active\_version(version\_id: str) -> dict` |

### 2. L1 层：规则导入与真实后台构建调度层

#### 模块 PM2：`ui/rule_import_service.py`（规则导入解析与坏行隔离服务）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `import\_rules\_from\_source(source\_path\_or\_bytes: Path | bytes, filename: str, store: StateStore) -> RuleImportResponse` |
| `list\_rules(store: StateStore, group: str | None = None, search: str |
| `get_rule_text(store: StateStore, rule_id: str, rule_version: str) -> dict` | 按精确版本返回规则原文与 `source_sha256`（支撑 `P-TASK-08` 与 `P-UX-02` 要素 2）。 |

#### 模块 PM3：`ui/build_scheduler.py`（真实构建调度、幂等重试与续跑引擎）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `start_single_rule_build(rule_id: str, rule_version: str, out_root: Path, store: StateStore) -> dict` | 使用 `subprocess.Popen` 拉起真实 `build` CLI 进程，立即将 `job_id`、真实 `pid`、`artifact_dir`、`log_path` 持久化写入 SQLite；后台监听线程等待退出后校验 `artifact_hash.path_digest`，成功则登记至 `versions`，失败则写明 `error_code`、`error_reason` 与 `ActionableErrorCard(scene="build_failure")`（`P-TASK-04`、`P-UX-03` 场景 2）。 |
| `start_batch_build(rule_uids: list[str], out_root: Path, store: StateStore) -> dict` | 创建批量 `job` 及 60 条 `job_items`，逐条驱动真实增量 `build` 并实时落盘每条状态（`built`/`failed`/`skipped_reused`）与错误码，确保各状态之和严格等于 60（`P-TASK-05`）。 |
| `retry_failed_job_idempotent(job_id: str, store: StateStore) -> dict` | 在 SQLite 事务锁内检查：若已存在 `parent_job_id == job_id` 且状态为 `queued`/`running` 的活动子任务，直接返回该任务；否则保留旧记录不动，仅创建 1 个绑定 `parent_job_id = job_id` 的新任务并启动（`P-TASK-10`）。 |
| `resume_interrupted_job(job_id: str, store: StateStore) -> dict` | 校验 `job.status == "interrupted_recoverable"`，切换为 `"running"`，跳过所有已 `"built"` 子项，仅续跑 `"pending"` 子项，保证已完成记录 0 丢失（`P-TASK-11`）。 |
| `query\_job\_items(store: StateStore, job\_id: str, status\_filter: str | None = None, error\_code\_filter: str |

### 3. L2 层：证据可视化、版本控制与插件隔离层

#### 模块 PM4：`ui/evidence_service.py`（审核证据定位、原文追溯与一致导出服务）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `run_infer_with_active_version(input_jsonl: Path, out_dir: Path, store: StateStore) -> dict` | 读取 `store.get_active_version()`，真实拉起 **`infer` v6** 进程并显式传入 `--artifact-dir <active_version.artifact_dir>`，将 `infer_run` 结果、所用 `artifact_version` 与 `artifact_sha256` 落盘，确保激活/回滚后新推理真实绑定新版本（`P-TASK-13, 14`）。 |
| `get_evidence_detail(run_id: str, audit_unit_id: str, store: StateStore) -> EvidenceDetailPayload` | 联合 `infer` v6 预测、`.trace.jsonl`、`FactGraph`、对应版本规则原文与 `artifact_manifest.json`，一次性组装 `P-UX-02` 全部 5 要素；精确校验每条证据的 `material_id`、`source_page` 与 `bbox_xyxy` 及原图宽高，确保绝不错页、画框像素对齐（`P-TASK-07, 08`）。 |
| `resolve_safe_image_path(material_id: str, source_page: int, run_id: str) -> Path` | 白名单目录校验（防路径穿越），精确返回对应材料与源页的 PNG/JPEG 图像供前端展示。 |
| `export_results(run_id: str, fmt: Literal["csv", "jsonl"], store: StateStore) -> tuple[Path, dict]` | 直接基于后台持久化的预测结果与指标生成下载文件，严格保证导出行数、`audit_unit_id`、`rule_id`、`rule_version` 与指标数字和后台 100% 一致（`P-TASK-12`）。 |

#### 模块 PM5：`ui/version_plugin_service.py`（版本比较、真实激活/回滚与插件控制面）

| 函数签名 | 职责与硬校验规则 |
| --- | --- |
| `run\_version\_compare(base\_version\_id: str, candidate\_version\_id: str, eval\_input: Path, ref\_path: Path | None, store: StateStore) -> VersionComparePayload` |
| `activate_candidate_version(version_id: str, store: StateStore) -> dict` | 校验候选目录 `artifact_hash.path_digest` 与登记 `artifact_sha256` 一致后，调用 `store.set_active_version(version_id)`，返回新活动版本与 hash（`P-TASK-13`）。 |
| `rollback\_to\_version(target\_version\_id: str, expected\_sha256: str | None, store: StateStore) -> dict` |
| `toggle_plugin_enabled(plugin_id: str, enabled: bool, store: StateStore) -> dict` | 更新 SQLite `plugins.enabled` 并同步写入插件运行配置清单（`P-TASK-15`）。 |
| `run_isolated_evaluation(eval_input: Path, ref_path: Path, store: StateStore) -> dict` | 仅向隔离 `evaluate` 进程传入 `enabled=1` 的插件清单（确保禁用插件调用次数为 0），保存健康插件完整报告，并将任何插件崩溃/超时转换为 `ActionableErrorCard(scene="plugin_failure")`（`P-TASK-15`、`P-UX-03` 场景 3）。 |

### 4. L3 层：FastAPI 路由、5 视图静态工作台与一键启动入口（PM6）

#### A. REST API 核心路由清单（`ui/api_server.py`）

| 路由 | 方法 | 对应后端服务 | 覆盖得分点 |
| --- | --- | --- | --- |
| `/api/bootstrap` |  |  | 重启恢复四类对象、当前活动版本、中断可续跑提示（`P-TASK-16, 11`） |
| `/api/rules/import` |  |  | 导入全部规则、重复幂等、坏行报错与隔离（`P-TASK-01~03`、`P-UX-03`） |
| `/api/rules` & `/api/rules/{rule_id}/{ver}/text` |  |  | 60 条规则查询与指定版本原文追溯（`P-TASK-01, 08`） |
| `/api/builds/single` & `/api/builds/batch` |  |  | 单条真实构建与批量 60 条构建（`P-TASK-04, 05`） |
| `/api/builds/{job_id}/items` |  |  | 60 条状态统计与按错误码失败过滤（`P-TASK-05, 06`） |
| `/api/builds/{job_id}/retry` & `/resume` |  |  | 重试幂等（保留旧记录）与中断续跑（`P-TASK-10, 11`） |
| `/api/infer/run` |  |  | 绑定当前活动版本执行 `infer` v6（`P-TASK-13, 14`） |
| `/api/evidence/{run_id}/{uid}` & `/api/media/...` |  |  | 5 要素详情、安全原图与精确 bbox 定位（`P-TASK-07, 08`、`P-UX-02`） |
| `/api/results/{run\_id}/export?fmt=csv |  |  | `EvidenceInspectorService` |
| `/api/versions` & `/compare` & `/activate` & `/rollback` |  |  | 版本比较、真实候选激活与指定基线/hash 回滚（`P-TASK-09, 13, 14`） |
| `/api/plugins` & `/{id}/toggle` & `/api/evaluate/run` |  |  | 插件启停（禁用零调用）与隔离评测报告（`P-TASK-15`、`P-UX-03`） |

#### B. 5 视图统一工作台前端布局（`ui/static/index.html` + `app.js` + `styles.css`）

- **顶部常驻栏（直击 `P-UX-01` & `P-UX-04`）**：左侧显示当前活动版本徽章（`version_label` + 短 `sha256`）；中间切换 5 大固定视图标签（规则管理、构建状态、审核证据、版本比较、插件配置）；右侧露出 5 大核心快捷入口按钮（导入全部规则、单条真实构建、证据定位、候选激活、版本回滚）。
- **5 大视图关键交互**：
    1. **规则管理**：支持上传/路径导入，醒目显示唯一活动规则 60 条；坏行弹出 `ActionableErrorCard` 列出精确行号与原因，合法 60 条表格仍可直接浏览与点击单条构建。
    1. **构建状态**：显示真实 `job_id` / `pid` / 产物路径，顶部 60 条状态分布条（总计=60）+ 失败/错误码筛选器；单条失败行带幂等重试按钮；检测到中断任务时顶部常驻恢复续跑横幅。
    1. **审核证据**：固定三栏布局（左：样本列表 + 一键导出 CSV/JSONL；中：HTML5 Canvas 原图画布 + 页码切换器 + 高亮 bbox 矩形框；右：`P-UX-02` 5 要素详情卡）。
    1. **版本比较**：一键跑 `version_compare` 展示修复/新增错误/未变化 KPI 卡片与明细表，右侧直接提供激活此候选版本与回滚至指定基线版本按钮。
    1. **插件配置**：列出已注册插件与启用开关，一键运行隔离评测；若插件崩溃或超时，顶部渲染 `ActionableErrorCard` 显示故障插件、错误码/原因与禁用并重跑按钮。

#### C. 本地一键启动入口（`app.py serve`）

- 命令：`python app.py serve --host 127.0.0.1 --port 8000 --state-dir ./state`
- 启动后自动初始化 SQLite、执行中断任务自愈、绑定既有 `BUILD_DIR` 与插件清单，并在终端打印 `http://127.0.0.1:8000` 供评委直接打开。

## 六、Agent 与 100% 确定性代码边界表

**核心原则**：**产品化 Web UI 控制面本身保持 0 个新增大模型 Agent 调用（100% 确定性工程代码）**。所有规则编译、多模态感知与反馈审验全部通过真实调用底层的 `build` / `infer`（v6）/ `annotate` / `iterate` 进程完成。


| 模块 / 环节 | 执行属性 | 技术栈 | 确定性硬保障 |
| --- | --- | --- | --- |
| `ui/state_store.py`（PM1：SQLite WAL 与启动自愈） |  | Python 标准库 `sqlite3` | 原子事务保障四类对象重启 ID 100% 不变；启动自动检测死进程并标记中断任务可续跑。 |
| `ui/rule_import_service.py`（PM2：规则导入与坏行定位） |  | `json` / `csv` / `hashlib` | 按 `rule_id@rule_version` 幂等 Upsert；坏行精确到 1-indexed 行号与错误码，绝不污染合法 60 条。 |
| `ui/build_scheduler.py`（PM3：子进程调度、幂等重试与续跑） |  | `subprocess.Popen` + SQLite 事务锁 | 真实拉起 `build` 进程并绑定 `pid` 与产物目录；事务锁防重复并发重试；续跑严格跳过已 `built` 子项。 |
| `ui/evidence_service.py`（PM4：证据聚合、原图流与导出） |  | `infer` v6 产物读取 + 路径白名单 + CSV/JSONL | 严格透传 `infer` v6 的页码、bbox、规则原文与 `artifact_sha256`；导出与后台数据单一事实源 100% 一致。 |
| `ui/version_plugin_service.py`（PM5：版本对比、激活回滚与插件控制） |  | 隔离 `evaluate` 子进程 + `VersionRegistry` + `artifact_hash.py` | 指标原样透传 `version_compare`；激活/回滚先验 hash 再原子切指针；禁用插件严格不传入执行清单（调用数=0）。 |
| `ui/api_server.py` & `ui/static/`（PM6：路由与 5 视图工作台） |  | FastAPI + Uvicorn + 原生 HTML5/CSS/JS + Canvas | 零编译依赖、离线可用；Canvas 按原图真实宽高比精确缩放绘制 bbox，无错页偏移。 |

## 七、Antigravity 分阶段派工与 20 项满分验收闭环指南

**派工铁律**：严格按 **Wave 1 → Wave 2 → Wave 3 → Wave 4** 分波落地并验收；**严禁在 Web UI 中引入外部数据库或前端构建工具链**，**严禁伪造任务进度或静态假数据**，**严禁将 `references` 路径传入 `build`/`infer`/`iterate`**。

### Wave 1：L0 本地 SQLite 底座 + L1 规则导入与真实构建调度

- **落地文件**：`ui/schemas.py`、`ui/state_store.py`、`ui/rule_import_service.py`、`ui/build_scheduler.py`
- **验收标准**：
    1. 导入全部 60 条规则 → 唯一记录 = 60（`P-TASK-01`）；重复导入一次 → 唯一记录仍 = 60 且无重复活动项（`P-TASK-02`）；
    1. 导入故意混入 2 条格式损坏行的规则文件 → 精确报出 2 个行号与错误码，同时 60 条合法规则照常可见（`P-TASK-03`）；
    1. 触发单条构建 → 返回真实 `job_id`、真实操作系统 `pid` 与磁盘真实产物（`P-TASK-04`）；批量构建状态总和严格等于 60，失败过滤数量与错误码一一对应（`P-TASK-05, 06`）；
    1. 连续两次点击重试同一失败任务 → 旧记录保留且仅生成 1 个有效新任务（`P-TASK-10`）。

### Wave 2：L2 证据可视化后端 + 版本对比/激活/回滚 + 插件隔离控制面

- **落地文件**：`ui/evidence_service.py`、`ui/version_plugin_service.py`
- **验收标准**：
    1. 调用 `get_evidence_detail` 返回完整 `P-UX-02` 5 要素（规则 ID/版本、规则原文片段、结论理由、正确材料/源页与 bbox、执行产物版本/哈希，`P-TASK-07, 08`）；
    1. 导出 CSV 与 JSONL → 行数、ID、版本、指标与后台 100% 一致（`P-TASK-12`）；
    1. 调用 `run_version_compare` → 新增错误/修复/未变化数量与官方/既有 `version_compare` 比较器完全一致（`P-TASK-09`）；
    1. 激活候选版本后发起新推理 → 新推理结果绑定候选版本 hash（`P-TASK-13`）；执行回滚至基线 → 活动指针与后续推理精确回到基线版本和 hash（`P-TASK-14`）；
    1. 禁用某插件后运行隔离评测 → 该插件调用次数 == 0，其他健康插件正常出报告；模拟插件崩溃/超时 → 返回结构化 `ActionableErrorCard`（`P-TASK-15`、`P-UX-03` 场景 3）。

### Wave 3：L3 FastAPI 服务、5 视图零编译前端工作台与一键启动

- **落地文件**：`ui/api_server.py`、`ui/static/index.html`、`ui/static/app.js`、`ui/static/styles.css`、主入口 `app.py` 新增 `serve` 子命令、评委运行说明 `README_RUN.md`
- **验收标准**：
    1. 执行 `python app.py serve --host 127.0.0.1 --port 8000` 一键启动，浏览器打开无报错、断网亦可正常加载样式与脚本；
    1. 首屏顶部一眼可见 `P-UX-01` 全部 5 项入口与 `P-UX-04` 全部 5 大视图；
    1. 审核证据页 Canvas 精确叠加高亮 bbox 且支持多页切换，右侧同屏展示 `P-UX-02` 全部 5 要素；
    1. 坏规则导入、构建失败、评估插件失败 3 类异常均清楚展示 **失败对象 + 原因 + 一键可继续操作按钮**（`P-UX-03`）。

### Wave 4：20 项评委全真演练 + 强杀重启压测（收官验收）

- **必做专项压测**：
    1. **强杀中断续跑压测（`P-TASK-11`）**：启动批量 60 条构建，待跑完约 10 条后直接 `Ctrl+C` / `kill -9` 终止服务；重新执行 `python app.py serve`，确认界面自动显示 `interrupted_recoverable` 恢复状态，点击"续跑"后跳过已完成 10 条继续跑完剩余 50 条，已完成记录零丢失；
    1. **完整重启持久化压测（`P-TASK-16`）**：记录重启前"规则库、构建任务、版本与活动指针、插件配置/评估报告"四类对象的 ID 列表 → 重启服务与刷新浏览器 → 逐一比对确认四类对象 100% 恢复且 **全部 ID 与重启前完全一致**；
    1. **评委运行说明核查（`README_RUN.md`）**：写清 `build` / `infer` / `annotate` / `evaluate` / `iterate` 五大 CLI 入口、Python 依赖安装方式，以及 `python app.py serve` 本地一键启动方式。


