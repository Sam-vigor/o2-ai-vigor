# o2-ai-vigor

O2「AI 商品审核官」参赛系统仓库（协议 1.3.1，覆盖 `B001 3.0/3.1` 与 `R001–R060` 全量 62 条规则、五大统一命令入口、隔离评测插件、安全反馈迭代与产品化审核工作台）。

详细命令行与工作台操作指南见 [README_RUN.md](README_RUN.md)。

当前交付以 [current_release 清单](deliverables/current_release/manifest.json) 为准，选用 `repaired_build`。旧 `dev_predictions.jsonl` 等属于封存基线；本次修复及验证范围见 [修复记录](docs/remediation_c36bb5e.md)。本次未重跑 64 条推理，清单保留 c36bb5e 的原始全量证据，并单列本次必要验证。

## 环境要求（依赖锁定）

- **Python 版本**：`>=3.11, <3.13`（推荐 Python 3.11 / 3.12；`rapidocr-onnxruntime==1.4.4` 暂不支持 Python 3.13+）
- 安装依赖：
  ```bash
  python -m venv .venv
  pip install -r requirements.txt
  ```
- 模型配置全部由 `BUILD_DIR/engine/runtime_config.json`（及可选环境变量 `DEEPSEEK_MODEL` / `DEEPSEEK_<ROLE>_MODEL`）驱动，不写死在业务代码中；参考 `.env.example` 配置 `DEEPSEEK_API_KEY`。

## 统一入口（`app.py`）

- `python app.py build --rules <RULES_JSONL> --config <CONFIG_JSON> --out <BUILD_DIR>`
- `python app.py infer --input <INPUT_JSONL> --artifacts <BUILD_DIR> --out <PREDICTIONS_JSONL> [--no-vlm --no-binder]`
- `python app.py annotate --input <TASKS_JSONL> --targets <TARGETS_JSONL> --artifacts <BUILD_DIR> --out <ANNOTATIONS_JSONL>`
- `python app.py evaluate --plugin <PLUGIN_ID|all> --inputs <INPUT_JSONL> --outputs <PREDICTIONS_JSONL> --references <REF_JSONL> --out <OUT>`
- `python app.py iterate --base <BASE_BUILD_DIR> --feedback <FEEDBACK_JSON> --input <REPAIR_JSONL> --out <CANDIDATE_DIR> [--no-llm]`
- `python app.py serve --host 127.0.0.1 --port 8000 --state-dir ./state`（启动产品化 Web 工作台，干净克隆开箱即自带 `deliverables/` 基线与候选版本）

## 仓库目录结构

- `app.py`：统一 CLI 与工作台入口
- `engine/`：12 项确定性原子能力 (`capabilities/`)、官方契约与哈希工具 (`official/`)、统一配置驱动模型解析 (`model_config.py`)
- `builder/`：规则编译、静态校验器、元数据字段字典、增量 DAG、打包封存与版本注册
- `runtime/`：冻结产物加载器、确定性 SOP 执行器、CV/OCR/几何/矩阵视觉工具箱、闭集视觉核验与 SoM 目标标注 (`annotate/`)
- `eval_framework/` & `eval_plugins/`：子进程真只读隔离宿主与三大评测插件（`conclusion_quality`、`evidence_grounding`、`version_compare`）
- `iterate/`：安全反馈门禁、确定性红线与 LLM 复核、局部单规则补丁与零退化熔断
- `ui/`：FastAPI + SQLite WAL + 离线原生前端工作台
- `deliverables/`：**入仓可追溯提交物**（已封存 62 条 `baseline_build/` 含 `artifact_manifest.json` / `traces/` / `runtime_config.json`、`b001_sop_policy/`、`ledger_60.csv`、`dev_predictions.jsonl`、`annotations.jsonl`、`eval_reports/`、`iterate_demo/` 含 `iteration_report.json` 与 `badcases.json`、`resource_report.json`）
- `tests/`：95 项自动化单元与端到端回归测试（干净克隆可直接运行，缺失外部资料包时按需 skip）
