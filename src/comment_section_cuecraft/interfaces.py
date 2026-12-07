"""预留扩展契约。

三个协议把采集、外部资料库知识引用、以及 Skill 蒸馏解耦：
- `CueSource`：可插拔找帖源（自有小红书 CDP / OpenCLI / 手工链接导入）。
- `KnowledgeProvider`：给姐妹项目 `social-listening-pipeline` 预留的只读知识接口，
  阶段 1 默认不启用（`NullKnowledgeProvider`），未来完整版可直接挂接。
- `SkillDistiller`：把旁观样本或「初稿 vs 终稿」提炼成标准 `SKILL.md` 更新草案。
"""

from __future__ import annotations

from typing import Protocol

from .models import (
    Cue,
    CueComment,
    EvidenceSnippet,
    KeywordProfile,
    Observation,
    SkillPatchProposal,
)


class CueSource(Protocol):
    """线索（求助帖）采集源接口。"""

    platform: str

    def search_refs(self, profile: KeywordProfile, keyword: str, limit: int) -> list[str]: ...

    def fetch_cue(
        self,
        ref: str,
        profile_name: str,
        source_keyword: str = "",
        comments_top_n: int = 20,
    ) -> tuple[Cue, list[CueComment]]: ...


class ImageTextReader(Protocol):
    """首图与配图文字识别接口（视觉模型或本机 OCR）。"""

    def extract_texts(self, image_urls: list[str]) -> list[str]: ...


class KnowledgeProvider(Protocol):
    """外部资料库只读接口（预留给 social-listening-pipeline）。"""

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]: ...


class SkillDistiller(Protocol):
    """旁观学习样本 → SKILL.md 草案提炼接口。"""

    def propose(
        self,
        profile: KeywordProfile,
        observations: list[Observation],
        current_skill_markdown: str = "",
    ) -> SkillPatchProposal: ...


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
