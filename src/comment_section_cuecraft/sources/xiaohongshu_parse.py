"""小红书纯函数解析层（无浏览器、无网络/文件 IO）。

同时兼容网页内嵌 __INITIAL_STATE__ 的驼峰字段（noteId、imageList、subComments）
与接口响应的下划线字段（note_id、image_list、sub_comments）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from ..models import NOTE_TYPES, Cue, CueComment, CueImage, CueRef, KeywordProfile

PLATFORM = "xiaohongshu"
HOME = "https://www.xiaohongshu.com"

_ID = r"[0-9a-f]{24}"
_NOTE_IN_URL = re.compile(
    rf"/(?:explore|discovery/item|item|user/profile/{_ID})/({_ID})(?![0-9a-f])",
    re.IGNORECASE,
)
_BARE = re.compile(_ID, re.IGNORECASE)
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_XHS_ROOT_DOMAINS = ("xiaohongshu.com", "rednote.com")
_SECRET_RAW_KEYS = frozenset({"xsectoken", "xsec_token", "xsecsource", "xsec_source"})


def get(d: Any, *names: str) -> Any:
    """按候选字段名依次取值，返回第一个非 None 且非空串的值。"""
    if isinstance(d, dict):
        for name in names:
            if d.get(name) not in (None, ""):
                return d[name]
    return None


def _extract_url_candidate(ref: str) -> str:
    text = ref.strip()
    if " " in text or "\n" in text:
        m = _URL_IN_TEXT.search(text)
        if m:
            return m.group(0).rstrip("，。！？、；）】》,.;)]")
    return text


def _is_xhs_host(host: str) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    return any(h == root or h.endswith("." + root) for root in _XHS_ROOT_DOMAINS)


def note_id_from(ref: str) -> str | None:
    """从链接、分享文案或 24 位十六进制编号提取笔记 ID；无关域名、短链或主页链接返回 None。"""
    text = str(ref or "").strip()
    if not text:
        return None
    if _BARE.fullmatch(text):
        return text.lower()
    candidate = _extract_url_candidate(text)
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if not _is_xhs_host(parsed.hostname or ""):
            return None
    else:
        if not parsed.path.startswith("/"):
            return None
    m = _NOTE_IN_URL.search(parsed.path)
    return m.group(1).lower() if m else None


def token_from(ref: str) -> tuple[str, str]:
    """从链接提取 (xsec_token, xsec_source)，未携带或非小红书域名则返回 ('', '')。"""
    candidate = _extract_url_candidate(str(ref or "").strip())
    if not candidate:
        return "", ""
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        if parsed.scheme.lower() not in ("http", "https") or not _is_xhs_host(
            parsed.hostname or ""
        ):
            return "", ""
    q = parse_qs(parsed.query)
    return (q.get("xsec_token") or [""])[0], (q.get("xsec_source") or [""])[0]


def canonical_url(note_id: str) -> str:
    """存入事实表的规范帖子地址（绝不拼接临时 xsec_token）。"""
    return f"{HOME}/explore/{note_id}"


def parse_count(value: Any) -> int | None:
    """将「2,607」「1.2万」「10万+」「1千+」等计数文本转为整数。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace(",", "").rstrip("+").lower()
    if not text:
        return None
    scale = 1
    for unit, times in (("万", 10000), ("w", 10000), ("千", 1000), ("k", 1000)):
        if text.endswith(unit):
            text, scale = text[: -len(unit)], times
            break
    try:
        return int(float(text) * scale)
    except ValueError:
        return None


def _seconds(ms: Any) -> int | None:
    if isinstance(ms, bool) or ms is None:
        return None
    if isinstance(ms, str):
        text = ms.strip()
        if not text:
            return None
        try:
            ms = float(text)
        except ValueError:
            return None
    if isinstance(ms, (int, float)) and ms > 0:
        return int(ms) // 1000
    return None


def tags_of(note: dict[str, Any]) -> list[str]:
    """提取笔记话题标签列表，去重保序。"""
    out: list[str] = []
    for tag in get(note, "tagList", "tag_list") or []:
        if not isinstance(tag, dict):
            continue
        name = str(tag.get("name") or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _upgrade_https(url: str) -> str:
    cleaned = url.strip()
    if cleaned.startswith("http://"):
        return "https://" + cleaned[len("http://") :]
    if cleaned.startswith("//"):
        return "https:" + cleaned
    return cleaned


def _image_key_of(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path.lstrip("/")
    if path:
        return path
    return parsed.netloc


def _pick_image_url(item: Any) -> str:
    if isinstance(item, str):
        url = _upgrade_https(item)
        return url if url.startswith("https://") else ""
    if not isinstance(item, dict):
        return ""

    direct = get(item, "urlDefault", "url_default")
    if isinstance(direct, str) and direct.strip():
        url = _upgrade_https(direct)
        if url.startswith("https://"):
            return url

    infos = get(item, "infoList", "info_list") or []
    by_scene: dict[str, str] = {}
    fallback_info_url = ""
    if isinstance(infos, list):
        for info in infos:
            if not isinstance(info, dict):
                continue
            raw_u = get(info, "url")
            if not isinstance(raw_u, str) or not raw_u.strip():
                continue
            upgraded = _upgrade_https(raw_u)
            if not upgraded.startswith("https://"):
                continue
            scene = str(get(info, "imageScene", "image_scene") or "").strip().upper()
            if scene and scene not in by_scene:
                by_scene[scene] = upgraded
            if not fallback_info_url:
                fallback_info_url = upgraded

    for preferred in ("WB_DFT", "WB_PRV"):
        if preferred in by_scene:
            return by_scene[preferred]

    for key in ("urlPre", "url_pre", "url"):
        val = get(item, key)
        if isinstance(val, str) and val.strip():
            url = _upgrade_https(val)
            if url.startswith("https://"):
                return url

    return fallback_info_url


def extract_images(note: dict[str, Any]) -> list[CueImage]:
    """按顺序从 imageList / image_list 提取去重图片列表（升 HTTPS 并提炼稳定 image_key）。"""
    raw_list = get(note, "imageList", "image_list")
    if not isinstance(raw_list, list) or not raw_list:
        cover = get(note, "cover")
        raw_list = [cover] if isinstance(cover, dict) else []

    out: list[CueImage] = []
    seen_keys: set[str] = set()
    for item in raw_list:
        url = _pick_image_url(item)
        if not url:
            continue
        key = _image_key_of(url)
        dedup_token = key or url
        if dedup_token in seen_keys:
            continue
        seen_keys.add(dedup_token)
        out.append(CueImage(idx=len(out), url=url, image_key=key))
    return out


def _map_note_kind(raw_kind: Any) -> str:
    kind = str(raw_kind or "").strip().lower()
    if kind in ("normal", "image"):
        return "image"
    if kind == "video":
        return "video"
    return "unknown"


def card_refs(
    cards: Iterable[dict[str, Any]] | None,
    *,
    note_type: str = "all",
) -> list[CueRef]:
    """将搜索/列表卡片转换为去重保序的 CueRef 列表。"""
    if note_type not in NOTE_TYPES:
        raise ValueError(f"不支持的 note_type：{note_type}")

    ordered_ids: list[str] = []
    by_id: dict[str, CueRef] = {}
    for card in cards or []:
        if not isinstance(card, dict):
            continue
        if get(card, "modelType", "model_type") not in (None, "note"):
            continue
        inner = get(card, "noteCard", "note_card")
        inner_dict = inner if isinstance(inner, dict) else {}

        raw_id = get(card, "noteId", "note_id", "id") or get(inner_dict, "noteId", "note_id")
        nid = str(raw_id or "").strip().lower()
        if not _BARE.fullmatch(nid):
            continue

        mapped_kind = _map_note_kind(get(inner_dict, "type") or get(card, "type"))
        if mapped_kind not in ("image", "video"):
            continue
        if note_type != "all" and mapped_kind != note_type:
            continue

        token = str(
            get(card, "xsecToken", "xsec_token")
            or get(inner_dict, "xsecToken", "xsec_token")
            or ""
        )
        source = str(
            get(card, "xsecSource", "xsec_source")
            or get(inner_dict, "xsecSource", "xsec_source")
            or ""
        )

        if nid not in by_id:
            ordered_ids.append(nid)
            by_id[nid] = CueRef(
                platform=PLATFORM,
                note_id=nid,
                xsec_token=token,
                xsec_source=source,
                card_type=mapped_kind,
                raw_card=card,
            )
        elif token and not by_id[nid].xsec_token:
            by_id[nid] = replace(
                by_id[nid],
                xsec_token=token,
                xsec_source=by_id[nid].xsec_source or source,
            )

    return [by_id[nid] for nid in ordered_ids]


def _is_secret_raw_key(key: Any) -> bool:
    kl = str(key).strip().lower()
    return kl in _SECRET_RAW_KEYS or kl.startswith(("xsec", "_xsec"))


def _strip_xsec_from_url_str(val: str) -> str:
    low = val.lower()
    if not low.startswith(("http://", "https://", "//")) or "?" not in val:
        return val
    parsed = urlparse(val)
    if not parsed.query:
        return val
    raw_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    pairs = [(k, v) for k, v in raw_pairs if not _is_secret_raw_key(k)]
    if len(pairs) == len(raw_pairs):
        return val
    return urlunparse(parsed._replace(query=urlencode(pairs)))


def _sanitize_raw_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            str(k): _sanitize_raw_value(v)
            for k, v in value.items()
            if not _is_secret_raw_key(k)
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_raw_value(item) for item in value]
    if isinstance(value, str):
        return _strip_xsec_from_url_str(value)
    return value


def normalize_cue(
    note: dict[str, Any],
    *,
    origin: str = "www.xiaohongshu.com",
    fetched_at: int | None = None,
) -> Cue:
    """将笔记详情字典规范化为 Cue（同时支持图文与视频，递归剔除全部临时访问凭证）。"""
    note_id = str(get(note, "noteId", "note_id", "id") or "").strip().lower()
    desc = str(note.get("desc") or "")
    first_line = desc.strip().split("\n", 1)[0].strip()[:80]
    title = str(note.get("title") or "").strip() or first_line

    user = note.get("user") if isinstance(note.get("user"), dict) else {}
    info = get(note, "interactInfo", "interact_info")
    info_dict = info if isinstance(info, dict) else {}

    clean_origin = urlparse(origin).netloc if "://" in origin else origin.strip().strip("/")
    raw_copy = _sanitize_raw_value(note)

    return Cue(
        platform=PLATFORM,
        note_id=note_id,
        url=canonical_url(note_id),
        origin=clean_origin or "www.xiaohongshu.com",
        note_type=_map_note_kind(get(note, "type")),
        title=title,
        body=desc,
        tags=tags_of(note),
        author_id=str(get(user, "userId", "user_id") or ""),
        author_name=str(get(user, "nickname", "nickName", "nick_name") or ""),
        published_at=_seconds(get(note, "time", "createTime", "create_time")),
        likes=parse_count(get(info_dict, "likedCount", "liked_count")),
        collects=parse_count(get(info_dict, "collectedCount", "collected_count")),
        comments_count=parse_count(get(info_dict, "commentCount", "comment_count")),
        shares=parse_count(get(info_dict, "shareCount", "share_count")),
        raw=raw_copy,
        content_fetched_at=fetched_at,
    )


def normalize_comments(
    note_id: str,
    items: Iterable[dict[str, Any]] | None,
    *,
    fetched_at: int | None = None,
) -> list[CueComment]:
    """提取一级评论与内嵌二级回复（填充 parent_id），按 comment_id 去重保序并填 rank。"""
    nid = str(note_id or "").strip().lower()
    out: list[CueComment] = []
    seen: set[str] = set()

    def _append_comment(c: dict[str, Any], parent_id: str) -> str:
        cid = str(get(c, "id", "commentId", "comment_id") or "").strip()
        if not cid or cid in seen:
            return cid
        seen.add(cid)
        u = get(c, "userInfo", "user_info")
        u_dict = u if isinstance(u, dict) else {}
        out.append(
            CueComment(
                platform=PLATFORM,
                note_id=nid,
                comment_id=cid,
                text=str(get(c, "content", "text") or ""),
                likes=parse_count(get(c, "likeCount", "like_count")),
                published_at=_seconds(get(c, "createTime", "create_time")),
                author_name=str(get(u_dict, "nickname", "nickName", "nick_name") or ""),
                parent_id=parent_id,
                rank=len(out),
                fetched_at=fetched_at,
            )
        )
        return cid

    for top in items or []:
        if not isinstance(top, dict):
            continue
        top_id = _append_comment(top, "")
        if not top_id:
            continue
        subs = get(top, "subComments", "sub_comments") or []
        if not isinstance(subs, list):
            continue
        for sub in subs:
            if not isinstance(sub, dict):
                continue
            target = get(sub, "targetComment", "target_comment")
            target_id = str(get(target, "id") or "") if isinstance(target, dict) else ""
            explicit_parent = str(get(sub, "parentId", "parent_id") or "")
            parent = explicit_parent or target_id or top_id
            _append_comment(sub, parent)

    return out


_SORT_TAGS: dict[str, str] = {
    "general": "comprehensive",
    "comprehensive": "comprehensive",
    "default": "comprehensive",
    "综合": "comprehensive",
    "综合排序": "comprehensive",
    "time_descending": "latest",
    "latest": "latest",
    "time": "latest",
    "最新": "latest",
    "最新排序": "latest",
    "popularity_descending": "popular",
    "comment_descending": "popular",
    "collect_descending": "popular",
    "hot": "popular",
    "最热": "popular",
    "最多点赞": "popular",
    "最多评论": "popular",
    "最多收藏": "popular",
}

_NOTE_TYPE_TAGS: dict[str, str] = {
    "0": "all",
    "all": "all",
    "不限": "all",
    "全部": "all",
    "1": "video",
    "video": "video",
    "视频": "video",
    "视频笔记": "video",
    "2": "image",
    "image": "image",
    "normal": "image",
    "图文": "image",
    "图文笔记": "image",
    "普通笔记": "image",
}

_TIME_TAGS: dict[str, str] = {
    "0": "anytime",
    "all": "anytime",
    "anytime": "anytime",
    "不限": "anytime",
    "1": "day",
    "day": "day",
    "1d": "day",
    "24h": "day",
    "一天内": "day",
    "1天内": "day",
    "2": "week",
    "week": "week",
    "7d": "week",
    "一周内": "week",
    "1周内": "week",
    "7天内": "week",
    "3": "half_year",
    "half_year": "half_year",
    "half-year": "half_year",
    "180d": "half_year",
    "6m": "half_year",
    "半年内": "half_year",
    "6个月内": "half_year",
}


def _lookup_tag(raw: Any, mapping: dict[str, str]) -> str | None:
    if isinstance(raw, bool) or raw is None:
        return None
    key = str(raw).strip().lower()
    if not key:
        return None
    return mapping.get(key, f"unrecognized:{key}")


def verify_search_post_data(
    post_data: str,
    profile: KeywordProfile,
    *,
    expected_keyword: str | None = None,
) -> tuple[bool, dict[str, str]]:
    """核验 /search/notes 请求体 JSON 是否与目标关键词及排序、笔记类型、发布时间一致。"""
    if not isinstance(post_data, str) or not post_data.strip():
        return False, {}
    try:
        payload = json.loads(post_data)
    except ValueError:
        return False, {}
    if not isinstance(payload, dict):
        return False, {}

    if expected_keyword is not None:
        raw_kw = payload.get("keyword")
        actual_kw = (
            str(raw_kw or "").strip()
            if not isinstance(raw_kw, (dict, list, bool))
            else ""
        )
        if actual_kw != expected_keyword.strip():
            return False, {}

    filter_sort: str | None = None
    filter_type: str | None = None
    filter_time: str | None = None

    filters = payload.get("filters")
    if isinstance(filters, list):
        for entry in filters:
            if not isinstance(entry, dict):
                continue
            ftype = str(get(entry, "type", "filter_type") or "").strip().lower()
            tags = entry.get("tags")
            first_tag = tags[0] if isinstance(tags, list) and tags else get(entry, "tag", "value")
            if ftype in ("sort_type", "sort", "sort_by"):
                filter_sort = _lookup_tag(first_tag, _SORT_TAGS)
            elif ftype in ("filter_note_type", "note_type"):
                filter_type = _lookup_tag(first_tag, _NOTE_TYPE_TAGS)
            elif ftype in ("filter_note_time", "note_time", "publish_time"):
                filter_time = _lookup_tag(first_tag, _TIME_TAGS)

    flat_sort: str | None = None
    for k in ("sort", "sort_type", "sortBy"):
        if k in payload and payload[k] not in (None, ""):
            flat_sort = _lookup_tag(payload[k], _SORT_TAGS)
            break

    flat_type: str | None = None
    for k in ("note_type", "noteType"):
        if k in payload and payload[k] not in (None, ""):
            flat_type = _lookup_tag(payload[k], _NOTE_TYPE_TAGS)
            break

    flat_time: str | None = None
    for k in ("publish_time", "note_time", "filter_note_time", "time_range"):
        if k in payload and payload[k] not in (None, ""):
            flat_time = _lookup_tag(payload[k], _TIME_TAGS)
            break

    # 2026 新版请求往往保留平铺默认字段 sort="general", note_type=0，真实条件在 filters 数组里
    detected_sort = filter_sort if filter_sort is not None else flat_sort
    detected_type = filter_type if filter_type is not None else flat_type
    detected_time = filter_time if filter_time is not None else flat_time

    applied: dict[str, str] = {}
    if detected_sort and not detected_sort.startswith("unrecognized:"):
        applied["sort_by"] = detected_sort
    elif detected_sort is None and profile.sort_by == "comprehensive":
        applied["sort_by"] = "comprehensive"

    if detected_type and not detected_type.startswith("unrecognized:"):
        applied["note_type"] = detected_type
    elif detected_type is None and profile.note_type == "all":
        applied["note_type"] = "all"

    if detected_time and not detected_time.startswith("unrecognized:"):
        applied["publish_time"] = detected_time
    elif detected_time is None and profile.publish_time == "anytime":
        applied["publish_time"] = "anytime"

    if profile.sort_by == "comprehensive":
        sort_ok = detected_sort in (None, "comprehensive")
    else:
        sort_ok = detected_sort == profile.sort_by

    if profile.note_type == "all":
        type_ok = detected_type in (None, "all")
    else:
        type_ok = detected_type == profile.note_type

    if profile.publish_time == "anytime":
        time_ok = detected_time in (None, "anytime")
    else:
        time_ok = detected_time == profile.publish_time

    return bool(sort_ok and type_ok and time_ok), applied
