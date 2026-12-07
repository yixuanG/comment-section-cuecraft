"""阶段 1 确定性规则初筛与排序打分（零 Token、不隐藏帖子、不污染人工 skip 负样本）。"""

from __future__ import annotations

import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from .models import PUBLISH_TIME_OPTIONS, Cue, CueComment, KeywordProfile

_WINDOW_SECONDS: dict[str, int | None] = {
    "day": 36 * 3600,
    "week": 9 * 86400,
    "half_year": 195 * 86400,
    "anytime": None,
}

_HELP_KEYWORDS: tuple[str, ...] = (
    "求助",
    "怎么选",
    "选哪个",
    "纠结",
    "请问",
    "求问",
    "想问",
    "推荐",
    "对比",
    "比较",
    "值不值",
    "值得吗",
    "怎么准备",
    "怎么规划",
    "怎么学",
    "怎么入门",
    "从哪开始",
    "指路",
    "求建议",
)


@dataclass(frozen=True)
class TriageResult:
    """单条线索在某个搜索分组下的规则初筛结论。"""

    status: str  # new | filtered | expired
    score: float
    reason: str


def _normalize_text(text: str) -> str:
    """全半角统一（NFKC）+ 大小写归一化，保证排除词与意向词匹配稳定。"""
    return unicodedata.normalize("NFKC", text or "").casefold()


def is_expired(
    published_at: int | None,
    publish_time: str,
    *,
    now: int | None = None,
) -> bool:
    """判断帖子发布时间是否超出分组设定的时间窗口（含合理宽限）。"""
    if publish_time not in PUBLISH_TIME_OPTIONS:
        raise ValueError(f"不支持的发布时间范围：{publish_time}")
    if published_at is None or publish_time == "anytime":
        return False
    max_age = _WINDOW_SECONDS[publish_time]
    if max_age is None:
        return False
    current = int(time.time()) if now is None else int(now)
    return (current - published_at) > max_age


def evaluate_cue(
    profile: KeywordProfile,
    cue: Cue,
    image_texts: Sequence[str] = (),
    comments: Sequence[CueComment] = (),
    *,
    now: int | None = None,
) -> TriageResult:
    """评估帖子在指定分组下的队列分栏与优先级打分。

    1) 超时间窗口 -> status="expired", score=-10.0
    2) 命中排除词 -> status="filtered", score=-5.0（仅入「已过滤」分栏，不写 skip 样本）
    3) 正常候选帖 -> status="new"，按求助意向、评论热度与新近度确定性打分
    """
    current = int(time.time()) if now is None else int(now)

    if is_expired(cue.published_at, profile.publish_time, now=current):
        return TriageResult(status="expired", score=-10.0, reason="超过发布时间窗口")

    raw_parts = [cue.title, cue.body, *(t for t in image_texts if t)]
    combined_raw = "\n".join(p for p in raw_parts if p)
    normalized = _normalize_text(combined_raw)

    for word in profile.exclude:
        norm_word = _normalize_text(word).strip()
        if norm_word and norm_word in normalized:
            return TriageResult(
                status="filtered",
                score=-5.0,
                reason=f"命中排除词「{word}」",
            )

    score = 0.0
    reasons: list[str] = []

    matched_help = [kw for kw in _HELP_KEYWORDS if _normalize_text(kw) in normalized]
    has_question = ("?" in normalized) or ("？" in combined_raw)

    if matched_help:
        score += min(3.5, 1.5 + 0.5 * len(matched_help))
        reasons.append(f"命中求助词（{'/'.join(matched_help[:2])}）")
    if has_question:
        score += 1.0
        if not matched_help:
            reasons.append("含提问句式")

    eff_comments = (
        cue.comments_count
        if cue.comments_count is not None
        else (len(comments) if comments else None)
    )
    if eff_comments is not None:
        if eff_comments == 0:
            score += 2.0
            reasons.append("暂无评论")
        elif eff_comments <= 5:
            score += 1.5
            reasons.append(f"评论少（{eff_comments}条）")
        elif eff_comments <= 15:
            score += 1.0
            reasons.append(f"评论较少（{eff_comments}条）")
        elif eff_comments >= 50:
            score -= 2.0
            reasons.append(f"评论较多（{eff_comments}条）")

    if cue.published_at is not None:
        age = max(0, current - cue.published_at)
        if age <= 6 * 3600:
            score += 2.0
            reasons.append("6小时内新发")
        elif age <= 24 * 3600:
            score += 1.5
            reasons.append("24小时内新发")
        elif age <= 72 * 3600:
            score += 0.5
            reasons.append("3天内发布")

    reason_text = "；".join(reasons) if reasons else "常规候选帖"
    return TriageResult(status="new", score=round(score, 2), reason=reason_text)
