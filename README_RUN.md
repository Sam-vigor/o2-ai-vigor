# O2 AI 商品审核官 (`o2-ai-vigor`) 运行与验收指南

本项目严格遵循 O2 协议 1.3.1，提供统一的 5 大核心命令行入口（`build` / `infer` / `annotate` / `evaluate` / `iterate`）及本地一键启动的产品化 Web 工作台（`serve`）。

---

## 1. 环境准备与依赖安装

建议使用 Python **3.11 – 3.12** 创建虚拟环境（受限于 `rapidocr-onnxruntime==1.4.4` 尚不支持 Python 3.13+）：

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

若需在线调用 DeepSeek 多模态 / 编译模型（如在线重新编译规则、VLM 交叉核验、feedback 审核），请在仓库根目录创建 `.env`（参考 `.env.example`，切勿提交真实密钥）：

```env
DEEPSEEK_API_KEY=your_api_key_here
DEEPSEEK_BASE_URL=https://api.deepseek.com
# 可选：覆盖全局默认模型或按角色配置（build/vlm/binder/annotate/iterate/eval_vlm）
# 文本角色的全局覆盖（不覆盖视觉角色）
# DEEPSEEK_MODEL=deepseek-v4-pro
# 图片核验必须使用支持视觉的模型
# DEEPSEEK_VLM_MODEL=deepseek-flash
```

---

## 2. 一键启动产品化 Web 工作台（`P-TASK-01 ~ P-TASK-16` / `P-UX-01 ~ P-UX-04`）

```powershell
python app.py serve --host 127.0.0.1 --port 8000 --state-dir ./state
```

启动成功后在浏览器打开：`http://127.0.0.1:8000`

### 工作台特性与关键能力
- **零外部编译依赖**：FastAPI + Uvicorn + SQLite WAL（`state/o2_console.db`）+ 原生离线 HTML5/CSS/JS + Canvas。
- **顶部常驻 5 大入口（`P-UX-01`）与 5 大视图（`P-UX-04`）**：
  1. `规则管理`：导入规则包/单文件（JSONL/JSON/CSV/MD），按 `rule_id@rule_version` 幂等去重；单条损坏行精确显示行号与错误码，合法规则隔离保留。
  2. `构建状态`：真实启动后台 `build` 子进程（绑定真实 OS `pid` 与产物目录），支持 60 条状态核对、失败/错误码过滤、幂等重试（保留旧记录）、强杀重启自愈 (`interrupted_recoverable`) 与一键续跑。
  3. `审核证据`：固定三栏工作台。Canvas 按原图真实分辨率高亮叠加 bbox（支持多证据/多页切换）；右侧同屏呈现规则 ID/版本、规则原文与片段、结论理由、材料/源页坐标、产物版本与 64 位 SHA256；支持导出 100% 后台一致的 CSV / JSONL。
  4. `版本比较`：直连隔离 `evaluate`（`version_compare`）计算修复/新增错误/未变化数量；支持校验 SHA256 后真实激活候选版本与回滚至指定基线版本（新推理即时绑定）。
  5. `插件配置`：实时启停评测插件（禁用插件调用数为 0），隔离评测单插件崩溃/超时不拖垮健康插件，顶部弹出包含“失败对象 + 原因 + 一键禁用重跑”的操作卡片。

---

## 3. 五大标准化 CLI 入口（统一经由 `app.py` 调度）

### 3.1 `build`（规则编译与产物封装）
```powershell
python app.py build --rules <RULES_JSONL> --config <CONFIG_JSON> --out <BUILD_DIR> [--prev-build <PREV_BUILD_DIR>] [--max-workers 4] [--max-retries 3] [--activate]
```
> 若从零重建，可将官方 `基础规则B001.jsonl` 与 `进阶规则60条.jsonl` 合并传入 `--rules`，并在 `--config` 中提供 `general` 与 `supplement`。

### 3.2 `infer`（多模态推理与证据链输出）
```powershell
python app.py infer --input <INPUT_JSONL> --artifacts <BUILD_DIR> --out <PREDICTIONS_JSONL> [--max-workers 4] [--no-vlm] [--no-binder]
```
> 离线无密钥冒烟测试可同时传入 `--no-vlm --no-binder`（仅执行确定性 CV/OCR 与规则执行器）；完整多模态推理请保持开启以激活闭集视觉核验与客观事实填槽。

### 3.3 `annotate`（SoM 视觉目标定位标注）
```powershell
python app.py annotate --input <INPUT_JSONL> --targets <TARGETS_JSONL> --artifacts <BUILD_DIR> --out <ANNOTATIONS_JSONL>
```

### 3.4 `evaluate`（隔离评测插件执行）
```powershell
python app.py evaluate --plugin <PLUGIN_ID|all> --inputs <INPUT_JSONL> --outputs <PREDICTIONS_JSONL> --references <REFERENCES_JSONL> --out <REPORT_JSON> [--baseline-outputs <BASE_PRED_JSONL>] [--manifest <MANIFEST_JSON>]
```

### 3.5 `iterate`（安全反馈审核、局部补丁与零退化熔断）
```powershell
python app.py iterate --base <BASE_BUILD_DIR> --feedback <FEEDBACK_JSON> --input <REPAIR_JSONL> --out <CANDIDATE_BUILD_DIR> [--registry <VERSION_REGISTRY_JSON>] [--no-llm]
```

---

## 4. 运行自动化验收与回归测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -v
```

> 说明：干净检出（不含 `runs/` 与外部资料包）时，纯核心/单测可直接全部通过，依赖外部赛题资料或已封存基线的集成测试会按需自动跳过；如需指定自定义路径，可设置环境变量 `O2_DATA_PACK_DIR`、`O2_BASELINE_BUILD_DIR`、`O2_BASE_PREDS_PATH`、`O2_CAND_PREDS_PATH`。
# aef6972 核心修复版

当前维护构建为 `deliverables/repaired_build`。新工作台状态首次启动自动使用它；已有状态请在“版本比较”页激活 `repaired_build (版本绑定与判断修复)`。原 `baseline_build` 保留为历史基线，旧预测不会被标记为新构建结果。

详情与必要验证记录见 [docs/remediation_aef6972.md](docs/remediation_aef6972.md)。CLI 审核请使用 `--artifacts deliverables/repaired_build`。
