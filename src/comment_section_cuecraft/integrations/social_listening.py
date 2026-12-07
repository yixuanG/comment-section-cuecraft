"""姐妹项目 social-listening-pipeline 的只读知识源挂接（MCP stdio 主通道 + SQLite v4 只读兜底）。"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .. import __version__, runner
from ..config import Config, ConfigError
from ..errors import CuecraftError
from ..interfaces import KnowledgeProvider, NullKnowledgeProvider
from ..models import EvidenceSnippet

_SL_PLATFORMS = ("bilibili", "douyin", "xiaohongshu", "channels")
_PLATFORM_NAMES = {
    "bilibili": "B站",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "channels": "视频号",
}
_FIELD_NAMES = {"title": "标题", "caption": "平台文案", "transcript": "逐字稿", "comment": "评论"}
_CHINA_TZ = timezone(timedelta(hours=8))
_EVIDENCE_LABEL = "正文证据"
_LEAD_LABEL = "仅线索"
_UNVERIFIED_NOTE = "视频里说的考试资讯、数据是博主的说法，没有经过核实。"
_OPENING_CHARS = 120
_AREA_OPENING_CHARS = 300
_BATCH_SIZE = 500

_WHITESPACE_RE = re.compile(r"\s+")
_PARAGRAPH_SEP = "\N{PARAGRAPH SEPARATOR}"
_LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\v\f\x1c-\x1e\x85\N{LINE SEPARATOR}]")

_XHS_TAG = r"#[^#\n]+?\[话题\]#"
_TAG_GROUPS = {
    "xiaohongshu": re.compile(rf"(?:{_XHS_TAG}\s*)+"),
    "douyin": re.compile(r"(?:#\w+\s*)+"),
}
_TITLE_TAG_GROUPS = {
    **_TAG_GROUPS,
    "xiaohongshu": re.compile(rf"(?:{_XHS_TAG}\s*)*#[^#\n]*\Z|(?:{_XHS_TAG}\s*)+"),
}
_QUESTION_RE = re.compile(
    r"[?？]|怎么|如何|吗|能不能|可不可以|有没有|求问|请问|哪个|哪些|多少|是不是|要不要|该不该|咋"
)
_COMPILATION_RE = re.compile(
    r"全\s*\d+\s*[集节讲期]|\d+\s*集全|全集|系统课|课程合集|全套课"
)
_EXAM_AREAS: list[tuple[str, re.Pattern[str]]] = [
    (name, re.compile(words))
    for name, words in [
        ("行测·言语理解", r"言语|片段阅读|逻辑填空|选词填空|语句排序|成语|主旨题"),
        (
            "行测·数量关系",
            r"数量关系|数学运算|工程问题|行程问题|排列组合|概率题|概率问题|数字推理|数资",
        ),
        (
            "行测·判断推理",
            r"判断推理|图形推理|图推|定义判断|类比推理|逻辑判断|逻辑题|翻译推理",
        ),
        ("行测·资料分析", r"资料分析|资料题|增长率|增长量|比重|速算|数资"),
        ("行测·常识和政治理论", r"常识|政治理论|时政"),
        ("行测（总体）", r"行测"),
        ("申论·归纳概括", r"归纳概括|概括题|总括词|要点概括"),
        ("申论·综合分析", r"综合分析"),
        ("申论·提出对策", r"提出对策|对策题|写对策"),
        ("申论·公文写作", r"贯彻执行|公文|应用文|情况汇报|倡议书|讲话稿"),
        ("申论·大作文", r"大作文|文章写作|议论文"),
        ("申论（总体）", r"申论"),
        ("面试", r"面试|结构化|无领导|半结构"),
        (
            "备考规划",
            r"备考|规划|零基础|小白|刷题|题量|备考计划|学习计划|复习|提速|正确率",
        ),
        (
            "选岗和考情",
            r"选岗|岗位|进面|分数线|报名人数|招录|竞争比|多少分|几分(?!钟)|报班|课程",
        ),
    ]
]


def _is_han(char: str) -> bool:
    return char == "〇" or unicodedata.name(char, "").startswith(
        ("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-")
    )


def normalize_query(text: str) -> str:
    """与姐妹项目 preprocess.normalize_text 严格一致：NFKC + casefold + 汉字间去单换行。"""
    norm = unicodedata.normalize("NFKC", text or "").casefold().strip()

    def _replace_ws(match: re.Match[str]) -> str:
        ws = match.group()
        lines = _LINE_BREAK_RE.findall(ws)
        if len(lines) > 1 or _PARAGRAPH_SEP in ws:
            return "\n\n"
        if (
            lines
            and match.start() > 0
            and match.end() < len(norm)
            and _is_han(norm[match.start() - 1])
            and _is_han(norm[match.end()])
        ):
            return ""
        return " "

    return _WHITESPACE_RE.sub(_replace_ws, norm)


def _format_published(ts: int | None) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), _CHINA_TZ).strftime("%Y-%m-%d")
    except (OverflowError, OSError, TypeError, ValueError):
        return ""


def _date_or_none(ts: int | None) -> str | None:
    formatted = _format_published(ts)
    return formatted if formatted else None


def _short_title(text: str, limit: int = 80) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[:limit] + "…"


def _opening(text: str | None) -> str | None:
    if not text:
        return None
    line = " ".join(text.split())
    return line[:_OPENING_CHARS] + ("…" if len(line) > _OPENING_CHARS else "")


def _exam_areas(text: str) -> list[str]:
    hits = [name for name, pattern in _EXAM_AREAS if pattern.search(text)]
    for subject in ("行测", "申论"):
        if any(h.startswith(subject + "·") for h in hits):
            hits = [h for h in hits if h != f"{subject}（总体）"]
    return hits


def _question_key(text: str) -> str:
    return normalize_query(text).rstrip("?？!！。，,.~～ ")


def _batched(
    conn: sqlite3.Connection,
    sql: str,
    keys: list[tuple[str, str]],
) -> Iterator[sqlite3.Row]:
    by_platform: dict[str, list[str]] = {}
    for plat, vid in keys:
        by_platform.setdefault(plat, []).append(vid)
    for plat, ids in by_platform.items():
        for i in range(0, len(ids), _BATCH_SIZE):
            chunk = ids[i : i + _BATCH_SIZE]
            marks = ",".join("?" * len(chunk))
            yield from conn.execute(sql.format(ids=marks), [plat, *chunk])


def _extract_tool_error_text(result: dict[str, Any]) -> str:
    content = result.get("content")
    if isinstance(content, list):
        texts = [
            str(item.get("text") or "").strip()
            for item in content
            if isinstance(item, dict) and str(item.get("text") or "").strip()
        ]
        if texts:
            return " ".join(texts)
    return "未知工具错误"


def _map_mcp_results_to_snippets(payload: dict[str, Any]) -> list[EvidenceSnippet]:
    raw_results = payload.get("results")
    if not isinstance(raw_results, list):
        return []
    snippets: list[EvidenceSnippet] = []
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        hits: list[tuple[str, str]] = []
        for h in item.get("hits") or []:
            if isinstance(h, dict):
                hits.append((str(h.get("source") or ""), str(h.get("snippet") or "")))
        snippets.append(
            EvidenceSnippet(
                source="social-listening-mcp",
                item_id=str(item.get("video_id") or ""),
                platform=str(item.get("platform") or ""),
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                creator=str(item.get("creator") or ""),
                published=str(item.get("published") or ""),
                evidence_level=str(item.get("evidence") or item.get("evidence_level") or ""),
                hits=hits,
            )
        )
    return snippets


class MCPSocialListeningProvider:
    """主通道：通过 MCP stdio（按行分隔 JSON-RPC 2.0）只读调用姐妹项目工具。"""

    def __init__(
        self,
        mcp_command: Sequence[str],
        *,
        timeout_seconds: float = 15.0,
    ) -> None:
        cmd = tuple(str(x) for x in mcp_command if str(x).strip())
        if not cmd:
            raise ConfigError("MCPSocialListeningProvider 需要非空的 mcp_command")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        self._command = cmd
        self._timeout = timeout_seconds

    def _call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            proc = runner.spawn(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as e:
            raise CuecraftError(
                f"无法启动 social-listening MCP 子进程（{self._command[0]}）：{e}"
            ) from e

        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None

        stderr_parts: list[bytes] = []
        stderr_captured = 0

        def _drain_stderr() -> None:
            nonlocal stderr_captured
            assert proc.stderr is not None
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    if stderr_captured < 8192:
                        take = chunk[: 8192 - stderr_captured]
                        stderr_parts.append(take)
                        stderr_captured += len(take)
            except OSError:
                pass

        drain_thread = threading.Thread(
            target=_drain_stderr, name="cuecraft-mcp-stderr", daemon=True
        )
        drain_thread.start()

        timed_out = threading.Event()

        def _on_timeout() -> None:
            timed_out.set()
            runner.cleanup_proc(proc)

        watchdog = threading.Timer(self._timeout, _on_timeout)
        watchdog.daemon = True
        watchdog.start()

        def _stderr_tail() -> str:
            raw = b"".join(stderr_parts).decode("utf-8", errors="replace").strip()
            return f"（stderr: {raw[:240]}）" if raw else ""

        def _send_line(msg: dict[str, Any]) -> None:
            assert proc.stdin is not None
            line = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except OSError as e:
                if timed_out.is_set():
                    raise CuecraftError(
                        f"调用 social-listening MCP 工具 {tool_name} 超时（>{self._timeout}s）"
                    ) from e
                raise CuecraftError(
                    f"向 social-listening MCP 发送请求失败：{e}{_stderr_tail()}"
                ) from e

        def _read_response(expected_id: int) -> dict[str, Any]:
            assert proc.stdout is not None
            while True:
                raw_line = proc.stdout.readline()
                if not raw_line:
                    if timed_out.is_set():
                        raise CuecraftError(
                            f"调用 social-listening MCP 工具 {tool_name} 超时（>{self._timeout}s）"
                        )
                    raise CuecraftError(
                        "social-listening MCP 子进程意外结束"
                        f"（等待 id={expected_id} 响应）{_stderr_tail()}"
                    )
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                try:
                    msg = json.loads(text_line)
                except json.JSONDecodeError as e:
                    raise CuecraftError(
                        f"social-listening MCP 返回非 JSON 行：{text_line[:160]!r}"
                    ) from e
                if not isinstance(msg, dict):
                    raise CuecraftError("social-listening MCP 返回的顶层消息不是 JSON 对象")
                if "id" not in msg:
                    # 忽略服务端可能发出的通知消息
                    continue
                if msg.get("id") != expected_id:
                    if msg.get("id") is None and "error" in msg:
                        raise CuecraftError(f"social-listening MCP 协议错误：{msg['error']}")
                    continue
                if "error" in msg:
                    err = msg["error"]
                    raise CuecraftError(f"social-listening MCP RPC 错误：{err}")
                result = msg.get("result")
                if not isinstance(result, dict):
                    raise CuecraftError("social-listening MCP 响应缺少合法的 result 对象")
                return result

        try:
            _send_line(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {
                            "name": "comment-section-cuecraft",
                            "version": __version__,
                        },
                    },
                }
            )
            _read_response(1)

            _send_line(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/initialized",
                }
            )

            _send_line(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": tool_name,
                        "arguments": arguments,
                    },
                }
            )
            tool_res = _read_response(2)
        finally:
            watchdog.cancel()
            for stream in (proc.stdin, proc.stdout):
                try:
                    stream.close()
                except OSError:
                    pass
            runner.cleanup_proc(proc)
            try:
                proc.stderr.close()
            except OSError:
                pass
            drain_thread.join(timeout=1.0)

        if tool_res.get("isError"):
            err_txt = _extract_tool_error_text(tool_res)
            raise CuecraftError(f"social-listening MCP 工具 {tool_name} 返回错误：{err_txt}")

        structured = tool_res.get("structuredContent")
        if isinstance(structured, dict):
            return structured

        content_list = tool_res.get("content")
        if isinstance(content_list, list) and content_list:
            first = content_list[0]
            if isinstance(first, dict) and isinstance(first.get("text"), str):
                try:
                    parsed = json.loads(first["text"])
                except json.JSONDecodeError as e:
                    raise CuecraftError(
                        f"social-listening MCP 工具 {tool_name} 的 content[0].text 不是合法 JSON"
                    ) from e
                if isinstance(parsed, dict):
                    return parsed

        raise CuecraftError(f"social-listening MCP 工具 {tool_name} 返回结果无法解析为对象")

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]:
        if limit <= 0 or not normalize_query(query):
            return []
        if platform is not None and platform not in _SL_PLATFORMS:
            return []
        args: dict[str, Any] = {
            "query": query,
            "limit": min(max(1, limit), 50),
        }
        if platform is not None:
            args["platform"] = platform
        payload = self._call_tool("search_videos", args)
        return _map_mcp_results_to_snippets(payload)[:limit]

    def topic_brief(
        self,
        query: str,
        *,
        platform: str | None = None,
        top_videos: int | None = None,
        questions: int | None = None,
        max_minutes: int | None = None,
    ) -> dict[str, Any] | None:
        if not normalize_query(query):
            return None
        if platform is not None and platform not in _SL_PLATFORMS:
            return None
        args: dict[str, Any] = {"query": query}
        if platform is not None:
            args["platform"] = platform
        if top_videos is not None:
            args["top_videos"] = top_videos
        if questions is not None:
            args["questions"] = questions
        if max_minutes is not None:
            args["max_minutes"] = max_minutes
        return self._call_tool("topic_brief", args)


def _compute_hit(platform: str, field: str, text: str, norm_q: str) -> tuple[str, str, bool]:
    """与姐妹项目 search._hit 一致：识别是否仅命中话题标签并截取命中上下文。"""
    first = pos = text.index(norm_q)
    width = len(norm_q)
    tags = {"title": _TITLE_TAG_GROUPS, "caption": _TAG_GROUPS}.get(field, {}).get(platform)
    if tags is not None:
        for tag in tags.finditer(text):
            if pos < tag.start():
                break
            if pos + width <= tag.end():
                pos = text.find(norm_q, tag.end() - width + 1)
                if pos == -1:
                    break
    tag_only = pos == -1
    if tag_only:
        pos = first
    start = max(0, pos - 32)
    end = pos + width + 32
    snippet = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    source_label = _FIELD_NAMES.get(field, field) + ("（仅话题标签）" if tag_only else "")
    return source_label, snippet, tag_only


def _validate_brief_int(
    value: int | None, name: str, default: int, low: int, high: int
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise CuecraftError(f"{name} 必须是整数")
    if value < low or value > high:
        raise CuecraftError(f"{name} 必须在 {low} 到 {high} 之间，收到：{value}")
    return value


def _validate_max_minutes(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise CuecraftError("max_minutes 必须是整数")
    if value < 1 or value > 600:
        raise CuecraftError(f"max_minutes 必须在 1 到 600 之间，收到：{value}")
    return value


class SQLiteSocialListeningProvider:
    """兜底通道：即连即关只读访问姐妹项目 SQLite 库（file:<resolved_path>?mode=ro，锁定 v4）。"""

    def __init__(self, db_path: Path | str) -> None:
        raw = str(db_path).strip()
        if not raw:
            raise ConfigError("SQLiteSocialListeningProvider 需要非空的 db_path")
        self._db_path = Path(raw).expanduser()

    @property
    def readonly_uri(self) -> str:
        resolved = self._db_path.expanduser().resolve()
        return f"{resolved.as_uri()}?mode=ro"

    @contextmanager
    def _open_ro(self) -> Iterator[sqlite3.Connection]:
        resolved = self._db_path.expanduser().resolve()
        if not resolved.is_file():
            raise CuecraftError(f"找不到 social-listening SQLite 数据库：{resolved}")
        uri = f"{resolved.as_uri()}?mode=ro"
        assert "immutable" not in uri
        try:
            conn = sqlite3.connect(uri, uri=True)
        except sqlite3.Error as e:
            raise CuecraftError(
                f"无法以只读模式打开 social-listening 数据库（{resolved}）：{e}"
            ) from e
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            version_row = conn.execute("PRAGMA user_version").fetchone()
            version = int(version_row[0]) if version_row is not None else 0
            if version != 4:
                raise CuecraftError(
                    "social-listening 数据库 schema 版本不兼容："
                    f"要求 PRAGMA user_version == 4，实际为 {version}"
                )
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _search_grouped(
        conn: sqlite3.Connection,
        norm_q: str,
        platform: str | None,
    ) -> list[dict[str, Any]]:
        platform_clause = "AND platform = :platform" if platform is not None else ""
        sql = f"""
            WITH matches AS (
                SELECT platform, video_id, field, MIN(comment_id) AS comment_id
                FROM search_text
                WHERE instr(text, :query) > 0 {platform_clause}
                GROUP BY platform, video_id, field
            )
            SELECT v.platform, v.video_id, v.title, v.url, v.published_at,
                   COALESCE(c.name, '') AS creator_name,
                   m.field, s.text
            FROM matches m
            JOIN videos v ON v.platform = m.platform AND v.video_id = m.video_id
            LEFT JOIN creators c ON c.platform = v.platform AND c.creator_id = v.creator_id
            JOIN search_text s ON s.platform = m.platform
                              AND s.video_id = m.video_id
                              AND s.field = m.field
                              AND s.comment_id = m.comment_id
            ORDER BY v.platform, v.video_id,
                     CASE m.field
                         WHEN 'title' THEN 1
                         WHEN 'caption' THEN 2
                         WHEN 'transcript' THEN 3
                         ELSE 4
                     END
        """
        rows = conn.execute(sql, {"query": norm_q, "platform": platform}).fetchall()

        grouped: list[dict[str, Any]] = []
        title_norm: str | None = None
        for r in rows:
            plat = str(r["platform"])
            vid = str(r["video_id"])
            field = str(r["field"])
            text = str(r["text"])
            if not grouped or (plat, vid) != (grouped[-1]["platform"], grouped[-1]["video_id"]):
                grouped.append(
                    {
                        "platform": plat,
                        "video_id": vid,
                        "title": _short_title(str(r["title"] or "")),
                        "url": str(r["url"] or ""),
                        "creator": str(r["creator_name"] or ""),
                        "published": _format_published(r["published_at"]),
                        "raw_hits": [],
                    }
                )
                title_norm = None
            if field == "title":
                title_norm = text
            elif field == "caption" and text == title_norm:
                continue
            source_label, snippet, tag_only = _compute_hit(plat, field, text, norm_q)
            grouped[-1]["raw_hits"].append((field, source_label, snippet, tag_only))

        for entry in grouped:
            entry["has_body_evidence"] = any(
                f in ("title", "caption", "transcript") and not tag_only
                for f, _lbl, _snip, tag_only in entry["raw_hits"]
            )

        grouped.sort(key=lambda entry: not entry["has_body_evidence"])
        return grouped

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]:
        norm_q = normalize_query(query)
        if limit <= 0 or not norm_q:
            return []
        if platform is not None and platform not in _SL_PLATFORMS:
            return []
        capped_limit = min(max(1, limit), 50)

        with self._open_ro() as conn:
            grouped = self._search_grouped(conn, norm_q, platform)

        out: list[EvidenceSnippet] = []
        for entry in grouped[:capped_limit]:
            level = _EVIDENCE_LABEL if entry["has_body_evidence"] else _LEAD_LABEL
            hits = [(lbl, snip) for _f, lbl, snip, _tag_only in entry["raw_hits"]]
            out.append(
                EvidenceSnippet(
                    source="social-listening-sqlite",
                    item_id=entry["video_id"],
                    platform=entry["platform"],
                    title=entry["title"],
                    url=entry["url"],
                    creator=entry["creator"],
                    published=entry["published"],
                    evidence_level=level,
                    hits=hits,
                )
            )
        return out

    def topic_brief(
        self,
        query: str,
        *,
        platform: str | None = None,
        top_videos: int | None = None,
        questions: int | None = None,
        max_minutes: int | None = None,
    ) -> dict[str, Any] | None:
        norm_q = normalize_query(query)
        if not norm_q:
            return None
        if platform is not None and platform not in _SL_PLATFORMS:
            return None

        top_n = _validate_brief_int(top_videos, "top_videos", 10, 1, 30)
        question_n = _validate_brief_int(questions, "questions", 15, 0, 50)
        max_min = _validate_max_minutes(max_minutes)

        with self._open_ro() as conn:
            matched = self._search_grouped(conn, norm_q, platform)
            evidence = [entry for entry in matched if entry["has_body_evidence"]]
            sources: dict[tuple[str, str], list[str]] = {
                (entry["platform"], entry["video_id"]): [
                    _FIELD_NAMES.get(f, f)
                    for f, _lbl, _snip, tag_only in entry["raw_hits"]
                    if not tag_only
                ]
                for entry in evidence
            }

            rows: dict[tuple[str, str], sqlite3.Row] = {}
            if sources:
                for row in _batched(
                    conn,
                    """SELECT v.platform, v.video_id, v.title, v.url, v.published_at,
                              v.duration_seconds, v.likes, v.comments_count, v.favorites,
                              v.shares, COALESCE(c.name, '') AS creator,
                              COALESCE(v.creator_id, '') AS creator_id
                       FROM videos v
                       LEFT JOIN creators c
                         ON c.platform=v.platform AND c.creator_id=v.creator_id
                       WHERE v.platform=? AND v.video_id IN ({ids})""",
                    list(sources),
                ):
                    raw_title = str(row["title"] or "")
                    dur = row["duration_seconds"]
                    if max_min is not None and (
                        _COMPILATION_RE.search(raw_title)
                        or (dur is not None and dur > max_min * 60)
                    ):
                        continue
                    rows[(str(row["platform"]), str(row["video_id"]))] = row

            ranked = sorted(
                rows.values(),
                key=lambda v: (
                    v["likes"] is None,
                    -(v["likes"] or 0),
                    v["platform"],
                    v["video_id"],
                ),
            )[:top_n]

            has_transcripts = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='transcripts'"
                ).fetchone()
                is not None
            )
            openings: dict[tuple[str, str], str] = {}
            if has_transcripts and ranked:
                for t in _batched(
                    conn,
                    f"""SELECT platform, video_id,
                               substr(text, 1, {_AREA_OPENING_CHARS * 2}) AS head
                        FROM transcripts
                        WHERE platform=? AND video_id IN ({{ids}})""",
                    [(str(v["platform"]), str(v["video_id"])) for v in ranked],
                ):
                    if t["head"] is not None:
                        openings[(str(t["platform"]), str(t["video_id"]))] = str(t["head"])

            top_out: list[dict[str, Any]] = []
            for v in ranked:
                plat = str(v["platform"])
                vid = str(v["video_id"])
                raw_title = str(v["title"] or "")
                head = openings.get((plat, vid))
                top_out.append(
                    {
                        "platform_name": _PLATFORM_NAMES.get(plat, plat),
                        "platform": plat,
                        "video_id": vid,
                        "title": _short_title(raw_title),
                        "url": str(v["url"] or ""),
                        "creator": str(v["creator"] or ""),
                        "published": _date_or_none(v["published_at"]),
                        "duration_seconds": v["duration_seconds"],
                        "likes": v["likes"],
                        "comments_count": v["comments_count"],
                        "favorites": v["favorites"],
                        "shares": v["shares"],
                        "matched_in": sources.get((plat, vid), []),
                        "areas": _exam_areas(raw_title + " " + (head or "")[:_AREA_OPENING_CHARS]),
                        "compilation": bool(_COMPILATION_RE.search(raw_title)),
                        "opening": _opening(head),
                    }
                )

            creators: dict[tuple[str, str], dict[str, Any]] = {}
            unknown_creator_videos = 0
            for v in rows.values():
                creator_name = str(v["creator"] or "")
                if not creator_name:
                    unknown_creator_videos += 1
                    continue
                plat = str(v["platform"])
                creator_id = str(v["creator_id"] or "")
                key = (plat, creator_id or creator_name)
                c_entry = creators.get(key)
                if c_entry is None:
                    c_entry = creators[key] = {
                        "platform_name": _PLATFORM_NAMES.get(plat, plat),
                        "creator": creator_name,
                        "videos": 0,
                        "best_likes": v["likes"],
                        "best_title": _short_title(str(v["title"] or "")),
                        "best_url": str(v["url"] or ""),
                    }
                elif v["likes"] is not None and (
                    c_entry["best_likes"] is None or v["likes"] > c_entry["best_likes"]
                ):
                    c_entry["best_likes"] = v["likes"]
                    c_entry["best_title"] = _short_title(str(v["title"] or ""))
                    c_entry["best_url"] = str(v["url"] or "")
                c_entry["videos"] += 1

            creator_list = sorted(
                creators.values(),
                key=lambda c: (
                    -c["videos"],
                    c["best_likes"] is None,
                    -(c["best_likes"] or 0),
                    c["creator"],
                ),
            )[:15]

            timeline: dict[str, int] = {}
            by_platform: dict[str, int] = {}
            for v in rows.values():
                plat = str(v["platform"])
                month = (_date_or_none(v["published_at"]) or "")[:7] or "日期不详"
                timeline[month] = timeline.get(month, 0) + 1
                pname = _PLATFORM_NAMES.get(plat, plat)
                by_platform[pname] = by_platform.get(pname, 0) + 1

            has_comments = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comments'"
                ).fetchone()
                is not None
            )
            best_questions: dict[
                tuple[str, str],
                tuple[tuple[bool, int], int | None, str, sqlite3.Row],
            ] = {}
            if rows and has_comments:
                for c in _batched(
                    conn,
                    """SELECT platform, video_id, text, likes FROM comments
                       WHERE platform=? AND video_id IN ({ids}) AND length(text) >= 6""",
                    list(rows),
                ):
                    txt = " ".join(str(c["text"] or "").split())
                    if not 6 <= len(txt) <= 200 or not _QUESTION_RE.search(txt):
                        continue
                    plat = str(c["platform"])
                    vid = str(c["video_id"])
                    qkey = (plat, _question_key(txt))
                    likes_val = c["likes"]
                    rank = (likes_val is None, -(likes_val or 0))
                    if qkey not in best_questions or rank < best_questions[qkey][0]:
                        best_questions[qkey] = (rank, likes_val, txt, rows[(plat, vid)])

            candidates = sorted(best_questions.values(), key=lambda b: (b[0], b[2]))
            questions_out = [
                {
                    "question": txt,
                    "likes": likes_val,
                    "areas": _exam_areas(txt),
                    "under_video": _short_title(str(v["title"] or ""), 40),
                    "url": str(v["url"] or ""),
                    "platform_name": _PLATFORM_NAMES.get(
                        str(v["platform"]), str(v["platform"])
                    ),
                    "platform": str(v["platform"]),
                    "video_id": str(v["video_id"]),
                    "creator": str(v["creator"] or ""),
                    "published": _date_or_none(v["published_at"]),
                }
                for _rank, likes_val, txt, v in candidates[:question_n]
            ]

            area_counts: dict[str, int] = {}
            for _rank, _likes, txt, _v in candidates:
                for area in _exam_areas(txt) or ["其他"]:
                    area_counts[area] = area_counts.get(area, 0) + 1
            area_order = [name for name, _ in _EXAM_AREAS] + ["其他"]

            note = (
                "视频只算标题、文案或逐字稿里讲到这个词的；只在话题标签或评论里出现的不算。"
                "点赞数只在同一平台内可比，平台没给的留空；跨平台时按平台分开看，或者传platform。"
                "观众提问是按问号和「怎么」「有没有」等说法挑出来的，不是全部评论。"
                "areas是按关键词归的类，可能有漏有错。opening为空表示这条没有逐字稿。"
                + _UNVERIFIED_NOTE
            )
            if not rows and evidence:
                note = (
                    f"有{len(evidence)}条视频在正文里讲到这个词，但都超过{max_min}分钟或是整套课程合集，"
                    "被max_minutes筛掉了：去掉max_minutes再看。" + note
                )
            elif not rows:
                note = "没有视频在正文里讲到这个词：换更短、更具体的说法再试。" + note

            return {
                "query": query,
                "evidence_videos": len(rows),
                "filtered_out_videos": len(evidence) - len(rows),
                "lead_only_videos": len(matched) - len(evidence),
                "by_platform": by_platform,
                "top_videos": top_out,
                "creators": creator_list,
                "unknown_creator_videos": unknown_creator_videos,
                "by_month": dict(sorted(timeline.items())),
                "audience_questions": questions_out,
                "questions_total": len(candidates),
                "questions_by_area": {
                    a: area_counts[a] for a in area_order if a in area_counts
                },
                "note": note,
            }


class FallbackSocialListeningProvider:
    """主备双通道只读知识源：优先调用 MCP，遇 CuecraftError 打印告警并自动降级到 SQLite v4。"""

    def __init__(
        self,
        primary: KnowledgeProvider,
        fallback: KnowledgeProvider,
    ) -> None:
        self.primary = primary
        self.fallback = fallback

    def search_evidence(
        self,
        query: str,
        *,
        platform: str | None = None,
        limit: int = 5,
    ) -> list[EvidenceSnippet]:
        try:
            return self.primary.search_evidence(query, platform=platform, limit=limit)
        except CuecraftError as e:
            print(
                f"警告：social-listening 主通道（MCP）检索失败，自动降级至 SQLite 只读通道：{e}",
                file=sys.stderr,
            )
            return self.fallback.search_evidence(query, platform=platform, limit=limit)

    def topic_brief(
        self,
        query: str,
        *,
        platform: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        try:
            return self.primary.topic_brief(query, platform=platform, **kwargs)  # type: ignore[call-arg]
        except CuecraftError as e:
            print(
                f"警告：social-listening 主通道（MCP）topic_brief 失败，"
                f"自动降级至 SQLite 只读通道：{e}",
                file=sys.stderr,
            )
            return self.fallback.topic_brief(query, platform=platform, **kwargs)  # type: ignore[call-arg]


def build_knowledge_provider(cfg: Config) -> KnowledgeProvider:
    """按配置构建只读知识源：未开启返空；同时配置返主备双通道；否则按单通道构建。"""
    sl = cfg.social_listening
    if not sl.enabled:
        return NullKnowledgeProvider()
    has_mcp = bool(sl.mcp_command)
    has_db = bool(sl.db_path.strip())
    if has_mcp and has_db:
        return FallbackSocialListeningProvider(
            MCPSocialListeningProvider(sl.mcp_command),
            SQLiteSocialListeningProvider(Path(sl.db_path).expanduser()),
        )
    if has_mcp:
        return MCPSocialListeningProvider(sl.mcp_command)
    if has_db:
        return SQLiteSocialListeningProvider(Path(sl.db_path).expanduser())
    raise ConfigError(
        "配置文件已启用 [social_listening]（enabled = true），但未提供 mcp_command 或 db_path"
    )
