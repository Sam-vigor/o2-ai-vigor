"""Shared calendar date parsing and interval capabilities (cap.date_interval@1.0.0).

Pure deterministic implementation. NEVER uses system date/time (date.today()).
"""

from __future__ import annotations

import datetime
import re
from typing import Any

from engine.capabilities.registry import make_outcome, register_capability
from engine.capabilities.text_model import normalize_text

_FMT_REGEX: dict[str, re.Pattern[str]] = {
    "%Y-%m-%d": re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "%Y%m%d": re.compile(r"^\d{8}$"),
}


def parse_strict_date(date_str: str | None, fmt: str = "%Y-%m-%d") -> datetime.date | None:
    """Strictly parse a real Gregorian calendar date string. Returns None if invalid."""
    if not isinstance(date_str, str):
        return None
    cleaned = normalize_text(date_str)
    if not cleaned:
        return None
    pattern = _FMT_REGEX.get(fmt)
    if pattern is not None and not pattern.match(cleaned):
        return None
    try:
        return datetime.datetime.strptime(cleaned, fmt).date()
    except ValueError:
        return None


@register_capability(
    cap_id="cap.date_interval",
    version="1.0.0",
    category="date",
    description="严格公历日期解析与闭区间/有效期/撤回日边界校验，严禁使用系统当前时间",
    input_schema={
        "target_date": "string (YYYY-MM-DD)",
        "start_date": "string | null",
        "end_date": "string | null",
    },
    params_schema={
        "mode": "optional string (closed_interval | plus_days | withdrawal_boundary)",
        "max_days": "optional integer",
    },
)
def check_date_in_closed_interval(
    target_date: str | None,
    start_date: str | None,
    end_date: str | None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check start_date <= target_date <= end_date (closed interval, inclusive)."""
    cap_ref = "cap.date_interval@1.0.0"

    target = parse_strict_date(target_date)
    if target is None:
        return make_outcome(
            status="ambiguous",
            reason_code="target_date_missing_or_invalid",
            reason=f"审核基准日期缺失或非法: {target_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if start_date is None or not isinstance(start_date, str) or not normalize_text(start_date):
        return make_outcome(
            status="reject",
            reason_code="start_date_missing",
            reason="有效起始日缺失",
            capability_ref=cap_ref,
            evidence=evidence,
        )
    if end_date is None or not isinstance(end_date, str) or not normalize_text(end_date):
        return make_outcome(
            status="reject",
            reason_code="end_date_missing",
            reason="有效截止日缺失",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    start = parse_strict_date(start_date)
    if start is None:
        return make_outcome(
            status="reject",
            reason_code="start_date_invalid",
            reason=f"有效起始日不是合法公历日期: {start_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )
    end = parse_strict_date(end_date)
    if end is None:
        return make_outcome(
            status="reject",
            reason_code="end_date_invalid",
            reason=f"有效截止日不是合法公历日期: {end_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if start > end:
        return make_outcome(
            status="reject",
            reason_code="date_interval_reversed",
            reason=f"有效起始日 {start.isoformat()} 晚于有效截止日 {end.isoformat()}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if start <= target <= end:
        return make_outcome(
            status="pass",
            reason_code="date_in_interval",
            reason=f"基准日期 {target.isoformat()} 位于有效闭区间 [{start.isoformat()}, {end.isoformat()}] 内",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    return make_outcome(
        status="reject",
        reason_code="date_out_of_interval",
        reason=f"基准日期 {target.isoformat()} 超出有效闭区间 [{start.isoformat()}, {end.isoformat()}]",
        capability_ref=cap_ref,
        evidence=evidence,
    )


def check_date_plus_days(
    target_date: str | None,
    base_date: str | None,
    max_days: int,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check base_date <= target_date <= base_date + timedelta(days=max_days)."""
    cap_ref = "cap.date_interval@1.0.0"

    if not isinstance(max_days, int) or isinstance(max_days, bool) or max_days < 0:
        raise ValueError("max_days 必须为非负整数")

    target = parse_strict_date(target_date)
    if target is None:
        return make_outcome(
            status="ambiguous",
            reason_code="target_date_missing_or_invalid",
            reason=f"基准日期缺失或非法: {target_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    base = parse_strict_date(base_date)
    if base is None:
        return make_outcome(
            status="reject",
            reason_code="base_date_missing_or_invalid",
            reason=f"起始参考日期缺失或非法: {base_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    deadline = base + datetime.timedelta(days=max_days)
    if base <= target <= deadline:
        return make_outcome(
            status="pass",
            reason_code="date_within_day_window",
            reason=f"基准日期 {target.isoformat()} 在 [{base.isoformat()}, {deadline.isoformat()}]（+{max_days}天）内",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    return make_outcome(
        status="reject",
        reason_code="date_outside_day_window",
        reason=f"基准日期 {target.isoformat()} 不在 [{base.isoformat()}, {deadline.isoformat()}]（+{max_days}天）内",
        capability_ref=cap_ref,
        evidence=evidence,
    )


def check_withdrawal_boundary(
    review_date: str | None,
    withdrawal_date: str | None,
    issue_date: str | None,
    start_date: str | None,
    end_date: str | None,
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Check certificate withdrawal date boundary and fall back to validity interval."""
    cap_ref = "cap.date_interval@1.0.0"

    review = parse_strict_date(review_date)
    if review is None:
        return make_outcome(
            status="ambiguous",
            reason_code="review_date_missing_or_invalid",
            reason=f"审核基准日期缺失或非法: {review_date!r}",
            capability_ref=cap_ref,
            evidence=evidence,
        )

    if withdrawal_date is not None and isinstance(withdrawal_date, str) and normalize_text(withdrawal_date):
        withdrawal = parse_strict_date(withdrawal_date)
        if withdrawal is None:
            return make_outcome(
                status="reject",
                reason_code="withdrawal_date_invalid",
                reason=f"撤回日期非法: {withdrawal_date!r}",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        issue = parse_strict_date(issue_date) if issue_date else None
        if issue is not None and withdrawal < issue:
            return make_outcome(
                status="ambiguous",
                reason_code="withdrawal_before_issue_date",
                reason=f"撤回日期 {withdrawal.isoformat()} 早于签发日期 {issue.isoformat()}，存在日期逻辑冲突",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        if review >= withdrawal:
            return make_outcome(
                status="reject",
                reason_code="certificate_withdrawn",
                reason=f"审核基准日期 {review.isoformat()} 在撤回日期 {withdrawal.isoformat()} 当天或之后，证明文件已撤回",
                capability_ref=cap_ref,
                evidence=evidence,
            )
        if not (isinstance(start_date, str) and normalize_text(start_date)) and (
            not (isinstance(end_date, str) and normalize_text(end_date))
            or parse_strict_date(end_date) in (issue, withdrawal)
        ):
            return make_outcome(
                status="pass",
                reason_code="withdrawal_boundary_ok",
                reason=f"审核基准日期 {review.isoformat()} 早于撤回日期 {withdrawal.isoformat()} 且撤回日期不早于签发日期",
                capability_ref=cap_ref,
                evidence=evidence,
            )

    return check_date_in_closed_interval(
        target_date=review_date,
        start_date=start_date,
        end_date=end_date,
        evidence=evidence,
    )
