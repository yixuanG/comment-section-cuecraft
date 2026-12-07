"""纯离线 Skill 文本脱敏、格式校验、Diff 计算与受限目录提案存储。

严格零网络、零子进程、零大模型客户端导入，供 MCP 服务与 distill 模块共同复用。
"""

from __future__ import annotations

import contextlib
import difflib
import errno
import hashlib
import os
import re
import sqlite3
import stat
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from . import db
from .config import Config
from .errors import ConflictError, CuecraftError, LLMOutputError
from .models import KeywordProfile, PostView, SkillBundle, SkillPatchProposal

TITLE_BUDGET = 100
BODY_BUDGET = 800
IMAGE_TEXT_BUDGET = 600
TOP_COMMENTS_LIMIT = 5
COMMENT_BUDGET = 100
HUMAN_REPLY_BUDGET = 1000
HUMAN_NOTE_BUDGET = 300
DRAFT_TEXT_BUDGET = 1000

_OMIT_MARKER = "\n[...省略...]\n"
_THINK_RE = re.compile(r"<think>.*?</think>", re.S)
_OUTER_FENCE_RE = re.compile(r"\A```[a-zA-Z0-9_-]*\r?\n(.*?)\r?\n```\Z", re.S)
_BLOCK_HEADER_RE = re.compile(r"^===\s*(SUMMARY|FILE:\s*([^\r\n=]+?))\s*===\s*$", re.M)
_SAFE_REF_PATH_RE = re.compile(r"^references/[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.md$")
_SAFE_REF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.md$")
_SAFE_PROPOSAL_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.md$")
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_NESTED_MAP_LINE_RE = re.compile(r"^[^:\s#][^:#]*:(?:\s+.*|$)")
_MAX_PROPOSAL_BYTES = 4 * 1024 * 1024

# 轻量脱敏：清理裸露的小红书/Rednote 链接与临时会话查询凭证
_XHS_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:xiaohongshu|rednote)\.com/"
    r"(?:explore|discovery/item|search_result|user/profile)/[A-Za-z0-9_-]+"
    r"(?:\?[^\s)>\"'\]）】]*)?"
    r"|(?:https?://)?xhslink\.com/[A-Za-z0-9/_-]+(?:\?[^\s)>\"'\]）】]*)?",
    re.I,
)
_XSEC_PARAM_RE = re.compile(
    r"(?:[?&])?xsec_(?:token|source)\s*[=:]\s*['\"]?[A-Za-z0-9%_\-+/=]+['\"]?",
    re.I,
)


def escape_untrusted(text: str) -> str:
    """将不可信外部文本中的尖括号全部转为全角，彻底防止闭合提示词分隔标签。"""
    return (text or "").replace("<", "＜").replace(">", "＞")


def normalize_newlines(text: str) -> str:
    """统一转换为标准 LF 换行，确保跨平台保存、加载与 SHA256 指纹完全一致。"""
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def truncate_middle(text: str, limit: int) -> str:
    """当文本超过 limit 时从正中间截断，并插入 `\\n[...省略...]\\n`。"""
    s = text or ""
    if limit <= 0:
        return ""
    if len(s) <= limit:
        return s
    if limit <= len(_OMIT_MARKER):
        return s[:limit]
    budget = limit - len(_OMIT_MARKER)
    head_len = (budget + 1) // 2
    tail_len = budget - head_len
    tail = s[-tail_len:] if tail_len > 0 else ""
    return s[:head_len] + _OMIT_MARKER + tail


def sanitize_post_for_prompt(post: PostView) -> PostView:
    """按固定字数预算截断原帖各字段，并把全部 `<`/`>` 转为全角以防提示词边界逃逸。"""
    safe_title = escape_untrusted(truncate_middle(post.title.strip(), TITLE_BUDGET))
    safe_body = escape_untrusted(truncate_middle(post.body.strip(), BODY_BUDGET))

    merged_img = "\n---\n".join(t.strip() for t in post.image_texts if t and t.strip())
    safe_img = (
        [escape_untrusted(truncate_middle(merged_img, IMAGE_TEXT_BUDGET))] if merged_img else []
    )

    safe_comments: list[str] = []
    for c in post.top_comments[:TOP_COMMENTS_LIMIT]:
        stripped = (c or "").strip()
        if stripped:
            safe_comments.append(escape_untrusted(truncate_middle(stripped, COMMENT_BUDGET)))

    return PostView(
        title=safe_title,
        body=safe_body,
        image_texts=safe_img,
        top_comments=safe_comments,
    )


def sanitize_skill_text(text: str) -> str:
    """对蒸馏产出的 Markdown 做轻量脱敏清理（去除裸露原帖链接与 xsec 临时参数）。"""
    cleaned = _XHS_URL_RE.sub("[已脱敏链接]", text or "")
    cleaned = _XSEC_PARAM_RE.sub("[已脱敏参数]", cleaned)
    return cleaned


def _unquote_yaml_scalar(val: str) -> str:
    v = val.strip()
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        inner = v[1:-1]
        return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v[1:-1].replace("''", "'")
    return v


def _is_yaml_non_scalar_line(stripped: str) -> bool:
    """检测缩进续行是否为 YAML 列表项或嵌套键值映射。"""
    if stripped == "-" or stripped.startswith(("- ", "-\t")):
        return True
    return bool(_NESTED_MAP_LINE_RE.match(stripped))


def parse_yaml_frontmatter(skill_md: str) -> dict[str, str]:
    """纯标准库解析并校验 SKILL.md 顶部的 YAML frontmatter。"""
    text = normalize_newlines(skill_md or "").lstrip("\ufeff")
    if not text.startswith("---"):
        raise LLMOutputError("SKILL.md 必须以 YAML frontmatter（`---`）开头")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise LLMOutputError("SKILL.md 首行必须是独立的 `---`")

    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        raise LLMOutputError("SKILL.md 的 YAML frontmatter 缺少闭合 `---`")

    fm_lines = lines[1:end_idx]
    data: dict[str, str] = {}
    i = 0
    while i < len(fm_lines):
        raw_line = fm_lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if raw_line[0].isspace():
            raise LLMOutputError(f"SKILL.md frontmatter 存在缩进错误的顶层行：{raw_line!r}")
        m = _FRONTMATTER_KEY_RE.match(raw_line)
        if not m:
            raise LLMOutputError(f"SKILL.md frontmatter 语法不合法：{raw_line!r}")
        key, rest = m.group(1), m.group(2).strip()
        if key in data:
            raise LLMOutputError(f"SKILL.md frontmatter 存在重复键：{key!r}")
        i += 1

        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            block_lines: list[str] = []
            while i < len(fm_lines):
                nxt = fm_lines[i]
                if not nxt.strip():
                    block_lines.append("")
                    i += 1
                    continue
                if nxt[0].isspace():
                    block_lines.append(nxt.strip())
                    i += 1
                    continue
                break
            joiner = "\n" if rest.startswith("|") else " "
            data[key] = joiner.join(block_lines).strip()
        elif rest == "":
            cont_lines: list[str] = []
            while i < len(fm_lines) and (not fm_lines[i].strip() or fm_lines[i][0].isspace()):
                nxt_stripped = fm_lines[i].strip()
                if nxt_stripped and not nxt_stripped.startswith("#"):
                    if (
                        not cont_lines and nxt_stripped.startswith(("[", "{"))
                    ) or _is_yaml_non_scalar_line(nxt_stripped):
                        raise LLMOutputError(
                            f"SKILL.md frontmatter 字段 {key!r} 不支持列表或嵌套映射："
                            f"{nxt_stripped!r}"
                        )
                    cont_lines.append(nxt_stripped)
                i += 1
            data[key] = " ".join(cont_lines).strip()
        else:
            if rest.startswith(("[", "{")) or rest == "-" or rest.startswith(("- ", "-\t")):
                raise LLMOutputError(
                    f"SKILL.md frontmatter 字段 {key!r} 必须是标量字符串，"
                    f"不支持列表或映射：{rest!r}"
                )
            is_quoted = len(rest) >= 2 and (
                (rest[0] == '"' and rest[-1] == '"') or (rest[0] == "'" and rest[-1] == "'")
            )
            val = _unquote_yaml_scalar(rest)
            extra: list[str] = []
            while i < len(fm_lines) and (not fm_lines[i].strip() or fm_lines[i][0].isspace()):
                nxt_stripped = fm_lines[i].strip()
                if not nxt_stripped or nxt_stripped.startswith("#"):
                    i += 1
                    continue
                if is_quoted or _is_yaml_non_scalar_line(nxt_stripped):
                    raise LLMOutputError(
                        f"SKILL.md frontmatter 字段 {key!r} 存在非标量续行或嵌套结构："
                        f"{nxt_stripped!r}"
                    )
                extra.append(nxt_stripped)
                i += 1
            data[key] = (val + (" " + " ".join(extra) if extra else "")).strip()

    return data


def validate_skill_frontmatter(skill_md: str, *, expected_slug: str) -> dict[str, str]:
    """强制校验 SKILL.md 的 name 严格等于 expected_slug，且 description 非空、<= 1024 字。"""
    fm = parse_yaml_frontmatter(skill_md)
    name = fm.get("name", "").strip()
    if name != expected_slug:
        raise LLMOutputError(
            f"SKILL.md frontmatter 的 name（{name!r}）必须严格等于分组 slug（{expected_slug!r}）"
        )
    desc = fm.get("description", "").strip()
    if not desc:
        raise LLMOutputError("SKILL.md frontmatter 的 description 不能为空")
    if len(desc) > 1024:
        raise LLMOutputError(
            f"SKILL.md frontmatter 的 description 长度（{len(desc)}）超过 1024 字上限"
        )
    return fm


def _validate_allowed_skill_relpath(raw_path: str) -> str:
    rel = raw_path.strip()
    if not rel or "\\" in rel or rel.startswith("/") or ".." in rel.split("/"):
        raise LLMOutputError(f"非法的 Skill 文件路径（检测到越界或绝对路径）：{raw_path!r}")
    if rel == "SKILL.md":
        return "SKILL.md"
    if _SAFE_REF_PATH_RE.fullmatch(rel):
        return rel
    raise LLMOutputError(
        f"不允许的 Skill 文件路径：{raw_path!r}（仅允许 SKILL.md 与 references/<safe_name>.md）"
    )


def _normalize_bundle_ref_key(raw_key: str) -> str:
    key = raw_key.strip()
    if _SAFE_REF_NAME_RE.fullmatch(key):
        return f"references/{key}"
    return _validate_allowed_skill_relpath(key)


def _ensure_trailing_newline(text: str) -> str:
    stripped = normalize_newlines(text).strip()
    return (stripped + "\n") if stripped else ""


def _bundle_file_map(bundle: SkillBundle | None) -> dict[str, str]:
    if bundle is None:
        return {}
    out: dict[str, str] = {"SKILL.md": _ensure_trailing_newline(bundle.skill_md)}
    seen_folded: dict[str, str] = {"skill.md": "SKILL.md"}
    for k, v in sorted(bundle.references.items()):
        rel = _normalize_bundle_ref_key(k)
        if rel == "SKILL.md":
            raise LLMOutputError("references 字典中不能包含 SKILL.md")
        folded = rel.casefold()
        if folded in seen_folded:
            raise LLMOutputError(
                f"references 存在大小写冲突的重复文件名：{seen_folded[folded]} 与 {rel}"
            )
        seen_folded[folded] = rel
        out[rel] = _ensure_trailing_newline(v)
    return out


def parse_skill_blocks(raw_text: str, *, expected_slug: str) -> tuple[str, SkillBundle]:
    """解析 `=== SUMMARY ===` 与 `=== FILE: ... ===` 分隔块格式，校验安全路径并轻量脱敏。"""
    normalized = normalize_newlines(raw_text or "")
    cleaned = _THINK_RE.sub("", normalized).strip()
    m_fence = _OUTER_FENCE_RE.match(cleaned)
    if m_fence and "===" in m_fence.group(1):
        cleaned = m_fence.group(1).strip()

    matches = list(_BLOCK_HEADER_RE.finditer(cleaned))
    if not matches:
        raise LLMOutputError("模型未按 `=== SUMMARY ===` / `=== FILE: SKILL.md ===` 分隔块格式输出")

    summary: str | None = None
    files: dict[str, str] = {}
    seen_folded: dict[str, str] = {}

    for idx, match in enumerate(matches):
        header_kind = match.group(1).strip()
        file_arg = match.group(2)
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        section_body = cleaned[body_start:body_end].strip()

        if header_kind == "SUMMARY":
            if summary is not None:
                raise LLMOutputError("蒸馏输出包含重复的 === SUMMARY === 块")
            summary = " ".join(sanitize_skill_text(section_body).split())
        else:
            assert file_arg is not None
            rel_path = _validate_allowed_skill_relpath(file_arg)
            folded = rel_path.casefold()
            if rel_path in files or folded in seen_folded:
                prev = seen_folded.get(folded, rel_path)
                raise LLMOutputError(
                    f"蒸馏输出包含重复或大小写冲突的文件块：{prev} 与 {rel_path}"
                )
            if not section_body:
                raise LLMOutputError(f"蒸馏文件块内容为空：{rel_path}")
            seen_folded[folded] = rel_path
            files[rel_path] = _ensure_trailing_newline(sanitize_skill_text(section_body))

    if not summary:
        raise LLMOutputError("蒸馏输出缺少非空的 === SUMMARY === 变更摘要")
    if "SKILL.md" not in files:
        raise LLMOutputError("蒸馏输出缺少必填的 === FILE: SKILL.md === 块")

    skill_md = files.pop("SKILL.md")
    validate_skill_frontmatter(skill_md, expected_slug=expected_slug)
    return summary, SkillBundle(skill_md=skill_md, references=dict(sorted(files.items())))


def compute_bundle_diff(current: SkillBundle | None, proposed: SkillBundle) -> str:
    """使用标准库 difflib.unified_diff 在本地计算新旧 SkillBundle 差异。"""
    old_map = _bundle_file_map(current)
    new_map = _bundle_file_map(proposed)
    all_paths = sorted(
        set(old_map) | set(new_map),
        key=lambda p: (0 if p == "SKILL.md" else 1, p),
    )
    chunks: list[str] = []
    for rel in all_paths:
        old_lines = old_map.get(rel, "").splitlines(keepends=True)
        new_lines = new_map.get(rel, "").splitlines(keepends=True)
        if old_lines == new_lines:
            continue
        from_file = "/dev/null" if rel not in old_map else f"a/{rel}"
        to_file = "/dev/null" if rel not in new_map else f"b/{rel}"
        chunks.extend(
            difflib.unified_diff(old_lines, new_lines, fromfile=from_file, tofile=to_file)
        )
    return "".join(chunks)


def bundle_sha256(bundle_or_dir: SkillBundle | Path) -> str:
    """对 SkillBundle 或磁盘目录内全部文件按相对路径排序计算确定性 SHA256。"""
    entries: list[tuple[str, bytes]] = []
    if isinstance(bundle_or_dir, SkillBundle):
        for rel, content in sorted(_bundle_file_map(bundle_or_dir).items()):
            entries.append((rel, content.encode("utf-8")))
    else:
        root = Path(bundle_or_dir)
        if not root.is_dir():
            raise FileNotFoundError(f"Skill 目录不存在：{root}")
        for p in sorted(root.rglob("*")):
            if not p.is_file() or p.name == ".DS_Store":
                continue
            rel = p.relative_to(root).as_posix()
            entries.append((rel, p.read_bytes()))
        entries.sort(key=lambda item: item[0])

    hasher = hashlib.sha256()
    for rel, raw in entries:
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\0")
        hasher.update(str(len(raw)).encode("ascii"))
        hasher.update(b"\0")
        hasher.update(raw)
        hasher.update(b"\0")
    return hasher.hexdigest()


def load_skill_bundle(skill_dir: Path) -> SkillBundle | None:
    """从现役分组目录加载 SkillBundle；尚未落盘时返回 None。"""
    skill_md_path = skill_dir / "SKILL.md"
    if not skill_dir.is_dir() or not skill_md_path.is_file():
        return None
    skill_md = normalize_newlines(skill_md_path.read_text(encoding="utf-8"))
    refs: dict[str, str] = {}
    refs_dir = skill_dir / "references"
    if refs_dir.is_dir():
        for p in sorted(refs_dir.iterdir()):
            if p.is_file() and p.suffix == ".md" and _SAFE_REF_NAME_RE.fullmatch(p.name):
                refs[f"references/{p.name}"] = normalize_newlines(p.read_text(encoding="utf-8"))
    return SkillBundle(skill_md=skill_md, references=refs)


def _timestamp_slug() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _unique_path(parent: Path, stem: str, suffix: str = "") -> Path:
    parent.mkdir(parents=True, exist_ok=True)
    candidate = parent / f"{stem}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = parent / f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def _render_proposal_markdown(proposal: SkillPatchProposal) -> str:
    files = _bundle_file_map(proposal.bundle)
    clean_summary = " ".join(normalize_newlines(proposal.summary).split())
    clean_diff = normalize_newlines(proposal.diff).rstrip() or "（无差异）"
    parts = [
        f"# Skill 蒸馏提案（{proposal.profile_key} | {proposal.kind}）",
        "",
        f"- 样本数：{proposal.sample_count}（obs_watermark={proposal.obs_watermark}）",
        f"- 模型：{proposal.model or 'unknown'}",
        f"- 摘要：{clean_summary}",
        "",
        "## Unified Diff",
        "",
        "```diff",
        clean_diff,
        "```",
        "",
        "## Proposed Files",
        "",
        "=== SUMMARY ===",
        clean_summary,
    ]
    for rel, content in files.items():
        parts.append(f"=== FILE: {rel} ===")
        parts.append(content.rstrip())
    return "\n".join(parts) + "\n"


def _supports_confined_dir_fd() -> bool:
    return hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd


def _ensure_confined_dir_path(
    anchor: Path,
    rel_parts: Sequence[str],
    *,
    create: bool,
) -> Path:
    """无 dir_fd 平台（Windows）的受限目录逐级校验：拒绝任意层级符号链接与路径越界。"""
    if create:
        anchor.mkdir(parents=True, exist_ok=True)
    if anchor.is_symlink():
        raise CuecraftError(f"拒绝通过符号链接目录操作提案存储：{anchor}")
    resolved_anchor = anchor.resolve()
    if not resolved_anchor.is_dir():
        raise CuecraftError("提案根目录不是合法目录")

    cur = resolved_anchor
    for part in rel_parts:
        if not part or "/" in part or "\\" in part or part in (".", ".."):
            raise CuecraftError(f"非法的提案目录段：{part!r}")
        nxt = cur / part
        if nxt.is_symlink():
            raise CuecraftError(f"提案历史子目录 {part!r} 为符号链接，已拒绝访问")
        if create:
            try:
                nxt.mkdir(mode=0o700, exist_ok=True)
            except OSError as e:
                raise CuecraftError(f"无法创建提案子目录 {part!r}：{e}") from e
        if nxt.is_symlink() or not nxt.is_dir():
            raise CuecraftError(f"提案历史子目录 {part!r} 不存在、为符号链接或非目录，已拒绝访问")
        resolved_nxt = nxt.resolve()
        if not resolved_nxt.is_relative_to(resolved_anchor):
            raise CuecraftError(f"提案历史子目录 {part!r} 越出数据目录边界，已拒绝访问")
        cur = resolved_nxt
    return cur


def _open_confined_dir(
    anchor: Path,
    rel_parts: Sequence[str],
    *,
    create: bool,
) -> int:
    """从可信锚点目录逐级以 O_DIRECTORY|O_NOFOLLOW 打开（可选安全建目录），防符号链接逃逸。"""
    dir_flags = (
        getattr(os, "O_RDONLY", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    if create:
        anchor.mkdir(parents=True, exist_ok=True)
    if anchor.is_symlink():
        raise CuecraftError(f"拒绝通过符号链接目录操作提案存储：{anchor}")
    try:
        cur_fd = os.open(anchor.resolve(), dir_flags)
    except OSError as e:
        raise CuecraftError(f"无法安全打开提案根目录：{e}") from e

    if not _supports_confined_dir_fd():
        os.close(cur_fd)
        raise CuecraftError("当前运行环境不支持安全目录描述符操作")

    try:
        st_root = os.fstat(cur_fd)
        if not stat.S_ISDIR(st_root.st_mode):
            raise CuecraftError("提案根目录不是合法目录")
        for part in rel_parts:
            if not part or "/" in part or "\\" in part or part in (".", ".."):
                raise CuecraftError(f"非法的提案目录段：{part!r}")
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                except OSError as e:
                    raise CuecraftError(f"无法创建提案子目录 {part!r}：{e}") from e
            try:
                nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise CuecraftError(
                        f"提案历史子目录 {part!r} 为符号链接或非目录，已拒绝访问"
                    ) from e
                raise CuecraftError(f"无法安全打开提案子目录 {part!r}：{e}") from e
            os.close(cur_fd)
            cur_fd = nxt_fd
            if not stat.S_ISDIR(os.fstat(cur_fd).st_mode):
                raise CuecraftError(f"提案子目录 {part!r} 不是合法目录")
        return cur_fd
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(cur_fd)
        raise


def save_proposal(
    conn: sqlite3.Connection,
    cfg: Config,
    profile: KeywordProfile,
    proposal: SkillPatchProposal,
    *,
    verify_baseline: bool = False,
    check_obs_watermark: bool = False,
) -> tuple[int, Path]:
    """受限目录 fd 下保存提案至 data_dir/skill_history/<slug>/proposals/ 并原子写库。"""
    normalized_bundle = SkillBundle(
        skill_md=_ensure_trailing_newline(proposal.bundle.skill_md),
        references={
            _normalize_bundle_ref_key(k): _ensure_trailing_newline(v)
            for k, v in sorted(proposal.bundle.references.items())
        },
    )
    # 提前校验 frontmatter 与大小写冲突
    validate_skill_frontmatter(normalized_bundle.skill_md, expected_slug=profile.slug)
    _bundle_file_map(normalized_bundle)

    clean_summary = " ".join(normalize_newlines(proposal.summary).split())
    normalized_proposal = SkillPatchProposal(
        profile_key=proposal.profile_key,
        kind=proposal.kind,
        base_version_id=proposal.base_version_id,
        bundle=normalized_bundle,
        diff=normalize_newlines(proposal.diff),
        summary=clean_summary,
        sample_count=proposal.sample_count,
        obs_watermark=proposal.obs_watermark,
        model=proposal.model,
        prompt_hash=proposal.prompt_hash,
    )

    rendered = _render_proposal_markdown(normalized_proposal).encode("utf-8")
    if len(rendered) > _MAX_PROPOSAL_BYTES:
        max_mib = _MAX_PROPOSAL_BYTES // (1024 * 1024)
        raise CuecraftError(
            f"渲染后的提案文件超过 {max_mib} MiB 上限（当前 {len(rendered)} 字节），请精简后重试"
        )
    sha = bundle_sha256(normalized_bundle)
    proposals_dir = cfg.skill_history_dir / profile.slug / "proposals"
    use_dir_fd = _supports_confined_dir_fd()
    open_flags = (
        os.O_CREAT
        | os.O_EXCL
        | os.O_WRONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    proposals_fd: int | None = None
    confined_dir: Path | None = None
    if use_dir_fd:
        proposals_fd = _open_confined_dir(
            cfg.data_dir,
            ("skill_history", profile.slug, "proposals"),
            create=True,
        )
    else:
        confined_dir = _ensure_confined_dir_path(
            cfg.data_dir,
            ("skill_history", profile.slug, "proposals"),
            create=True,
        )

    filename: str | None = None
    written_path: Path | None = None
    try:
        for _ in range(32):
            cand_name = f"{_timestamp_slug()}_{uuid.uuid4().hex[:12]}.md"
            try:
                if proposals_fd is not None:
                    fd = os.open(cand_name, open_flags, 0o600, dir_fd=proposals_fd)
                else:
                    assert confined_dir is not None
                    cand_full = confined_dir / cand_name
                    fd = os.open(cand_full, open_flags, 0o600)
            except FileExistsError:
                continue
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(rendered)
                    f.flush()
                    os.fsync(f.fileno())
            except BaseException:
                if proposals_fd is not None:
                    with contextlib.suppress(OSError):
                        os.unlink(cand_name, dir_fd=proposals_fd)
                else:
                    assert confined_dir is not None
                    with contextlib.suppress(OSError):
                        (confined_dir / cand_name).unlink(missing_ok=True)
                raise
            filename = cand_name
            written_path = (
                proposals_dir / cand_name if proposals_fd is not None else confined_dir / cand_name
            )
            break

        if filename is None or written_path is None:
            raise CuecraftError("无法为 Skill 提案分配唯一文件名")

        proposal_path = written_path
        try:
            with db.write_tx(conn):
                if verify_baseline:
                    latest_applied = db.latest_applied_skill(conn, profile.slug)
                    actual_base = (
                        int(latest_applied["version_id"]) if latest_applied is not None else None
                    )
                    if actual_base != normalized_proposal.base_version_id:
                        raise ConflictError("基线已变，先重新读 get_skill")
                if check_obs_watermark:
                    max_row = conn.execute(
                        """SELECT COALESCE(MAX(obs_id), 0) AS m
                           FROM observations
                           WHERE profile_key=?""",
                        (profile.slug,),
                    ).fetchone()
                    max_obs_id = int(max_row["m"]) if max_row is not None else 0
                    if not (0 <= normalized_proposal.obs_watermark <= max_obs_id):
                        raise ValueError(
                            f"obs_watermark 必须在 0 到 {max_obs_id} 之间"
                        )
                version_id = db.create_skill_version(
                    conn,
                    profile_key=profile.slug,
                    slug=profile.slug,
                    kind=normalized_proposal.kind,
                    parent_version_id=normalized_proposal.base_version_id,
                    status="proposed",
                    content_sha256=sha,
                    proposal_path=str(proposal_path),
                    backup_dir="",
                    sample_count=normalized_proposal.sample_count,
                    obs_watermark=normalized_proposal.obs_watermark,
                    model=normalized_proposal.model,
                    prompt_hash=normalized_proposal.prompt_hash,
                    summary=normalized_proposal.summary,
                )
        except BaseException:
            if proposals_fd is not None:
                with contextlib.suppress(OSError):
                    os.unlink(filename, dir_fd=proposals_fd)
            else:
                with contextlib.suppress(OSError):
                    proposal_path.unlink(missing_ok=True)
            raise
        return version_id, proposal_path
    finally:
        if proposals_fd is not None:
            with contextlib.suppress(OSError):
                os.close(proposals_fd)


def write_bundle_to_dir(bundle: SkillBundle, dest_dir: Path, *, expected_slug: str) -> None:
    """将校验后的 SkillBundle 排他写入干净的暂存目录，防止大小写不敏感文件系统覆盖冲突。"""
    validate_skill_frontmatter(bundle.skill_md, expected_slug=expected_slug)
    files = _bundle_file_map(bundle)
    resolved_dest = dest_dir.resolve()
    open_flags = (
        os.O_CREAT
        | os.O_EXCL
        | os.O_WRONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    for rel, content in files.items():
        target = (dest_dir / rel).resolve()
        if not target.is_relative_to(resolved_dest):
            raise CuecraftError(f"拒绝写入越界路径：{rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        data = content.encode("utf-8")
        try:
            fd = os.open(target, open_flags, 0o644)
        except FileExistsError as e:
            raise CuecraftError(f"目标暂存目录出现重名或大小写冲突文件：{rel}") from e
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())


def _validate_proposal_row(
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    version_id: int,
) -> sqlite3.Row:
    row = db.get_skill_version(conn, version_id)
    if row is None or str(row["profile_key"]) != profile.slug:
        raise CuecraftError(f"找不到分组 {profile.slug} 对应的 Skill 提案版本：#{version_id}")
    status = str(row["status"] or "")
    if status != "proposed":
        raise CuecraftError(
            f"Skill 版本 #{version_id} 当前状态为 {status!r}，"
            "仅允许应用 status='proposed' 的待审阅提案"
        )
    latest_applied = db.latest_applied_skill(conn, profile.slug)
    expected_parent = int(latest_applied["version_id"]) if latest_applied is not None else None
    actual_parent = (
        int(row["parent_version_id"]) if row["parent_version_id"] is not None else None
    )
    if actual_parent != expected_parent:
        raise CuecraftError(
            f"提案 #{version_id} 基于过期基线（parent={actual_parent}），"
            f"与当前已生效版本（{expected_parent}）不一致，请重新运行蒸馏生成新提案"
        )
    return row


def load_saved_proposal(
    conn: sqlite3.Connection,
    cfg: Config,
    profile: KeywordProfile,
    version_id: int,
) -> tuple[sqlite3.Row, SkillBundle]:
    """在受限 proposals 目录 fd 内读取并核验已保存提案（状态、基线、路径与 SHA256）。"""
    row = _validate_proposal_row(conn, profile, version_id)
    proposal_raw = str(row["proposal_path"] or "").strip()
    if not proposal_raw:
        raise CuecraftError(f"提案 #{version_id} 缺少关联的提案文件路径")

    proposal_path = Path(proposal_raw)
    expected_dir = (cfg.skill_history_dir / profile.slug / "proposals").resolve()
    filename = proposal_path.name
    if not _SAFE_PROPOSAL_FILENAME_RE.fullmatch(filename):
        raise CuecraftError(f"提案 #{version_id} 的文件路径不合法，拒绝读取")
    try:
        resolved_parent = proposal_path.parent.resolve()
    except OSError as e:
        raise CuecraftError(f"无法校验提案 #{version_id} 所在目录：{e}") from e
    if resolved_parent != expected_dir:
        raise CuecraftError(f"提案 #{version_id} 文件路径越出分组提案目录边界，拒绝读取")

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    if _supports_confined_dir_fd():
        proposals_fd = _open_confined_dir(
            cfg.data_dir,
            ("skill_history", profile.slug, "proposals"),
            create=False,
        )
        try:
            try:
                fd = os.open(filename, open_flags, dir_fd=proposals_fd)
            except OSError as e:
                if e.errno == errno.ELOOP:
                    raise CuecraftError(f"提案 #{version_id} 对应路径为符号链接，拒绝读取") from e
                raise CuecraftError(
                    f"提案 #{version_id} 的提案文件不存在：{proposal_path}"
                ) from e
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise CuecraftError(f"提案 #{version_id} 目标不是常规文件，拒绝读取")
                if st.st_size > _MAX_PROPOSAL_BYTES:
                    max_mib = _MAX_PROPOSAL_BYTES // (1024 * 1024)
                    raise CuecraftError(f"提案 #{version_id} 文件超过 {max_mib} MiB 上限，拒绝读取")
                with os.fdopen(fd, "rb") as f:
                    raw_bytes = f.read(_MAX_PROPOSAL_BYTES + 1)
                    fd = -1
            finally:
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
        finally:
            with contextlib.suppress(OSError):
                os.close(proposals_fd)
    else:
        confined_dir = _ensure_confined_dir_path(
            cfg.data_dir,
            ("skill_history", profile.slug, "proposals"),
            create=False,
        )
        target_file = confined_dir / filename
        if target_file.is_symlink():
            raise CuecraftError(f"提案 #{version_id} 对应路径为符号链接，拒绝读取")
        try:
            if target_file.resolve().parent != confined_dir:
                raise CuecraftError(f"提案 #{version_id} 文件路径越出分组提案目录边界，拒绝读取")
            fd = os.open(target_file, open_flags)
        except OSError as e:
            raise CuecraftError(
                f"提案 #{version_id} 的提案文件不存在：{proposal_path}"
            ) from e
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise CuecraftError(f"提案 #{version_id} 目标不是常规文件，拒绝读取")
            if st.st_size > _MAX_PROPOSAL_BYTES:
                max_mib = _MAX_PROPOSAL_BYTES // (1024 * 1024)
                raise CuecraftError(f"提案 #{version_id} 文件超过 {max_mib} MiB 上限，拒绝读取")
            with os.fdopen(fd, "rb") as f:
                raw_bytes = f.read(_MAX_PROPOSAL_BYTES + 1)
                fd = -1
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)

    if len(raw_bytes) > _MAX_PROPOSAL_BYTES:
        max_mib = _MAX_PROPOSAL_BYTES // (1024 * 1024)
        raise CuecraftError(f"提案 #{version_id} 文件超过 {max_mib} MiB 上限，拒绝读取")

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise CuecraftError(f"读取提案 #{version_id} 编码失败：{e}") from e

    parsed_summary, bundle = parse_skill_blocks(raw_text, expected_slug=profile.slug)
    recorded_sha = str(row["content_sha256"] or "").strip()
    actual_sha = bundle_sha256(bundle)
    if not recorded_sha or actual_sha != recorded_sha:
        raise CuecraftError(
            f"提案 #{version_id} 的文件内容指纹与数据库记录不一致（疑似提案文件被篡改），拒绝应用"
        )
    recorded_summary = " ".join(sanitize_skill_text(str(row["summary"] or "")).split())
    if recorded_summary and parsed_summary != recorded_summary:
        raise CuecraftError(
            f"提案 #{version_id} 的摘要内容与数据库记录不一致（疑似提案文件被篡改），拒绝应用"
        )
    return row, bundle
