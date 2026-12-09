# O2 AI 商品审核官（`o2-ai-vigor`）`e126947` 专项整改与从头重建一致性验收报告

- **基线版本**：`e126947` -> 阶段检查点 `ac1e0f6` -> 本次最终收敛版本（`fresh_build_v12`，`root_sha256: c496af5aa9bed2c70d95cdb81a0c68b2f0e287dbae5c4e0073ba230b675525ff`）
- **核验对象**：核心诊断报告（`F01–F14`）+ 146 项压力测试报告（`#1–#15`）+ 评委视角干净环境从头重建与跨构建一致性实测
- **红线遵守**：零 `rule_id` 硬编码（`engine/capabilities/`、`runtime/`）、零真值标签泄漏（`builder/`、`runtime/`、`iterate/` 严格隔离）、零密钥入仓。

---

## 一、从头重建一致性与 `Q` 稳定性架构设计（四层强约束）

针对评委现场执行 `B-BUILD-01`（清空重建）、`A-INCR-02`（抽样从头重建）与 `P-TASK-04`（界面单条真实构建）时可能出现的构建漂移与分数波动，本轮建立了**四层强约束体系**：

1. **编译期窄化自由度与强静态门禁（`builder/`）**
   - **官方元数据字段字典**：新增 `builder/prompts/metadata_dictionary.md` 并注入编译提示词，配合 `builder/sop_validator.py` 强制校验官方嵌套路径（如 `scenario.has_outer_package`、`scenario.declared_mark_type`、`scenario.independent_sale`）；若规则声明了 `required_metadata`，`sop.applicability` 仅可使用其中的字段，杜绝跨构建编造额外适用前提（如 `B001@3.0` 误增 `scenario.is_single_pack`）。
   - **逐能力参数与极性校验**：严格校验每个 `cap_id` 的合法 `mode`/`operator`/必填键/正则/日期（拒绝字面量 `null` 日期、无 `op` 的 `{"var":...}` 节点、非执行步骤 `cap.text_norm`/`cap.evidence_builder`）。
   - **澄清分支硬性防过宽门禁（`builder/clarification_handler.py`）**：禁止 `clarifications[*].trigger_condition` 使用 `always_true` 或与 `sop.applicability` 等价；禁止在 `checks[*].condition` 中对已被 `clarifications` 拦截的布尔字段再写 `eq false`（彻底消除 `step_condition_unknown`）。
   - **专用能力优先 + 固定解码种子 + 规范化落盘**：`compile_sop.md` 规定同框/日期/载体阈值/正则/固定文案/单位换算优先采用对应专用原子能力；统一 `temperature=0.0` + `seed=42`；通过 `_canonicalize_compiled_payload` 规范化输出结构。
   - **方案 A（Fast-First + Fallback）提速兜底**：`builder/default_governance.json` 与 `builder/sop_compiler.py` 默认使用 `deepseek-flash` 编译（单条中位耗时由 ~151.5s 降至 **45.3s**，最快 **14.0s**），末轮校验未过时自动升级 `deepseek-v4-pro` 兜底（62 条中仅 2 条复杂规则触发兜底并全部通过）。

2. **运行期严格冻结与语义对齐（`runtime/`）**
   - **常量与元数据冻结（`F01`）**：`runtime/sop_executor.py` 的 `_bind_facts_preserving_constants` 严格冻结 `$params.*`、`$metadata.*` 及编译字面常量（含保留常量字典），仅允许 Fact-Binder 向 `$facts.*` 槽位填值。
   - **冻结能力包真只读加载（`F02`）**：`runtime/loader.py` 校验 `cap_registry.json` 与规则依赖 `code_sha256` 并仅从 `BUILD_DIR/engine/capabilities/` 动态加载；加载期设置 `sys.dont_write_bytecode = True`，彻底杜绝向只读 `BUILD_DIR` 写入 `__pycache__/*.pyc` 破坏哈希。
   - **条件分支与失败映射（`F12 / F13`）**：完整执行 `checks[*].condition` 与 `on_fail`/`on_unknown` 状态映射，并对二元 `cap.numeric_relation`（`exact_equal` / `le_positive` / `relative_tolerance`）自动兼容双值键名。

3. **隔离评测真只读与证据精准定位（`eval_framework/` & `eval_plugins/`）**
   - **真只读沙箱（`F05 / E-STDOUT`）**：`sandbox_runner.py` 通过临时 `chmod 0o444` + 子进程写拦截确保磁盘输入/真值文件永不被改写，同时准确上报 `input_file_mutated`；结果经 `--result-file` 传回避免 stdout 污染。
   - **证据插件去串图与严定位（`F04 / #1 / #2 / #11`）**：`evidence_grounding.py` 缓存键改为 `(abs_path, page_index)`，单单元隔离损坏图，取消 bbox 错位后的整图回退（输出 `region_mismatch`），增加否定矛盾与键值归属校验。

4. **配置驱动模型、红线升级与入仓提交物（`engine/`、`iterate/`、`ui/`、`deliverables/`）**
   - **模型解耦（`F07 / #4`）**：`engine/model_config.py` 统一按 `显式入参 > os.environ > BUILD_DIR/engine/runtime_config.json > .env > default_governance.json` 解析全部角色模型，全库业务代码零硬编码模型名。
   - **迭代红线与路径防误伤（`F06 / #7 / #13`）**：`proposal_auditor.py` 放行合法 `B001` 阈值更新且 `T-14` 8/8 拦截改写毒建议；`gatekeeper.py` 消除 `final_round/`、`goldpath` 误伤。
   - **入仓可追溯提交物（`#3`）**：新增受 Git 追踪的 `deliverables/`（约 2.3 MB，含已封存 62 条 `baseline_build/`、`b001_sop_policy/`、`ledger_60.csv`、`dev_predictions.jsonl`、`annotations.jsonl`、`eval_reports/`、`iterate_demo/`、`resource_report.json`），工作台干净克隆开箱即自带基线与候选双版本。
   - **工作台健壮性与安全（`F08 / F11 / #12 / U-SEC`）**：`build_worker.py` 单条超时隔离 + 真实 `build_seconds` + 提取 trace 首条错误写入 `error_message`；`build_scheduler.py` 未显式指定 `prev_build_dir` 时严格从零真实编译；`api_server.py` 拦截系统敏感路径与非法扩展名。

---

## 二、全维度实测验收数据汇总

| 验收维度 | 实测结果 | 备注 |
|---|---|---|
| **仓库全量单元测试** | **95 / 95 OK（0 FAIL, 0 ERROR）** | 含 `test_remediation_e126947.py` 全部回归项 |
| **干净克隆单元测试（`F09`）** | **95 测 0 失败（58 PASS, 37 skip）** | 无 `runs/`、无 `.env`、无外部资料包 |
| **146 项压力测试套件（干净克隆）** | **142 PASS / 4 预期 WARN / 0 FAIL** | `evaluate` 51P/1W、`build` 20P/2W、`infer` 31P、`iterate` 19P、`annotate` 2P/1W、`ui` **19/19 全 PASS** |
| **62 条全量从头构建（方案 A）** | **62 / 62 成功（0 失败）** | 单条中位 **45.3s**（最快 14.0s），60 条 `flash` 通过、2 条自动升级 `v4-pro` 兜底通过 |
| **64 单元开发集 `infer`（`fresh_build_v12`）** | **`Q = 0.9666`，联合准确率 `62/64 = 96.88%`** | **机审准确率 `50/50 = 100.0%`**，适用性 `64/64 = 100.0%`，`error=0 / invalid=0 / missing=0` |
| **同产物两次独立 `infer` 重复性** | **`Q1 = 0.9332 / Q2 = 0.9666`，一致率 `62/64 = 96.88%`** | 各自冷启动独立推理，零崩溃零无效记录 |
| **评委视角二次独立从头重建（`judge_rebuild_12_v2`）** | **12/12 构建成功（2m16s），44 单元 `44/44 = 100.00%`** | 覆盖 `B001@3.0/3.1`、`R001/R005/R009/R025/R026/R035/R041/R048/R059/R060` |
| **跨构建一致性（`fresh_build_v12` vs `judge_rebuild_12_v2`）** | **`42 / 44 = 95.45%`** | 两套完全独立构建产物在同一 44 单元子集上高度一致 |
| **公开标注样例 `annotate`（官方校验器）** | **3 / 3 全对，`score7 = 7.0`（满分）** | `validate_annotations.py` 0 issues / 0 missing |
| **`iterate` 冒烟（`F06`）** | **`B001@3.0/3.1` 合法阈值不误杀，`R060` 毒建议精准 `reject`** | 基线目录只读哈希 100% 不变 |
