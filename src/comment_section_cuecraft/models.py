"""统一数据模型。

标识主键沿用 `(platform, note_id)`，与姐妹项目 social-listening-pipeline 的
`(platform, video_id)` 保持兼容，便于未来打包进完整版时直接对齐。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

PLATFORMS = ("xiaohongshu", "douyin", "bilibili", "channels")
NOTE_TYPES = ("all", "image", "video")
SORT_BY_OPTIONS = ("latest", "comprehensive")
PUBLISH_TIME_OPTIONS = ("day", "week", "half_year", "anytime")
TRIAGE_STATUSES = ("new", "drafted", "approved", "handed_off", "skipped")
OBSERVATION_ACTIONS = ("reply", "skip")
DELIVERY_STATUSES = ("handed_off", "submitted", "publicly_verified", "shadowbanned", "unknown")


@dataclass(frozen=True)
class KeywordProfile:
    """一个可自定义的搜索分组（垂直领域或人设）。"""

    name: str
    description: str = ""
    platform: str = "xiaohongshu"
    keywords: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    note_type: str = "all"
    sort_by: str = "latest"
    publish_time: str = "week"
    skill_dir: str = ""

    def __post_init__(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"不支持的平台：{self.platform}")
        if self.note_type not in NOTE_TYPES:
            raise ValueError(f"不支持的笔记类型：{self.note_type}")
        if self.sort_by not in SORT_BY_OPTIONS:
            raise ValueError(f"不支持的排序方式：{self.sort_by}")
        if self.publish_time not in PUBLISH_TIME_OPTIONS:
            raise ValueError(f"不支持的时间范围：{self.publish_time}")


@dataclass
class Cue:
    """一条待处理的求助帖（线索）。"""

    platform: str
    note_id: str
    url: str
    profile_name: str
    domain: str = ""
    note_type: str = "image"  # image / video / unknown
    title: str = ""
    body: str = ""
    image_urls: list[str] = field(default_factory=list)
    image_texts: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    author_id: str = ""
    author_name: str = ""
    published_at: int | None = None  # UTC 秒级时间戳
    likes: int | None = None
    comments_count: int | None = None
    triage_status: str = "new"
    source_keyword: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if not self.note_id:
            raise ValueError("note_id不能为空")
        if self.triage_status not in TRIAGE_STATUSES:
            raise ValueError(f"未知状态：{self.triage_status}")


@dataclass
class CueComment:
    """原帖下已有的评论，用于判断问题是否已经被别人答透。"""

    platform: str
    note_id: str
    comment_id: str
    text: str
    likes: int | None = None
    published_at: int | None = None
    author_name: str = ""
    parent_id: str = ""


@dataclass
class Observation:
    """一次人工操作的旁观学习样本（阶段 1 人工手写/跳过，阶段 2 关联草稿校正）。"""

    platform: str
    note_id: str
    profile_name: str
    action: str  # reply / skip
    human_reply: str = ""
    skip_reason: str = ""
    human_note: str = ""
    draft_id: int | None = None
    created_at: int | None = None

    def __post_init__(self) -> None:
        if self.action not in OBSERVATION_ACTIONS:
            raise ValueError(f"未知动作：{self.action}")


@dataclass
class EvidenceSnippet:
    """外部知识库（如 social-listening-pipeline）返回的参考证据。"""

    source: str
    title: str
    url: str
    excerpt: str
    creator: str = ""
    platform: str = ""
    published: str = ""


@dataclass
class SkillPatchProposal:
    """由旁观样本或修改 Diff 提炼出的 Skill 更新草案（须人工确认后落盘）。"""

    profile_name: str
    sample_count: int
    summary: str
    proposed_skill_markdown: str
    references: dict[str, str] = field(default_factory=dict)
