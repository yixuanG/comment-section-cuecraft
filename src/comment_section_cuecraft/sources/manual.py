"""手工导入线索源：无需小号登录态，支持粘贴真实小红书链接或纯文本求助帖入队。"""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Sequence
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .. import db
from ..models import Cue, CueComment, CueImage, KeywordProfile, NoteAccess
from .xiaohongshu_parse import PLATFORM as XHS_PLATFORM
from .xiaohongshu_parse import canonical_url, note_id_from, token_from


def _strip_token_from_url(raw_url: str) -> str:
    parsed = urlparse(raw_url)
    if not parsed.query:
        return raw_url
    filtered = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in {"xsec_token", "xsec_source"}
    ]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def _coerce_comments(
    platform: str,
    note_id: str,
    comments: Sequence[str | CueComment | dict[str, Any]],
    now: int,
) -> list[CueComment]:
    out: list[CueComment] = []
    for idx, item in enumerate(comments):
        if isinstance(item, CueComment):
            text = item.text.strip()
            if not text:
                continue
            out.append(
                CueComment(
                    platform=platform,
                    note_id=note_id,
                    comment_id=item.comment_id or f"mc_{idx}",
                    text=text,
                    likes=item.likes,
                    published_at=item.published_at,
                    author_name=item.author_name,
                    parent_id=item.parent_id,
                    rank=item.rank if item.rank else idx,
                    fetched_at=item.fetched_at or now,
                )
            )
        elif isinstance(item, dict):
            text = str(item.get("text") or item.get("content") or "").strip()
            if not text:
                continue
            cid = str(item.get("comment_id") or item.get("id") or f"mc_{idx}").strip()
            raw_likes = item.get("likes")
            parsed_likes = (
                int(raw_likes)
                if isinstance(raw_likes, int) and not isinstance(raw_likes, bool)
                else None
            )
            out.append(
                CueComment(
                    platform=platform,
                    note_id=note_id,
                    comment_id=cid or f"mc_{idx}",
                    text=text,
                    likes=parsed_likes,
                    published_at=item.get("published_at"),
                    author_name=str(item.get("author_name") or "").strip(),
                    parent_id=str(item.get("parent_id") or "").strip(),
                    rank=idx,
                    fetched_at=now,
                )
            )
        else:
            text = str(item or "").strip()
            if not text:
                continue
            out.append(
                CueComment(
                    platform=platform,
                    note_id=note_id,
                    comment_id=f"mc_{idx}",
                    text=text,
                    rank=idx,
                    fetched_at=now,
                )
            )
    return out


def import_manual_cue(
    conn: sqlite3.Connection,
    profile: KeywordProfile,
    *,
    title: str = "",
    body: str = "",
    url: str = "",
    image_texts: Sequence[str] = (),
    comments: Sequence[str | CueComment | dict[str, Any]] = (),
    author_name: str = "",
    source_keyword: str = "manual",
) -> tuple[str, str, bool]:
    """手工导入单条求助帖到指定分组队列。

    返回 (platform, note_id, is_new_in_queue)。
    """
    clean_title = str(title or "").strip()
    clean_body = str(body or "").strip()
    clean_url = str(url or "").strip()
    cleaned_img_texts = [str(t).strip() for t in image_texts if str(t or "").strip()]

    if not clean_title and not clean_body and not cleaned_img_texts:
        raise ValueError("手工导入至少需要提供 title、body 或 image_texts 中的一项")

    now = int(time.time())
    parsed_id = note_id_from(clean_url) if clean_url else None

    if parsed_id:
        platform = XHS_PLATFORM
        note_id = parsed_id
        final_url = canonical_url(note_id)
        host = urlparse(clean_url).netloc.lower()
        origin = host if ("xiaohongshu" in host or "rednote" in host) else "www.xiaohongshu.com"
        xsec_token, xsec_source = token_from(clean_url)
    else:
        platform = "manual"
        note_id = f"m_{uuid.uuid4().hex[:16]}"
        final_url = _strip_token_from_url(clean_url) if clean_url else f"manual://{note_id}"
        origin = urlparse(clean_url).netloc.lower() if clean_url else "manual"
        xsec_token, xsec_source = "", ""

    if not clean_title:
        fallback_source = clean_body or (cleaned_img_texts[0] if cleaned_img_texts else "")
        clean_title = fallback_source.split("\n", 1)[0].strip()[:80]

    cue = Cue(
        platform=platform,
        note_id=note_id,
        url=final_url,
        origin=origin,
        note_type="image" if cleaned_img_texts else "unknown",
        title=clean_title,
        body=clean_body,
        author_name=str(author_name or "").strip(),
        content_fetched_at=now,
    )

    cue_images = [
        CueImage(
            idx=idx,
            url="",
            ocr_text=txt,
            ocr_backend="manual",
            ocr_status="ok",
            ocr_at=now,
        )
        for idx, txt in enumerate(cleaned_img_texts)
    ]
    cue_comments = _coerce_comments(platform, note_id, comments, now)
    profile_key = profile.slug if isinstance(profile, KeywordProfile) else str(profile)

    with db.write_tx(conn):
        db.upsert_cue(conn, cue)
        if platform == XHS_PLATFORM and xsec_token:
            db.save_access(
                conn,
                platform,
                note_id,
                NoteAccess(
                    xsec_token=xsec_token,
                    xsec_source=xsec_source or "manual",
                    observed_at=now,
                ),
            )
        if cue_images:
            db.save_images(conn, platform, note_id, cue_images)
        if cue_comments:
            db.save_comments(conn, cue_comments)
        is_new = db.enqueue(
            conn,
            profile_key,
            platform,
            note_id,
            source_keyword=source_keyword,
            status="new",
            triage_score=0.0,
            triage_reason="手工导入",
        )

    return platform, note_id, is_new
