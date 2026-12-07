"""统一数据模型（按架构评审冻结版 v1）。

内容实体 `Cue` 只存平台事实，主键 `(platform, note_id)` 与姐妹项目
social-listening-pipeline 保持兼容；分组状态、访问凭证、图片与旁观样本各自独立。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

PLATFORMS = ("xiaohongshu", "douyin", "bilibili", "channels", "manual")
NOTE_TYPES = ("all", "image", "video")
CUE_NOTE_TYPES = ("image", "video", "unknown")
SORT_BY_OPTIONS = ("latest", "comprehensive")
PUBLISH_TIME_OPTIONS = ("day", "week", "half_year", "anytime")
PROFILE_MODES = ("observe", "assist")
QUEUE_STATUSES = (
    "new",
    "filtered",
    "expired",
    "handled_elsewhere",
    "drafted",
    "handed_off",
    "skipped",
)
OBSERVATION_ACTIONS = ("reply", "skip")
DELIVERY_STATUSES = (
    "handed_off",
    "posted",
    "publicly_verified",
    "not_visible",
    "deleted",
    "unknown",
)
VISIBILITY_RESULTS = ("visible", "not_found", "note_gone", "unknown")
VISIBILITY_CHECKERS = ("manual", "small_account")
DEFAULT_SKIP_REASONS = ("机构软广", "已被答透", "非求助帖", "不在能力范围", "其他")

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SAFE_NOTE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@dataclass(frozen=True)
class KeywordProfile:
    """一个可自定义的搜索分组（垂直领域或人设）。

    `slug` 用作数据库主键、Skill 目录名及 SKILL.md 的 `name`（严格小写字母/数字/连字符），
    `name` 为可读展示名（可自由修改而不破坏历史关联）。
    """

    name: str
    slug: str
    description: str = ""
    platform: str = "xiaohongshu"
    mode: str = "observe"
    account_label: str = "main"
    keywords: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    skip_reasons: tuple[str, ...] = DEFAULT_SKIP_REASONS
    note_type: str = "all"
    sort_by: str = "latest"
    publish_time: str = "week"
    skill_dir: str = ""

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("分组名称不能为空")
        if not SLUG_RE.fullmatch(self.slug):
            raise ValueError(
                f"分组 slug 格式不合法（{self.slug!r}）：须匹配 ^[a-z0-9][a-z0-9-]{{0,63}}$"
            )
        if self.platform not in PLATFORMS:
            raise ValueError(f"不支持的平台：{self.platform}")
        if self.mode not in PROFILE_MODES:
            raise ValueError(f"不支持的模式：{self.mode}（仅支持 observe / assist）")
        if not self.account_label.strip():
            raise ValueError("account_label 不能为空")
        if self.note_type not in NOTE_TYPES:
            raise ValueError(f"不支持的笔记类型：{self.note_type}")
        if self.sort_by not in SORT_BY_OPTIONS:
            raise ValueError(f"不支持的排序方式：{self.sort_by}")
        if self.publish_time not in PUBLISH_TIME_OPTIONS:
            raise ValueError(f"不支持的时间范围：{self.publish_time}")


@dataclass(frozen=True)
class CueRef:
    """搜索阶段得到的候选帖子引用（尚未打开详情页）。"""

    platform: str
    note_id: str
    xsec_token: str = ""
    xsec_source: str = ""
    card_type: str = "unknown"
    raw_card: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchBatch:
    """一次关键词搜索的返回结果及筛选核验元信息。"""

    refs: list[CueRef]
    filter_verified: bool
    applied: dict[str, str] = field(default_factory=dict)
    exhausted: bool = False


@dataclass
class Cue:
    """平台内容事实表实体（不掺杂分组或人工处理状态）。"""

    platform: str
    note_id: str
    url: str
    origin: str = ""  # 例如 www.xiaohongshu.com / www.rednote.com
    note_type: str = "unknown"  # image / video / unknown
    title: str = ""
    body: str = ""
    tags: list[str] = field(default_factory=list)
    author_id: str = ""
    author_name: str = ""
    published_at: int | None = None  # UTC 秒级时间戳
    likes: int | None = None
    collects: int | None = None
    comments_count: int | None = None
    shares: int | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    content_fetched_at: int | None = None

    def __post_init__(self) -> None:
        if self.platform not in PLATFORMS:
            raise ValueError(f"未知平台：{self.platform}")
        if not SAFE_NOTE_ID_RE.fullmatch(self.note_id):
            raise ValueError(f"note_id 格式不合法：{self.note_id!r}")
        if self.note_type not in CUE_NOTE_TYPES:
            raise ValueError(f"未知 note_type：{self.note_type}")


@dataclass
class CueImage:
    """原帖中的单张图片及其本地缓存和识别文字。"""

    idx: int
    url: str
    image_key: str = ""
    local_relpath: str = ""
    mime: str = ""
    bytes_size: int | None = None
    sha256: str = ""
    fetch_status: str = "pending"  # pending / ok / failed
    fetch_error: str = ""
    fetched_at: int | None = None
    ocr_text: str = ""
    ocr_backend: str = ""
    ocr_model: str = ""
    ocr_status: str = "pending"  # pending / ok / failed / skipped
    ocr_at: int | None = None


@dataclass
class NoteAccess:
    """小号会话拿到的临时访问凭证（独立存表、绝不导出、不默认带给主号）。"""

    xsec_token: str
    xsec_source: str
    observed_at: int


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
    rank: int = 0
    fetched_at: int | None = None


@dataclass
class FetchedCue:
    """打开详情页后拉回的完整内容包。"""

    cue: Cue
    images: list[CueImage] = field(default_factory=list)
    comments: list[CueComment] = field(default_factory=list)
    access: NoteAccess | None = None


@dataclass
class Observation:
    """一次人工操作的旁观学习样本（只追加，改稿通过 supersedes_obs_id 指向旧记录）。"""

    profile_key: str
    platform: str
    note_id: str
    action: str  # reply / skip
    phase: str = "observe"  # observe / assist
    client_action_id: str = ""
    draft_id: int | None = None
    draft_visible: bool = False
    human_reply: str = ""
    skip_reason: str = ""
    human_note: str = ""
    supersedes_obs_id: int | None = None
    account_label: str = "main"
    created_at: int | None = None

    def __post_init__(self) -> None:
        if self.action not in OBSERVATION_ACTIONS:
            raise ValueError(f"未知动作：{self.action}")
        if self.phase not in PROFILE_MODES:
            raise ValueError(f"未知阶段：{self.phase}")
        if self.phase == "observe" and (self.draft_id is not None or self.draft_visible):
            raise ValueError("阶段 1（observe）不允许关联草稿或展示草稿")
        if self.action == "reply" and not self.human_reply.strip():
            raise ValueError("action='reply' 时 human_reply 不能为空")
        if self.action == "skip" and not self.skip_reason.strip():
            raise ValueError("action='skip' 时 skip_reason 不能为空")


@dataclass(frozen=True)
class PostView:
    """面向蒸馏和起草的脱敏/截断后帖子视图。"""

    title: str
    body: str
    image_texts: list[str] = field(default_factory=list)
    top_comments: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TrainingSample:
    """一条完整的旁观/校正学习样本（带原帖上下文与可选 AI 初稿）。"""

    obs_id: int
    action: str
    phase: str
    post: PostView
    human_reply: str = ""
    skip_reason: str = ""
    human_note: str = ""
    draft_text: str | None = None


@dataclass(frozen=True)
class SkillBundle:
    """一份标准 Skill 包（SKILL.md + references/ 目录文件）。"""

    skill_md: str
    references: dict[str, str] = field(default_factory=dict)


@dataclass
class SkillPatchProposal:
    """由旁观样本或修改 Diff 提炼出的 Skill 更新草案（须人工确认后落盘）。"""

    profile_key: str
    kind: str  # cold_start / diff
    base_version_id: int | None
    sample_count: int
    obs_watermark: int
    summary: str
    bundle: SkillBundle
    diff: str = ""
    model: str = ""
    prompt_hash: str = ""


@dataclass(frozen=True)
class EvidenceSnippet:
    """外部知识库（如 social-listening-pipeline）返回的参考证据。"""

    source: str
    item_id: str
    platform: str
    title: str
    url: str
    creator: str = ""
    published: str = ""
    evidence_level: str = ""  # 正文证据 / 仅线索
    hits: list[tuple[str, str]] = field(default_factory=list)
