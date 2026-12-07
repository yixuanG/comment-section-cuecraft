"""Slice 2 离线单元测试：姐妹项目 social-listening-pipeline 只读挂接（MCP stdio & SQLite v4）。"""

from __future__ import annotations

import sqlite3
import sys
import textwrap
from pathlib import Path

import pytest

from comment_section_cuecraft.config import Config, ConfigError, SocialListeningIntegration
from comment_section_cuecraft.errors import CuecraftError
from comment_section_cuecraft.integrations.social_listening import (
    FallbackSocialListeningProvider,
    MCPSocialListeningProvider,
    SQLiteSocialListeningProvider,
    build_knowledge_provider,
    normalize_query,
)
from comment_section_cuecraft.interfaces import NullKnowledgeProvider


def _create_synthetic_sl_db(db_path: Path, *, user_version: int = 4) -> None:
    """按 social-listening-pipeline Schema v4 构造合成测试库。"""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE creators (
                platform   TEXT NOT NULL,
                creator_id TEXT NOT NULL,
                name       TEXT NOT NULL DEFAULT '',
                followers  INTEGER,
                url        TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (platform, creator_id)
            );
            CREATE TABLE videos (
                platform         TEXT NOT NULL,
                video_id         TEXT NOT NULL,
                url              TEXT NOT NULL,
                title            TEXT NOT NULL DEFAULT '',
                creator_id       TEXT NOT NULL DEFAULT '',
                published_at     INTEGER,
                duration_seconds REAL,
                likes            INTEGER,
                comments_count   INTEGER,
                favorites        INTEGER,
                shares           INTEGER,
                views            INTEGER,
                raw_json         TEXT NOT NULL DEFAULT '{}',
                audio_path       TEXT NOT NULL DEFAULT '',
                first_run_id     INTEGER,
                PRIMARY KEY (platform, video_id)
            );
            CREATE TABLE comments (
                platform     TEXT NOT NULL,
                video_id     TEXT NOT NULL,
                comment_id   TEXT NOT NULL,
                text         TEXT NOT NULL,
                likes        INTEGER,
                published_at INTEGER,
                author_name  TEXT NOT NULL DEFAULT '',
                parent_id    TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (platform, video_id, comment_id)
            );
            CREATE TABLE search_text (
                platform   TEXT NOT NULL,
                video_id   TEXT NOT NULL,
                field      TEXT NOT NULL,
                comment_id TEXT NOT NULL DEFAULT '',
                text       TEXT NOT NULL,
                PRIMARY KEY (platform, video_id, field, comment_id)
            ) WITHOUT ROWID;
            """
        )
        conn.execute(
            "INSERT INTO creators VALUES ('bilibili', 'up1', '申论拆题姐', 52000, 'https://space.bilibili.com/1')"
        )
        conn.execute(
            "INSERT INTO creators VALUES ('xiaohongshu', 'u2', '某笔记博主', 800, '')"
        )
        # 视频 1：逐字稿正文命中「申论a卷」（测试汉字换行与全角大小写归一化）
        conn.execute(
            """INSERT INTO videos (platform, video_id, url, title, creator_id, published_at, likes)
               VALUES ('bilibili', 'BV1evid', 'https://www.bilibili.com/video/BV1evid',
                       '2026省考冲刺复盘', 'up1', 1764547200, 320)"""
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('bilibili', 'BV1evid', 'title', '', ?)",
            (normalize_query("2026省考冲刺复盘"),),
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('bilibili', 'BV1evid', 'transcript', '', ?)",
            (normalize_query("今天重点拆解申\n论Ａ卷归纳概括三大高频失分点"),),
        )
        conn.execute(
            """INSERT INTO comments VALUES (
                   'bilibili', 'BV1evid', 'cm1',
                   '请问在职备考申论A卷每天练几道题合适？', 19, 1764550000, '路人甲', ''
               )"""
        )

        # 视频 2：仅小红书话题标签命中（应标为「仅线索」且排在正文证据之后）
        tag_only_caption = "日常打卡学习记录 #申论a卷[话题]#"
        conn.execute(
            """INSERT INTO videos (platform, video_id, url, title, creator_id, published_at, likes)
               VALUES ('xiaohongshu', 'xhs_lead', 'https://www.xiaohongshu.com/explore/xhs_lead',
                       '日常打卡', 'u2', 1764547200, 999)"""
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('xiaohongshu', 'xhs_lead', 'caption', '', ?)",
            (normalize_query(tag_only_caption),),
        )
        conn.execute(f"PRAGMA user_version={user_version}")
        conn.commit()
    finally:
        conn.close()


def _write_fake_mcp_server(script_path: Path) -> Path:
    """编写真实 Python 子进程假 MCP Server：灌入 256KB stderr 验证防死锁并校验握手。"""
    code = textwrap.dedent(
        """\
        from __future__ import annotations
        import json
        import os
        import sys
        import time

        mode = sys.argv[1] if len(sys.argv) > 1 else "structured"
        # 向 stderr 刷入大量日志（超过 64KB 管道缓冲），未排空 stderr 将直接死锁
        sys.stderr.write("diagnostic-stderr-line-" * 12000 + "\\n")
        sys.stderr.flush()

        if mode == "hang":
            time.sleep(10.0)
            sys.exit(0)

        stage = "init"
        for raw in sys.stdin.buffer:
            line = raw.decode("utf-8").strip()
            if not line:
                continue
            msg = json.loads(line)
            method = msg.get("method")
            if stage == "init":
                if method != "initialize" or "id" not in msg:
                    err_obj = {"code": -32600, "message": "expected initialize"}
                    resp = {"jsonrpc": "2.0", "id": msg.get("id"), "error": err_obj}
                    sys.stdout.write(json.dumps(resp) + "\\n")
                    sys.stdout.flush()
                    sys.exit(1)
                stage = "wait_notified"
                resp = {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "fake-social-listening", "version": "0.1.0"},
                    },
                }
                sys.stdout.write(json.dumps(resp) + "\\n")
                sys.stdout.flush()
            elif stage == "wait_notified":
                if method != "notifications/initialized" or "id" in msg:
                    sys.exit(2)
                stage = "ready"
            elif stage == "ready":
                if method != "tools/call":
                    sys.exit(3)
                params = msg["params"]
                tname = params["name"]
                targs = params.get("arguments") or {}
                if mode == "tool_error":
                    err_c = [{"type": "text", "text": "模拟资料库未建库错误"}]
                    result = {"isError": True, "content": err_c}
                elif tname == "search_videos":
                    payload = {
                        "query": targs["query"],
                        "matched_videos": 1,
                        "results": [
                            {
                                "platform": targs.get("platform") or "bilibili",
                                "video_id": "BV1mcp",
                                "title": "MCP通道命中视频",
                                "url": "https://www.bilibili.com/video/BV1mcp",
                                "creator": "公考测评君",
                                "published": "2026-12-01",
                                "evidence": "正文证据",
                                "hits": [{"source": "逐字稿", "snippet": "…命中关键句…"}],
                            }
                        ],
                    }
                    text_json = json.dumps(payload, ensure_ascii=False)
                    if mode == "text_fallback":
                        result = {"content": [{"type": "text", "text": text_json}]}
                    else:
                        result = {
                            "content": [{"type": "text", "text": text_json}],
                            "structuredContent": payload,
                        }
                elif tname == "topic_brief":
                    payload = {"query": targs["query"], "evidence_videos": 3, "top_videos": []}
                    text_json = json.dumps(payload, ensure_ascii=False)
                    result = {
                        "content": [{"type": "text", "text": text_json}],
                        "structuredContent": payload,
                    }
                else:
                    err_c = [{"type": "text", "text": f"unknown tool {tname}"}]
                    result = {"isError": True, "content": err_c}

                resp = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\\n")
                sys.stdout.flush()
        """
    )
    script_path.write_text(code, encoding="utf-8")
    return script_path


def test_build_knowledge_provider_routing(tmp_path: Path) -> None:
    base_kwargs = {"data_dir": tmp_path / "d", "skills_dir": tmp_path / "s"}

    cfg_off = Config(**base_kwargs, social_listening=SocialListeningIntegration(enabled=False))
    assert isinstance(build_knowledge_provider(cfg_off), NullKnowledgeProvider)

    cfg_both = Config(
        **base_kwargs,
        social_listening=SocialListeningIntegration(
            enabled=True,
            mcp_command=(sys.executable, "-V"),
            db_path=str(tmp_path / "sl.db"),
        ),
    )
    both_provider = build_knowledge_provider(cfg_both)
    assert isinstance(both_provider, FallbackSocialListeningProvider)
    assert isinstance(both_provider.primary, MCPSocialListeningProvider)
    assert isinstance(both_provider.fallback, SQLiteSocialListeningProvider)

    cfg_mcp_only = Config(
        **base_kwargs,
        social_listening=SocialListeningIntegration(
            enabled=True,
            mcp_command=(sys.executable, "-V"),
            db_path="",
        ),
    )
    assert isinstance(build_knowledge_provider(cfg_mcp_only), MCPSocialListeningProvider)

    cfg_sqlite = Config(
        **base_kwargs,
        social_listening=SocialListeningIntegration(
            enabled=True,
            mcp_command=(),
            db_path=str(tmp_path / "sl.db"),
        ),
    )
    assert isinstance(build_knowledge_provider(cfg_sqlite), SQLiteSocialListeningProvider)

    cfg_empty = Config(
        **base_kwargs,
        social_listening=SocialListeningIntegration(enabled=True),
    )
    with pytest.raises(ConfigError, match="mcp_command"):
        build_knowledge_provider(cfg_empty)


def test_mcp_social_listening_provider_handshake_stderr_drain_and_errors(
    tmp_path: Path,
) -> None:
    fake_server = _write_fake_mcp_server(tmp_path / "fake_mcp_server.py")

    # 1. structuredContent 主路径 + 256KB stderr 排空防死锁 + 完整握手校验
    p_struct = MCPSocialListeningProvider((sys.executable, str(fake_server), "structured"))
    ev_list = p_struct.search_evidence("申论", platform="bilibili", limit=5)
    assert len(ev_list) == 1
    ev = ev_list[0]
    assert ev.item_id == "BV1mcp"
    assert ev.platform == "bilibili"
    assert ev.creator == "公考测评君"
    assert ev.published == "2026-12-01"
    assert ev.evidence_level == "正文证据"
    assert ev.hits == [("逐字稿", "…命中关键句…")]

    brief = p_struct.topic_brief("申论")
    assert brief is not None and brief["evidence_videos"] == 3

    # 2. 无 structuredContent 时退回解析 content[0].text JSON
    p_fallback = MCPSocialListeningProvider((sys.executable, str(fake_server), "text_fallback"))
    ev_fb = p_fallback.search_evidence("申论")
    assert len(ev_fb) == 1 and ev_fb[0].item_id == "BV1mcp"

    # 3. isError == True 抛 CuecraftError
    p_err = MCPSocialListeningProvider((sys.executable, str(fake_server), "tool_error"))
    with pytest.raises(CuecraftError, match="未建库"):
        p_err.search_evidence("申论")

    # 4. 子进程挂起超时清理
    p_hang = MCPSocialListeningProvider(
        (sys.executable, str(fake_server), "hang"), timeout_seconds=0.4
    )
    with pytest.raises(CuecraftError, match="超时"):
        p_hang.search_evidence("申论")


def test_sqlite_social_listening_provider_v4_search_and_version_lock(
    tmp_path: Path,
) -> None:
    # 校验 normalize_query 与姐妹项目 preprocess.normalize_text 语义一致
    assert normalize_query("  申\n论Ａ卷\n\n第 1 套 ") == "申论a卷\n\n第 1 套"

    v4_db = tmp_path / "sl_v4.db"
    _create_synthetic_sl_db(v4_db, user_version=4)

    provider = SQLiteSocialListeningProvider(v4_db)
    assert provider.readonly_uri.endswith("?mode=ro")
    assert "immutable" not in provider.readonly_uri

    # 用带全角字母与汉字间换行的查询检索，正文证据排在仅话题标签线索前面
    results = provider.search_evidence("申\r\n论Ａ卷", limit=5)
    assert len(results) == 2
    assert results[0].item_id == "BV1evid"
    assert results[0].evidence_level == "正文证据"
    assert results[0].creator == "申论拆题姐"
    assert results[0].published == "2025-12-01"
    assert results[0].hits[0][0] == "逐字稿"

    assert results[1].item_id == "xhs_lead"
    assert results[1].evidence_level == "仅线索"
    assert "仅话题标签" in results[1].hits[0][0]

    # 按平台过滤
    only_xhs = provider.search_evidence("申论a卷", platform="xiaohongshu", limit=5)
    assert [r.item_id for r in only_xhs] == ["xhs_lead"]

    # topic_brief 兜底统计（与真实 MCP topic_brief 完整字段契约对齐）
    brief = provider.topic_brief("申论A卷")
    assert brief is not None
    assert brief["evidence_videos"] == 1
    assert brief["filtered_out_videos"] == 0
    assert brief["lead_only_videos"] == 1
    assert brief["by_platform"] == {"B站": 1}
    assert brief["by_month"] == {"2025-12": 1}
    assert brief["unknown_creator_videos"] == 0
    assert brief["creators"] == [
        {
            "platform_name": "B站",
            "creator": "申论拆题姐",
            "videos": 1,
            "best_likes": 320,
            "best_title": "2026省考冲刺复盘",
            "best_url": "https://www.bilibili.com/video/BV1evid",
        }
    ]
    assert len(brief["top_videos"]) == 1
    tv0 = brief["top_videos"][0]
    for required_v_key in (
        "platform_name",
        "platform",
        "video_id",
        "title",
        "url",
        "creator",
        "published",
        "duration_seconds",
        "likes",
        "comments_count",
        "favorites",
        "shares",
        "matched_in",
        "areas",
        "compilation",
        "opening",
    ):
        assert required_v_key in tv0
    assert tv0["platform_name"] == "B站"
    assert tv0["matched_in"] == ["逐字稿"]
    assert len(brief["audience_questions"]) == 1
    assert brief["questions_total"] == 1
    assert "申论（总体）" in brief["questions_by_area"] or "备考规划" in brief["questions_by_area"]
    assert "视频里说的考试资讯" in brief["note"]

    # 确认实例未持有任何常驻连接属性
    assert not any(isinstance(v, sqlite3.Connection) for v in vars(provider).values())

    # Schema v3 与 Schema v5 均必须严格拒绝并抛 CuecraftError
    for bad_ver in (3, 5):
        bad_db = tmp_path / f"sl_v{bad_ver}.db"
        _create_synthetic_sl_db(bad_db, user_version=bad_ver)
        bad_provider = SQLiteSocialListeningProvider(bad_db)
        with pytest.raises(CuecraftError, match="user_version == 4"):
            bad_provider.search_evidence("申论")


def test_topic_brief_full_contract_question_dedup_and_mcp_to_sqlite_fallback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    v4_db = tmp_path / "sl_full_v4.db"
    _create_synthetic_sl_db(v4_db, user_version=4)

    # 补充 transcripts 表、无博主证据视频、超长视频及跨视频同平台重复提问（不同标点与大小写）
    conn = sqlite3.connect(v4_db)
    try:
        conn.execute(
            """CREATE TABLE transcripts (
                   platform TEXT NOT NULL,
                   video_id TEXT NOT NULL,
                   text     TEXT NOT NULL,
                   PRIMARY KEY (platform, video_id)
               )"""
        )
        conn.execute(
            "INSERT INTO transcripts VALUES "
            "('bilibili', 'BV1evid', '大家好，今天用三分钟拆解申论A卷小题的找点顺序。')"
        )
        # 第二条同平台未知博主低赞证据视频，挂更高赞同义提问（扫描全量证据视频且去重留高赞）
        conn.execute(
            """INSERT INTO videos (
                   platform, video_id, url, title, creator_id, published_at,
                   duration_seconds, likes, comments_count, favorites, shares
               ) VALUES (
                   'bilibili', 'BV2unk', 'https://www.bilibili.com/video/BV2unk',
                   '申论A卷考前速记', '', NULL, 720.0, 5, 12, 8, 2
               )"""
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('bilibili', 'BV2unk', 'title', '', ?)",
            (normalize_query("申论A卷考前速记"),),
        )
        conn.execute(
            """INSERT INTO comments VALUES (
                   'bilibili', 'BV2unk', 'cm_dup_high',
                   '请问在职备考申论a卷每天练几道题合适', 88, 1764560000, '高赞追问者', ''
               )"""
        )
        # 第三条不同平台（抖音）的同一提问：不跨平台合并，应独立保留
        conn.execute(
            """INSERT INTO videos (
                   platform, video_id, url, title, creator_id, published_at, duration_seconds, likes
               ) VALUES (
                   'douyin', 'dy_01', 'https://www.douyin.com/video/dy_01',
                   '申论A卷三步法', '', 1767225600, 180.0, 50
               )"""
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('douyin', 'dy_01', 'title', '', ?)",
            (normalize_query("申论A卷三步法"),),
        )
        conn.execute(
            """INSERT INTO comments VALUES (
                   'douyin', 'dy_01', 'cm_dy_1',
                   '请问在职备考申论A卷每天练几道题合适？', 15, 1767226000, '抖音考生', ''
               )"""
        )
        conn.commit()
    finally:
        conn.close()

    sqlite_provider = SQLiteSocialListeningProvider(v4_db)
    brief = sqlite_provider.topic_brief("申论A卷", top_videos=1, max_minutes=5)
    assert brief is not None
    # BV2unk (12 分钟 > max_minutes=5) 被过滤，剩余 BV1evid (duration None 保留) + dy_01
    assert brief["evidence_videos"] == 2
    assert brief["filtered_out_videos"] == 1
    assert brief["unknown_creator_videos"] == 1
    assert brief["by_platform"] == {"B站": 1, "抖音": 1}
    assert brief["by_month"] == {"2025-12": 1, "2026-01": 1}
    assert len(brief["top_videos"]) == 1
    assert brief["top_videos"][0]["opening"] == "大家好，今天用三分钟拆解申论A卷小题的找点顺序。"

    # 不加 max_minutes：同平台 B 站两条同义提问去重保留 88 赞，抖音同问题独立保留 -> 共 2 条
    full_brief = sqlite_provider.topic_brief("申论A卷", top_videos=1)
    assert full_brief is not None
    assert full_brief["evidence_videos"] == 3
    assert full_brief["unknown_creator_videos"] == 2
    assert full_brief["by_month"]["日期不详"] == 1
    assert full_brief["questions_total"] == 2
    bili_q = [q for q in full_brief["audience_questions"] if q["platform"] == "bilibili"]
    douyin_q = [q for q in full_brief["audience_questions"] if q["platform"] == "douyin"]
    assert len(bili_q) == 1 and bili_q[0]["likes"] == 88 and bili_q[0]["video_id"] == "BV2unk"
    assert len(douyin_q) == 1 and douyin_q[0]["likes"] == 15

    # 双通道主备降级：MCP 正常时走 MCP；抛 CuecraftError 时写 stderr 告警并自动降级 SQLite
    fake_server = _write_fake_mcp_server(tmp_path / "fake_mcp_fallback.py")
    cfg_ok = Config(
        data_dir=tmp_path / "d1",
        skills_dir=tmp_path / "s1",
        social_listening=SocialListeningIntegration(
            enabled=True,
            mcp_command=(sys.executable, str(fake_server), "structured"),
            db_path=str(v4_db),
        ),
    )
    fb_ok = build_knowledge_provider(cfg_ok)
    assert isinstance(fb_ok, FallbackSocialListeningProvider)
    mcp_hits = fb_ok.search_evidence("申论A卷")
    assert len(mcp_hits) == 1 and mcp_hits[0].source == "social-listening-mcp"
    assert capsys.readouterr().err == ""

    cfg_broken_mcp = Config(
        data_dir=tmp_path / "d2",
        skills_dir=tmp_path / "s2",
        social_listening=SocialListeningIntegration(
            enabled=True,
            mcp_command=(sys.executable, str(fake_server), "tool_error"),
            db_path=str(v4_db),
        ),
    )
    fb_degrade = build_knowledge_provider(cfg_broken_mcp)
    degraded_hits = fb_degrade.search_evidence("申论A卷", limit=5)
    err_s = capsys.readouterr().err
    assert "降级" in err_s and "MCP" in err_s
    assert any(
        h.source == "social-listening-sqlite" and h.item_id == "BV1evid"
        for h in degraded_hits
    )

    degraded_brief = fb_degrade.topic_brief("申论A卷")
    err_b = capsys.readouterr().err
    assert "topic_brief" in err_b and "降级" in err_b
    assert degraded_brief is not None and degraded_brief["evidence_videos"] == 3

    # 参数边界对齐：max_minutes=0 必抛 CuecraftError；limit=51 截断上限 50
    with pytest.raises(CuecraftError, match="max_minutes"):
        sqlite_provider.topic_brief("申论A卷", max_minutes=0)
    with pytest.raises(CuecraftError, match="top_videos"):
        sqlite_provider.topic_brief("申论A卷", top_videos=0)
    assert len(sqlite_provider.search_evidence("申论A卷", limit=51)) <= 50
