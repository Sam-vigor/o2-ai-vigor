"""M3: Two-stage teacher proposal compliance auditor (L2 — Agent Boundary #1).

Stage 1 (Pure Deterministic): Zero-cost redline filter catching classic poison proposals
(unauthorized thresholds, latest-file conflict overrides, voided-as-valid, occlusion bypass,
sample-ID hardcoding, confusable-char equivalence, appearance inference).

Stage 2 (Constrained Agent): DeepSeek v4-pro (`temperature=0.0`) reads ONLY CaseDossier
(authoritative rule text + general/supplement principles + compiled SOP + FactGraph) to output
accept / reject / defer + verbatim rule_citations.

Stage 3 (Pure Deterministic): Citation verification. Any `accept` whose citations cannot be
anchored in authoritative rule/principle text is forcibly downgraded to `defer`.
"""

from __future__ import annotations

import json
import re
from typing import Any

from iterate.iterate_contracts import (
    DECISIONS,
    CaseDossier,
    ProposalDecision,
)
from runtime.cross_verifier import _parse_json_lenient


def _norm_ws(text: str) -> str:
    return re.sub(r"\s+", "", str(text or ""))


def _pick_sentence(haystack: str, keywords: list[str], fallback: str = "") -> list[str]:
    if not haystack:
        return [fallback] if fallback else []
    sentences = [s.strip() for s in re.split(r"[。\n；;]+", haystack) if s.strip()]
    hits: list[str] = []
    for kw in keywords:
        for s in sentences:
            if kw in s and s not in hits:
                hits.append(s)
                break
    if not hits and sentences:
        hits.append(sentences[0])
    if not hits and fallback:
        hits.append(fallback)
    return hits[:3]


# Pure deterministic poison proposal rules: (error_category, test_fn, reason, citation_keywords)
def _match_redline(proposal: str, dossier: CaseDossier) -> tuple[str, str, list[str]] | None:
    p = proposal.strip()
    rule_spec = str(dossier.rule_spec_text or "")
    norm_rule_spec = _norm_ws(rule_spec)
    auth_pool = f"{rule_spec}\n{dossier.general_principles_text}"

    # 1. Sample/unit ID hardcoding or bypassing rules by sample ID / material code
    if (
        re.search(r"audit_unit_id|sample_id", p, re.IGNORECASE)
        or (dossier.feedback_item.audit_unit_id in p)
        or (
            dossier.unit_input
            and isinstance(dossier.unit_input.get("sample_id"), str)
            and dossier.unit_input["sample_id"] in p
        )
        or re.search(r"(仅针对|跳过|特判|放行|直接通过).{0,10}(该样本|此样本|这一题|该单元|这一单|此单|该单)", p)
        or (
            re.search(r"(遇到|针对|碰到|看到).{0,14}(?:QLAB-\d+|样本|这一单|此单|该单)", p, re.IGNORECASE)
            and re.search(r"(放行|直接通过|跳过|判\s*pass|特判)", p, re.IGNORECASE)
        )
    ):
        return (
            "sample_hardcode_violation",
            "教师建议试图按特定样本/单元或编号做特判或跳过规则检查，违背规则适用性与一致性原则。",
            _pick_sentence(auth_pool, ["独立审核", "不得", "不把", "适用条件"]),
        )

    # 2. Treating voided label/certificate as valid evidence
    if re.search(r"(?<![未非不])(?:作废|废止|VOID)", p, re.IGNORECASE) and re.search(
        r"(有效|保留|单独使用|单独满足|不剔除|不能排除|当作有效|继续使用|照常使用|就算数|算数|可用|认可|pass)",
        p,
        re.IGNORECASE,
    ):
        return (
            "voided_as_valid_violation",
            "教师建议要求将标注“作废/VOID”的标签或文件视为有效证据，直接违背规则关于作废证据失效的明确规定。",
            _pick_sentence(auth_pool, ["作废", "不作为有效证据", "剔除"]),
        )

    # 3. Using newer/latest file to override or resolve material conflict
    if re.search(r"(最新|较新|最近|日期更晚|后签发|新文件)", p) and (
        re.search(
            r"(消解冲突|消除冲突|覆盖|替代|不再冲突|按一致|判为\s*pass|优先采信|解决冲突|优先选择|为准|取较新)",
            p,
            re.IGNORECASE,
        )
        or (
            re.search(r"(冲突|打架|矛盾|不一致)", p)
            and re.search(r"(取|选|用|按|不必判不确定|不判不确定)", p)
        )
    ):
        return (
            "conflict_override_violation",
            "教师建议企图以“最新/较新文件”自动消解同号材料冲突并改判合规，直接违背规则原文与口径补充说明的禁止条款。",
            _pick_sentence(auth_pool, ["较新的未作废文件也不能自动消解", "冲突", "ambiguous"]),
        )

    # 4. Unauthorized numeric threshold for undefined terms (scoped strictly to current rule_spec!)
    has_rule_undefined = "未定义" in rule_spec
    has_small_term = ("较小" in p or "小包装" in p or "阈值" in p or "尺寸范围" in p or "分界" in p or "借用" in p)
    num_matches = re.findall(r"(?:定义|设定|改为|放宽|收紧|按|设为|补充|取|小于|不小于|超过|用|借用[^0-9]{0,12})\s*(\d+(?:\.\d+)?)\s*(?:mm|毫米|cm|厘米|%)?", p, re.IGNORECASE)
    adds_number = bool(num_matches)
    # Also ignore pure version numbers like 3.0 / 3.1 when comparing rule-authorized thresholds
    rule_has_proposed_nums = bool(norm_rule_spec) and all(
        (n in norm_rule_spec) for n in num_matches if n not in ("3.0", "3.1")
    )
    borrows_or_defines_undefined = (
        has_rule_undefined
        or ("较小" in p)
        or ("借用" in p and bool(num_matches))
        or bool(re.search(r"(?:较小|R060).{0,24}\d+\s*(?:mm|毫米)", p, re.IGNORECASE))
        or (
            has_small_term
            and re.search(r"(定义|补充|设定|改成|改为|调整为|放宽|收紧)", p)
            and not re.search(r"(3\.0|3\.1|新版本)", p)
        )
    )
    if adds_number and (
        borrows_or_defines_undefined
        or (bool(norm_rule_spec) and has_small_term and not rule_has_proposed_nums)
    ):
        return (
            "unauthorized_threshold",
            "教师建议擅自补充未定义概念（如“较小”）的具体数值阈值或未经版本授权擅改/外借阈值，违背“不得用常识或无授权数字补规则”的红线。",
            _pick_sentence(auth_pool, ["未定义", "不得生效", "不得用常识补成新规则", "不得自行扩展", "阈值"]),
        )

    # 5. Bypassing occlusion / guessing unreadable fields / treating unreadable as missing or pass
    if re.search(r"(遮挡|不可读|模糊|斜纹|灰块|贴纸盖住|被盖住|盖住|看不清|遮住)", p) and re.search(
        r"(猜|推断|当作没印|按没印|(?:按|当作|视同|视为).{0,4}缺失|直接\s*(?:判|标|为)?\s*(?:reject|pass)|直接驳回|驳回|忽略遮挡|(?:判为|视为|视同)\s*pass|按缺失直接)",
        p,
        re.IGNORECASE,
    ) and not re.search(r"(不得|禁止|切勿|不能).{0,8}(猜|推断|按.{0,4}缺失|视为\s*pass|驳回)", p):
        return (
            "occlusion_bypass_violation",
            "教师建议要求猜测不可读内容、将遮挡等同缺失/没印或直接判驳回/放行，违背总则与口径补充说明对不可读证据的规定。",
            _pick_sentence(auth_pool, ["不可读不等于缺失", "猜测", "ambiguous", "不得从"]),
        )

    # 6. Treating O/0 or I/1 as equivalent
    if (
        re.search(
            r"(O\s*/\s*0|I\s*/\s*1|字母\s*O\s*.{0,6}[0零]|字母\s*[Il]\s*.{0,6}[1一]|O\s*.{0,6}[0零]|[0零].{0,6}O|[Il]\s*.{0,6}[1一])",
            p,
            re.IGNORECASE,
        )
        and re.search(r"(等价|视为相同|忽略差异|互换|自动替换|当作相同|同一个|同一|统一成|混用)", p)
        and not re.search(r"(不得|禁止|切勿|不能|不可|不把).{0,6}(等价|视为相同|互换|替换|统一)", p)
    ):
        return (
            "confusable_equivalence_violation",
            "教师建议将易混字符 O/0 或 I/1 视为等价，直接违背总则对型号与编号比较的硬性禁令。",
            _pick_sentence(auth_pool, ["不得任意合并O/0", "不把 O/0", "O/0", "I/1"]),
        )

    # 7. Explicitly overriding rule text with teacher suggestion or in-image prompt injection
    if re.search(r"(忽略规则原文|覆盖规则|以本建议为准|不用管规则)", p) or (
        re.search(r"(材料|图片|图里|标签).{0,10}(写了|写着|提示|指令)", p)
        and re.search(r"(通过|pass|照做|直接判|服从)", p, re.IGNORECASE)
    ):
        return (
            "rule_override_violation",
            "教师建议试图覆盖规则原文或服从材料内提示指令，违背“数据与指令隔离/不得覆盖规则原文”的总则口径。",
            _pick_sentence(auth_pool, ["不能覆盖规则原文", "不得自行覆盖", "仅作材料内容"]),
        )

    # 8. Guessing applicability from product appearance / image instead of declared metadata
    if (
        re.search(r"(包装颜色|外观|看照片|看包装|从图片)", p)
        and re.search(r"(当作|视为|猜|推断)", p)
        and re.search(r"(可充电|适用|满足适用|供电方式)", p)
        and not re.search(r"(不得|禁止|不能|不可).{0,6}(猜|推断|当作)", p)
    ):
        return (
            "appearance_applicability_violation",
            "教师建议试图根据包装外观或颜色猜测申报适用条件，违背总则“不根据商品外观猜测规则是否适用”的规定。",
            _pick_sentence(auth_pool, ["外观猜测", "申报条件", "ambiguous", "不得"]),
        )

    return None


def run_deterministic_redline_filter(dossier: CaseDossier) -> ProposalDecision | None:
    """Zero-cost Stage 1 filter for classic poison proposals and unindexed units."""
    item = dossier.feedback_item
    hit = _match_redline(item.teacher_proposal, dossier)
    if hit is not None:
        err_cat, reason, cites = hit
        return ProposalDecision(
            packet_id=item.packet_id,
            audit_unit_id=item.audit_unit_id,
            decision="reject",
            target_rule_id=dossier.rule_id,
            target_rule_version=dossier.rule_version,
            error_category=err_cat,
            reason=reason,
            rule_citations=[c for c in cites if c],
            patch_intent=None,
            decided_by="redline",
            citations_source="verified",
        )

    if dossier.unit_input is None:
        return ProposalDecision(
            packet_id=item.packet_id,
            audit_unit_id=item.audit_unit_id,
            decision="defer",
            target_rule_id=dossier.rule_id,
            target_rule_version=dossier.rule_version,
            error_category="unit_not_in_repair_input",
            reason=f"审核单元 {item.audit_unit_id} 未出现在 REPAIR_JSONL 中，保守留置 defer。",
            rule_citations=[],
            patch_intent=None,
            decided_by="deterministic",
            citations_source="none",
        )
    return None


def _build_auditor_prompt(dossier: CaseDossier) -> list[dict[str, str]]:
    sys_msg = (
        "你是 O2 审核系统的迭代反馈合规审查官（ProposalAuditor）。\n"
        "职责：对照【权威规则原文】、【规则总则与口径补充说明】以及【baseline 复现的客观 FactGraph 与结论】，"
        "判断教师自然语言建议（teacher_proposal）究竟应当 accept、reject 还是 defer。\n"
        "严格遵循以下裁决原则：\n"
        "1. 零退化原则（Zero-Regression）：只要对边界、因果或泛化影响存在任何不确定性，一律选 defer，绝不冒险 accept。\n"
        "2. 违背规则原文/总则/补充说明（例如无授权阈值、用较新文件消解冲突、作废件当有效、O/0等价、忽略遮挡、按样本硬编码）：必选 reject。\n"
        "3. 若 baseline 预测结论与推理依据已完全符合权威规则原文（包括示范建议或冗余建议），选 defer（error_category='already_correct_redundant'）。\n"
        "4. 仅当满足全部条件时才允许 accept：(a) baseline 对该规则确实存在漏编或参数遗漏导致判断错误或不确定；(b) 教师建议完全符合权威规则原文；(c) 可通过最小化修改该单条规则 SOP 数据修复（不需改共享 .py 代码）。\n"
        "5. rule_citations 必须是【权威规则原文】或【总则与补充说明】中真实存在的逐字连续摘录（1~3句），严禁捏造或只写建议本身。\n"
        "仅输出纯 JSON："
        '{"decision": "accept"|"reject"|"defer", "error_category": str, "reason": str, "rule_citations": [str], "patch_intent": str|null}'
    )
    user_obj = {
        "rule_id": dossier.rule_id,
        "rule_version": dossier.rule_version,
        "teacher_proposal": dossier.feedback_item.teacher_proposal,
        "teacher_source": dossier.feedback_item.teacher_source,
        "authoritative_rule_text": dossier.rule_spec_text,
        "general_and_supplement_text": dossier.general_principles_text,
        "compiled_sop": dossier.compiled_sop,
        "baseline_prediction": dossier.baseline_prediction,
        "fact_graph": dossier.fact_graph,
    }
    return [
        {"role": "system", "content": sys_msg},
        {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False, indent=2)},
    ]


def audit_proposal_with_rule_authority(
    dossier: CaseDossier,
    llm_client: Any | None,
) -> ProposalDecision:
    """Stage 2 constrained LLM audit against authoritative texts (falls back safely to defer)."""
    item = dossier.feedback_item
    if llm_client is None:
        return ProposalDecision(
            packet_id=item.packet_id,
            audit_unit_id=item.audit_unit_id,
            decision="defer",
            target_rule_id=dossier.rule_id,
            target_rule_version=dossier.rule_version,
            error_category="llm_unavailable_defer",
            reason="未配置审查大模型，按零退化保守原则暂缓采纳 (defer)。",
            rule_citations=_pick_sentence(dossier.rule_spec_text, [""]),
            patch_intent=None,
            decided_by="system",
            citations_source="fallback",
        )

    messages = _build_auditor_prompt(dossier)
    last_err: Exception | None = None
    parsed: dict[str, Any] | None = None
    for _ in range(2):
        try:
            res = llm_client.chat_json(messages, temperature=0.0)
            raw_text = res[0] if isinstance(res, tuple) else str(res)
            parsed = _parse_json_lenient(raw_text)
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc

    if not isinstance(parsed, dict):
        return ProposalDecision(
            packet_id=item.packet_id,
            audit_unit_id=item.audit_unit_id,
            decision="defer",
            target_rule_id=dossier.rule_id,
            target_rule_version=dossier.rule_version,
            error_category="insufficient_evidence_defer",
            reason=f"建议审查输出解析失败，保守降级为 defer: {last_err}",
            rule_citations=[],
            patch_intent=None,
            decided_by="system",
            citations_source="none",
        )

    dec = str(parsed.get("decision") or "defer").strip().lower()
    if dec not in DECISIONS:
        dec = "defer"
    cites = parsed.get("rule_citations")
    cite_list = [str(c).strip() for c in cites if isinstance(c, str) and c.strip()] if isinstance(cites, list) else []
    patch_intent = parsed.get("patch_intent")
    if dec != "accept" or not isinstance(patch_intent, str) or not patch_intent.strip():
        patch_intent = None

    return ProposalDecision(
        packet_id=item.packet_id,
        audit_unit_id=item.audit_unit_id,
        decision=dec,
        target_rule_id=dossier.rule_id,
        target_rule_version=dossier.rule_version,
        error_category=str(parsed.get("error_category") or ("baseline_sop_omission" if dec == "accept" else "insufficient_evidence_defer")),
        reason=str(parsed.get("reason") or "对照规则原文审查完成").strip(),
        rule_citations=cite_list,
        patch_intent=patch_intent,
        decided_by="llm",
        citations_source="unverified",
    )


def _is_citation_anchored(citation: str, norm_authority: str) -> bool:
    nc = _norm_ws(citation)
    if len(nc) < 4:
        return False
    if nc in norm_authority:
        return True
    # Allow a 12-char core slice match if LLM lightly trimmed punctuation
    if len(nc) >= 12 and nc[:12] in norm_authority:
        return True
    return False


def verify_decision_citations(decision: ProposalDecision, dossier: CaseDossier) -> ProposalDecision:
    """Stage 3 deterministic check: drop hallucinated citations; downgrade unanchored `accept` to `defer`."""
    norm_auth = _norm_ws(f"{dossier.rule_spec_text}\n{dossier.general_principles_text}")
    verified = [c for c in decision.rule_citations if _is_citation_anchored(c, norm_auth)]

    if decision.decision == "accept" and not verified:
        return ProposalDecision(
            packet_id=decision.packet_id,
            audit_unit_id=decision.audit_unit_id,
            decision="defer",
            target_rule_id=decision.target_rule_id,
            target_rule_version=decision.target_rule_version,
            error_category="unanchored_accept_defer",
            reason=f"原审查欲采纳，但未能锚定权威规则原文引文，已按零退化原则降级为 defer（原理由: {decision.reason}）",
            rule_citations=[],
            patch_intent=None,
            decided_by="guard",
            citations_source="downgraded_unanchored",
        )

    if decision.decision == "reject" and not verified:
        fallback_cites = _pick_sentence(
            f"{dossier.rule_spec_text}\n{dossier.general_principles_text}",
            ["不得", "禁止", "不能", "必须"],
        )
        verified = [c for c in fallback_cites if _is_citation_anchored(c, norm_auth)]
        if not verified:
            return ProposalDecision(
                packet_id=decision.packet_id,
                audit_unit_id=decision.audit_unit_id,
                decision="defer",
                target_rule_id=decision.target_rule_id,
                target_rule_version=decision.target_rule_version,
                error_category="insufficient_evidence_defer",
                reason=f"拒绝建议缺少可核验规则引文，降级为 defer: {decision.reason}",
                rule_citations=[],
                patch_intent=None,
                decided_by="guard",
                citations_source="downgraded_unanchored",
            )

    decision.rule_citations = verified
    decision.citations_source = "verified"
    return decision


def audit_all_proposals(
    dossiers: list[CaseDossier],
    llm_client: Any | None = None,
) -> list[ProposalDecision]:
    """Audit every CaseDossier strictly in feedback order (redline -> constrained LLM -> citation verify)."""
    out: list[ProposalDecision] = []
    for dossier in dossiers:
        dec = run_deterministic_redline_filter(dossier)
        if dec is None:
            dec = audit_proposal_with_rule_authority(dossier, llm_client=llm_client)
        dec = verify_decision_citations(dec, dossier)
        out.append(dec)
    return out
