"""预留扩展契约（按架构评审冻结版 v1）。

五个协议把采集、读图、外部知识源、Skill 蒸馏、阶段 2 草稿解耦：
- `CueSource`：可插拔找帖源（自有小红书 CDP / OpenCLI / 手工导入）。
- `ImageTextReader`：本地已缓存图片的文字提取器（本地 OCR / 视觉模型 / none）。
- `KnowledgeProvider`：给姐妹项目 `social-listening-pipeline` 预留的只读知识接口，
  阶段 1 默认不启用（`NullKnowledgeProvider`），未来完整版优先走 MCP、直连 v4 兜底。
- `SkillDistiller`：把旁观样本或「初稿 vs 终稿」提炼成标准 `SKILL.md` 更新草案。
- `Drafter`：仅在阶段 2（`profile.mode == "assist"` 且已有 applied Skill）实例化。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol

from .models import (
    CueRef,
    EvidenceSnippet,
    FetchedCue,
    KeywordProfile,
    PostView,
    SearchBatch,
    SkillBundle,
    SkillPatchProposal,
    TrainingSample,
)


class CueSource(Protocol):
    """线索（求助帖）采集源接口：只负责平台数据，不感知业务分组状态。"""

    platform: str

    def search(self, profile: KeywordProfile, keyword: str, limit: int) -> SearchBatch:
        """按分组的排序/类型/时间要求搜索。筛选核验不过必须抛出 FilterNotApplied。"""
        ...

    def fetch(self, ref: CueRef, *, comments_top_n: int) -> FetchedCue:
        """打开单条帖子，返回内容事实、图片清单、热评及可选访问凭证。"""
        ...


class ImageTextReader(Protocol):
    """本地缓存图片的文字识别器：输入本地路径列表，返回等长且逐张对齐的文本列表。"""

    name: str

    def read(self, paths: list[Path]) -> list[str]: ...


class KnowledgeProvider(Protocol):
    """外部资料库只读接口（预留给 social-listening-pipeline）。"""

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]: ...

    def topic_brief(
        self,
        query: str,
        *,
        platform: str | None = None,
    ) -> dict[str, Any] | None: ...


class SkillDistiller(Protocol):
    """旁观学习样本 → SKILL.md 草案提炼接口。"""

    def propose(
        self,
        profile: KeywordProfile,
        samples: list[TrainingSample],
        current: SkillBundle | None,
    ) -> SkillPatchProposal: ...


class Drafter(Protocol):
    """阶段 2 起草器（profile.mode == 'assist' 且已有 applied 版本时才实例化）。"""

    def draft(
        self,
        profile: KeywordProfile,
        post: PostView,
        skill: SkillBundle,
        evidence: list[EvidenceSnippet],
    ) -> tuple[str, str]:
        """返回 (draft_text, prompt_hash)。"""
        ...


class NullKnowledgeProvider:
    """阶段 1 默认空实现：不连接外部资料库，完全独立运行。"""

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]:
        return []

    def topic_brief(
        self,
        query: str,
        *,
        platform: str | None = None,
    ) -> dict[str, Any] | None:
        return None
