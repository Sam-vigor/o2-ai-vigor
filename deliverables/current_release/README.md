# 当前交付入口

以 `manifest.json` 中 selected_build 与摘要选择规则产物；两份 `../b001_sop_policy/B001@*.json` 从该产物逐字节导出。`baseline_build` 保留原冻结基线，未覆盖。

- `public_predictions.jsonl` / 配套 trace / `public_metrics.json` / 官方校验：c36bb5e 提交的原始 64 条公开运行，64/64，Q=1。保留原源码摘要，不冒充本轮新代码的全量运行。
- `annotations.jsonl` / trace / 标注校验：同轮 3 个公开标注，公开归一化 7/7。
- `targeted_predictions.jsonl` / trace：本轮修复后 UI 实际新跑 3 条，3/3 联合正确，页面服务重启后自动入库。
- `evidence_batch_postfix.json`：新证据插件评估上述 64 条既有预测；完整 64 条诊断，106.25 秒，无超时。默认未启用视觉，12 条确认、51 条未证实、1 条 OCR 不支持；不能把未证实当成确认错误或确认正确。
- `real_relation_check.json`：新插件调用独立视觉角色，实际检查同一图像的正反关系陈述，两项均符合预期。
- `verification.json` / `targeted_tests.txt`：本轮验证范围与结果。

`../dev_predictions.jsonl`、`../eval_reports/`、`../annotations.jsonl` 是历史交付，不能与本清单混合引用。原资源报告保存在 `../history/baseline_dev/resource_report.json`，顶层资源报告现在索引本清单。

更新独立 SOP 和清单：从仓库根运行 `python scripts/sync_current_delivery.py`。先更新明确溯源的验证文件，再运行脚本；脚本不生成或改写模型预测、评分和 trace。

正式比赛总分尚未计算。这里的公开 Q=1 不是正式总分 100。
