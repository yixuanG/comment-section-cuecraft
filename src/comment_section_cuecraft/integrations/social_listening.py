"""姐妹项目 social-listening-pipeline 的只读知识源挂接（MCP stdio 主通道 + SQLite v4 只读兜底）。"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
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
_FIELD_NAMES = {"title": "标题", "caption": "平台文案", "transcript": "逐字稿", "comment": "评论"}
_CHINA_TZ = timezone(timedelta(hours=8))
_EVIDENCE_LABEL = "正文证据"
_LEAD_LABEL = "仅线索"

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


def _short_title(text: str, limit: int = 80) -> str:
    line = " ".join((text or "").split())
    return line if len(line) <= limit else line[:limit] + "…"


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
    ) -> dict[str, Any] | None:
        if not normalize_query(query):
            return None
        if platform is not None and platform not in _SL_PLATFORMS:
            return None
        args: dict[str, Any] = {"query": query}
        if platform is not None:
            args["platform"] = platform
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

        with self._open_ro() as conn:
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

        def _has_body_evidence(entry: dict[str, Any]) -> bool:
            return any(
                f in ("title", "caption", "transcript") and not tag_only
                for f, _lbl, _snip, tag_only in entry["raw_hits"]
            )

        grouped.sort(key=lambda entry: not _has_body_evidence(entry))

        out: list[EvidenceSnippet] = []
        for entry in grouped[:limit]:
            level = _EVIDENCE_LABEL if _has_body_evidence(entry) else _LEAD_LABEL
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
    ) -> dict[str, Any] | None:
        norm_q = normalize_query(query)
        if not norm_q:
            return None
        if platform is not None and platform not in _SL_PLATFORMS:
            return None

        matched = self.search_evidence(query, platform=platform, limit=500)
        evidence_items = [m for m in matched if m.evidence_level == _EVIDENCE_LABEL]
        lead_only_count = len(matched) - len(evidence_items)
        if not evidence_items:
            return {
                "query": query,
                "evidence_videos": 0,
                "lead_only_videos": lead_only_count,
                "top_videos": [],
                "audience_questions": [],
            }

        top_videos: list[dict[str, Any]] = []
        questions: list[dict[str, Any]] = []
        with self._open_ro() as conn:
            video_rows: list[sqlite3.Row] = []
            for item in evidence_items:
                v_row = conn.execute(
                    """SELECT v.platform, v.video_id, v.title, v.url, v.published_at, v.likes,
                              COALESCE(c.name, '') AS creator
                       FROM videos v
                       LEFT JOIN creators c ON c.platform=v.platform AND c.creator_id=v.creator_id
                       WHERE v.platform=? AND v.video_id=?""",
                    (item.platform, item.item_id),
                ).fetchone()
                if v_row is not None:
                    video_rows.append(v_row)

            ranked = sorted(
                video_rows,
                key=lambda r: (
                    r["likes"] is None,
                    -(r["likes"] or 0),
                    r["platform"],
                    r["video_id"],
                ),
            )[:10]
            for r in ranked:
                top_videos.append(
                    {
                        "platform": str(r["platform"]),
                        "video_id": str(r["video_id"]),
                        "title": _short_title(str(r["title"] or "")),
                        "url": str(r["url"] or ""),
                        "creator": str(r["creator"] or ""),
                        "published": _format_published(r["published_at"]),
                        "likes": r["likes"],
                    }
                )

            # 提取热门观众提问（若存在 comments 表）
            has_comments = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='comments'"
                ).fetchone()
                is not None
            )
            if has_comments:
                for r in ranked:
                    c_rows = conn.execute(
                        """SELECT text, likes FROM comments
                           WHERE platform=? AND video_id=? AND length(text) >= 6
                           ORDER BY likes IS NULL, likes DESC LIMIT 10""",
                        (r["platform"], r["video_id"]),
                    ).fetchall()
                    for c in c_rows:
                        txt = " ".join(str(c["text"]).split())
                        if 6 <= len(txt) <= 200 and _QUESTION_RE.search(txt):
                            questions.append(
                                {
                                    "question": txt,
                                    "likes": c["likes"],
                                    "platform": str(r["platform"]),
                                    "video_id": str(r["video_id"]),
                                    "url": str(r["url"] or ""),
                                }
                            )
                        if len(questions) >= 15:
                            break
                    if len(questions) >= 15:
                        break

        return {
            "query": query,
            "evidence_videos": len(evidence_items),
            "lead_only_videos": lead_only_count,
            "top_videos": top_videos,
            "audience_questions": questions,
        }


def build_knowledge_provider(cfg: Config) -> KnowledgeProvider:
    """按配置构建只读知识源：未开启返空实现；开启时优先 MCP，其次 SQLite v4，均未配置报错。"""
    sl = cfg.social_listening
    if not sl.enabled:
        return NullKnowledgeProvider()
    if sl.mcp_command:
        return MCPSocialListeningProvider(sl.mcp_command)
    if sl.db_path.strip():
        return SQLiteSocialListeningProvider(Path(sl.db_path).expanduser())
    raise ConfigError(
        "配置文件已启用 [social_listening]（enabled = true），但未提供 mcp_command 或 db_path"
    )
