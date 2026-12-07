"""本机工作台与 MCP 共享的纯业务逻辑层（零 HTTP/网络/浏览器依赖）。"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import db
from .config import Config
from .models import (
    OBSERVATION_ACTIONS,
    PLATFORMS,
    SAFE_NOTE_ID_RE,
    VISIBILITY_CHECKERS,
    VISIBILITY_RESULTS,
    KeywordProfile,
    Observation,
)
from .sources import manual

_IMAGE_EXT_MIMES: tuple[tuple[str, str], ...] = (
    ("jpg", "image/jpeg"),
    ("png", "image/png"),
    ("webp", "image/webp"),
    ("gif", "image/gif"),
)
_STRIP_QUERY_KEYS = frozenset({"xsec_token", "xsec_source"})
_IMAGE_READ_CHUNK = 64 * 1024
_SQLITE_INT64_MIN = -(2**63)
_SQLITE_INT64_MAX = 2**63 - 1


class BadRequestError(Exception):
    pass


class NotFoundError(Exception):
    pass


class ForbiddenError(Exception):
    pass


def sanitize_public_url(raw_url: str) -> str:
    """移除原帖链接中可能夹带的小号临时凭证参数，避免主号打开时产生关联。"""
    url = raw_url.strip()
    if not url:
        return ""
    sp = urlsplit(url)
    if sp.scheme.lower() not in ("http", "https"):
        return url
    if not sp.query:
        return url
    pairs = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=True)
        if k.lower() not in _STRIP_QUERY_KEYS
    ]
    new_query = urlencode(pairs)
    return urlunsplit((sp.scheme, sp.netloc, sp.path, new_query, ""))


def open_cached_image_fd(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> tuple[int, str] | None:
    """仅按白名单参数逐级使用 O_DIRECTORY|O_NOFOLLOW + dir_fd 打开并对同一 fd 执行 fstat 校验。"""
    if (
        platform not in PLATFORMS
        or not SAFE_NOTE_ID_RE.fullmatch(note_id)
        or isinstance(idx, bool)
        or not isinstance(idx, int)
        or idx < 0
        or max_bytes <= 0
    ):
        return None
    try:
        if images_dir.is_symlink():
            return None
        root = images_dir.resolve()
    except OSError:
        return None

    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    dir_flags = (
        getattr(os, "O_RDONLY", 0)
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    supports_dir_fd = hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd

    if supports_dir_fd:
        root_fd: int | None = None
        plat_fd: int | None = None
        note_fd: int | None = None
        try:
            root_fd = os.open(root, dir_flags)
            plat_fd = os.open(platform, dir_flags, dir_fd=root_fd)
            note_fd = os.open(note_id, dir_flags, dir_fd=plat_fd)
            for ext, mime in _IMAGE_EXT_MIMES:
                try:
                    fd = os.open(f"{idx}.{ext}", open_flags, dir_fd=note_fd)
                except OSError:
                    continue
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > max_bytes:
                        os.close(fd)
                        continue
                except OSError:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                    continue
                return fd, mime
            return None
        except OSError:
            return None
        finally:
            for dfd in (note_fd, plat_fd, root_fd):
                if dfd is not None:
                    with contextlib.suppress(OSError):
                        os.close(dfd)

    plat_dir = root / platform
    note_dir = plat_dir / note_id
    try:
        if plat_dir.is_symlink() or note_dir.is_symlink():
            return None
    except OSError:
        return None
    for ext, mime in _IMAGE_EXT_MIMES:
        candidate = note_dir / f"{idx}.{ext}"
        try:
            fd = os.open(candidate, open_flags)
        except OSError:
            continue
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size < 0 or st.st_size > max_bytes:
                os.close(fd)
                continue
        except OSError:
            with contextlib.suppress(OSError):
                os.close(fd)
            continue
        return fd, mime
    return None


def probe_cached_image_mime(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> str | None:
    opened = open_cached_image_fd(
        images_dir, platform, note_id, idx, max_bytes=max_bytes
    )
    if opened is None:
        return None
    fd, mime = opened
    with contextlib.suppress(OSError):
        os.close(fd)
    return mime


def read_cached_image_bytes(
    images_dir: Path,
    platform: str,
    note_id: str,
    idx: int,
    *,
    max_bytes: int,
) -> tuple[bytes, str] | None:
    opened = open_cached_image_fd(
        images_dir, platform, note_id, idx, max_bytes=max_bytes
    )
    if opened is None:
        return None
    fd, mime = opened
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            chunk = os.read(fd, _IMAGE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    return b"".join(chunks), mime


def parse_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, list):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []


def serialize_cue_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out.pop("xsec_token", None)
    out.pop("xsec_source", None)
    out["url"] = sanitize_public_url(str(out.get("url") or ""))
    out["tags"] = [str(t) for t in parse_json_list(out.get("tags_json"))]
    return out


def serialize_draft(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["evidence"] = parse_json_list(d.get("evidence_json"))
    return d


def expect_str_arg(payload: dict[str, Any], key: str, *, required: bool = False) -> str:
    val = payload.get(key)
    if val is None:
        if required:
            raise BadRequestError(f"缺少必填参数：{key}")
        return ""
    if not isinstance(val, str):
        raise BadRequestError(f"参数 {key} 必须是字符串")
    if required and not val.strip():
        raise BadRequestError(f"参数 {key} 不能为空")
    return val


def expect_opt_int(
    payload: dict[str, Any], key: str, *, default: int | None = None
) -> int | None:
    val = payload.get(key, default)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise BadRequestError(f"参数 {key} 必须是整数")
    if val < _SQLITE_INT64_MIN or val > _SQLITE_INT64_MAX:
        raise OverflowError(f"参数 {key} 超出 64 位整数范围")
    return val


def validate_cue_key(payload: dict[str, Any]) -> tuple[str, str]:
    platform = expect_str_arg(payload, "platform", required=True).strip()
    note_id = expect_str_arg(payload, "note_id", required=True).strip()
    if platform not in PLATFORMS:
        raise BadRequestError(f"不支持的平台：{platform}")
    if not SAFE_NOTE_ID_RE.fullmatch(note_id):
        raise BadRequestError(f"note_id 格式不合法：{note_id}")
    return platform, note_id


def cue_view(
    cfg: Config,
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    platform: str,
    note_id: str,
    *,
    image_url_builder: Callable[[str, str, int], str] | None = None,
) -> dict[str, Any]:
    """组装单条线索详情视图，严格遵守阶段 1（observe）草稿脱敏隔离。"""
    detail = db.get_cue_detail(conn, profile.slug, platform, note_id)
    if detail is None:
        raise NotFoundError("找不到该分组队列条目")

    cue_out = serialize_cue_row(detail["cue"])
    images_out: list[dict[str, Any]] = []
    for img in detail["images"]:
        idx = int(img["idx"])
        cached_mime = probe_cached_image_mime(
            cfg.images_dir,
            platform,
            note_id,
            idx,
            max_bytes=cfg.images.max_bytes,
        )
        has_local = img.get("fetch_status") == "ok" and cached_mime is not None
        img_item: dict[str, Any] = {
            "idx": idx,
            "mime": (
                cached_mime
                if cached_mime is not None
                else str(img.get("mime") or "")
            ),
            "bytes": img.get("bytes"),
            "fetch_status": str(img.get("fetch_status") or "pending"),
            "fetch_error": str(img.get("fetch_error") or ""),
            "ocr_text": str(img.get("ocr_text") or ""),
            "ocr_backend": str(img.get("ocr_backend") or ""),
            "ocr_status": str(img.get("ocr_status") or "pending"),
        }
        if image_url_builder is not None:
            img_item["local_url"] = (
                image_url_builder(platform, note_id, idx) if has_local else None
            )
        else:
            img_item["has_cached_image"] = has_local
        images_out.append(img_item)

    draft_out: dict[str, Any] | None = None
    if profile.mode == "assist":
        drow = db.latest_draft(conn, profile.slug, platform, note_id)
        if drow is not None:
            draft_out = serialize_draft(drow)

    if profile.mode == "observe":
        observations_out = [
            {**obs, "draft_id": None, "draft_visible": 0}
            for obs in detail["observations"]
        ]
    else:
        observations_out = detail["observations"]

    has_applied = db.latest_applied_skill(conn, profile.slug) is not None
    return {
        "profile_key": profile.slug,
        "mode": profile.mode,
        "has_applied_skill": has_applied,
        "cue": cue_out,
        "images": images_out,
        "comments": detail["comments"],
        "observations": observations_out,
        "deliveries": detail["deliveries"],
        "draft": draft_out,
    }


def record_observation_op(
    cfg: Config,
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """校验并幂等记录一条人工回复或跳过观察样本。"""
    platform, note_id = validate_cue_key(payload)
    action = expect_str_arg(payload, "action", required=True).strip()
    if action not in OBSERVATION_ACTIONS:
        raise BadRequestError(f"不支持的观察动作：{action}")

    client_action_id = expect_str_arg(
        payload, "client_action_id", required=True
    ).strip()
    if len(client_action_id) > 128:
        raise BadRequestError("client_action_id 长度不能超过 128")

    raw_draft_id = payload.get("draft_id")
    raw_draft_visible = payload.get("draft_visible", False)
    if profile.mode == "observe" and (
        raw_draft_id is not None or bool(raw_draft_visible)
    ):
        raise ForbiddenError("阶段 1（observe）旁观模式禁止关联或展示 AI 草稿")

    draft_id = expect_opt_int(payload, "draft_id")
    if not isinstance(raw_draft_visible, bool):
        raise BadRequestError("参数 draft_visible 必须是布尔值")
    draft_visible = raw_draft_visible if profile.mode == "assist" else False

    human_reply = expect_str_arg(payload, "human_reply")
    skip_reason = expect_str_arg(payload, "skip_reason")
    human_note = expect_str_arg(payload, "human_note")
    supersedes_obs_id = expect_opt_int(payload, "supersedes_obs_id")

    in_queue = conn.execute(
        """SELECT 1 FROM profile_cues
           WHERE profile_key=? AND platform=? AND note_id=?""",
        (profile.slug, platform, note_id),
    ).fetchone()
    if in_queue is None:
        raise NotFoundError("该帖子不在当前分组队列中")

    if draft_id is not None:
        d_ok = conn.execute(
            """SELECT 1 FROM drafts
               WHERE draft_id=? AND profile_key=? AND platform=? AND note_id=?""",
            (draft_id, profile.slug, platform, note_id),
        ).fetchone()
        if d_ok is None:
            raise BadRequestError("关联的 draft_id 不属于当前分组条目")

    if supersedes_obs_id is not None:
        s_ok = conn.execute(
            """SELECT 1 FROM observations
               WHERE obs_id=? AND profile_key=? AND platform=? AND note_id=?""",
            (supersedes_obs_id, profile.slug, platform, note_id),
        ).fetchone()
        if s_ok is None:
            raise BadRequestError("supersedes_obs_id 不属于当前分组条目")

    try:
        obs = Observation(
            profile_key=profile.slug,
            platform=platform,
            note_id=note_id,
            action=action,
            phase=profile.mode,
            client_action_id=client_action_id,
            draft_id=draft_id,
            draft_visible=draft_visible,
            human_reply=human_reply,
            skip_reason=skip_reason,
            human_note=human_note,
            supersedes_obs_id=supersedes_obs_id,
            account_label=profile.account_label,
        )
    except ValueError as e:
        raise BadRequestError(str(e)) from e

    siblings = [
        p.slug
        for p in cfg.profiles.values()
        if p.account_label == profile.account_label
    ]
    obs_id = db.record_observation(
        conn, obs, sibling_profiles_same_account=siblings
    )

    deliv_row = conn.execute(
        "SELECT delivery_id FROM deliveries WHERE obs_id=?",
        (obs_id,),
    ).fetchone()
    delivery_id = int(deliv_row["delivery_id"]) if deliv_row is not None else None

    pc_row = conn.execute(
        """SELECT status FROM profile_cues
           WHERE profile_key=? AND platform=? AND note_id=?""",
        (profile.slug, platform, note_id),
    ).fetchone()
    status = (
        str(pc_row["status"])
        if pc_row is not None
        else ("handed_off" if action == "reply" else "skipped")
    )
    return {
        "obs_id": obs_id,
        "delivery_id": delivery_id,
        "status": status,
    }


def _assert_delivery_belongs_to_profile(
    conn: sqlite3.Connection,
    delivery_id: int,
    profile: KeywordProfile,
) -> None:
    row = conn.execute(
        """SELECT 1
           FROM deliveries d
           JOIN observations o ON o.obs_id = d.obs_id
           WHERE d.delivery_id=? AND o.profile_key=?""",
        (delivery_id, profile.slug),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"找不到分组 {profile.slug} 对应的交接记录：{delivery_id}")


def mark_delivery_posted_op(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    profile: KeywordProfile | None = None,
) -> dict[str, Any]:
    """回填已发出定稿正文与评论编号。"""
    delivery_id = expect_opt_int(payload, "delivery_id")
    if delivery_id is None or delivery_id <= 0:
        raise BadRequestError("缺少有效的 delivery_id")

    if profile is not None:
        _assert_delivery_belongs_to_profile(conn, delivery_id, profile)

    raw_posted_text = payload.get("posted_text")
    if raw_posted_text is not None and not isinstance(raw_posted_text, str):
        raise BadRequestError("参数 posted_text 必须是字符串")
    posted_text = (
        raw_posted_text.strip() or None
        if isinstance(raw_posted_text, str)
        else None
    )
    posted_comment_id = expect_str_arg(payload, "posted_comment_id").strip()

    try:
        db.mark_posted(
            conn,
            delivery_id,
            posted_text=posted_text,
            posted_comment_id=posted_comment_id or None,
        )
    except LookupError as e:
        raise NotFoundError(str(e)) from e

    row = conn.execute(
        "SELECT * FROM deliveries WHERE delivery_id=?",
        (delivery_id,),
    ).fetchone()
    return {
        "delivery_id": delivery_id,
        "status": str(row["status"]) if row is not None else "posted",
        "delivery": dict(row) if row is not None else None,
    }


def record_visibility_check_op(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    profile: KeywordProfile | None = None,
    forced_checker: str | None = None,
) -> dict[str, Any]:
    """追加交接记录的公开可见性核验结果。"""
    delivery_id = expect_opt_int(payload, "delivery_id")
    if delivery_id is None or delivery_id <= 0:
        raise BadRequestError("缺少有效的 delivery_id")

    if profile is not None:
        _assert_delivery_belongs_to_profile(conn, delivery_id, profile)
    else:
        exists = conn.execute(
            "SELECT 1 FROM deliveries WHERE delivery_id=?",
            (delivery_id,),
        ).fetchone()
        if exists is None:
            raise NotFoundError(f"找不到交接记录：{delivery_id}")

    result = expect_str_arg(payload, "result", required=True).strip()
    if result not in VISIBILITY_RESULTS:
        raise BadRequestError(f"不支持的抽检结果：{result}")

    if forced_checker is not None:
        checker = forced_checker
    else:
        checker = expect_str_arg(payload, "checker").strip() or "manual"
    if checker not in VISIBILITY_CHECKERS:
        raise BadRequestError(f"不支持的抽检方式：{checker}")

    matched_comment_id = expect_str_arg(payload, "matched_comment_id").strip()
    note = expect_str_arg(payload, "note").strip()

    check_id = db.add_visibility_check(
        conn,
        delivery_id,
        checker=checker,
        result=result,
        matched_comment_id=matched_comment_id,
        note=note,
    )
    row = conn.execute(
        "SELECT status FROM deliveries WHERE delivery_id=?",
        (delivery_id,),
    ).fetchone()
    return {
        "check_id": check_id,
        "delivery_id": delivery_id,
        "status": str(row["status"]) if row is not None else "unknown",
    }


def import_cue_op(
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    payload: dict[str, Any],
    *,
    source_keyword: str = "手工导入",
) -> dict[str, Any]:
    """手工导入单条线索至指定分组队列。"""
    title = expect_str_arg(payload, "title").strip()
    body = expect_str_arg(payload, "body").strip()
    raw_url = expect_str_arg(payload, "url").strip()
    author_name = expect_str_arg(payload, "author_name").strip()

    raw_img_texts = payload.get("image_texts")
    image_texts: list[str] = []
    if isinstance(raw_img_texts, str):
        image_texts = [ln.strip() for ln in raw_img_texts.splitlines() if ln.strip()]
    elif isinstance(raw_img_texts, list):
        if not all(isinstance(x, str) for x in raw_img_texts):
            raise BadRequestError("参数 image_texts 列表元素必须是字符串")
        image_texts = [x.strip() for x in raw_img_texts if x.strip()]
    elif raw_img_texts is not None:
        raise BadRequestError("参数 image_texts 必须是字符串列表或多行文本")

    raw_comments = payload.get("comments")
    validated_comments: list[str | dict[str, Any]] = []
    if isinstance(raw_comments, list):
        for item in raw_comments:
            if isinstance(item, (str, dict)):
                validated_comments.append(item)
            else:
                raise BadRequestError("参数 comments 元素格式不合法")
    elif raw_comments is not None:
        raise BadRequestError("参数 comments 必须是列表")

    if not (title or body or raw_url or image_texts):
        raise BadRequestError("请至少提供标题、正文、原帖链接或图片文字中的一项")

    try:
        platform, note_id, is_new = manual.import_manual_cue(
            conn,
            profile,
            title=title,
            body=body,
            url=raw_url,
            image_texts=image_texts,
            comments=validated_comments,
            author_name=author_name,
            source_keyword=source_keyword,
        )
    except ValueError as e:
        raise BadRequestError(str(e)) from e

    return {
        "platform": platform,
        "note_id": note_id,
        "is_new": bool(is_new),
    }
