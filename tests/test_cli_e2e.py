"""全量 CLI 端到端集成测试与跨模块离线联调验证。"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from comment_section_cuecraft import cli, collect, config, db, vision, workbench
from comment_section_cuecraft.errors import RiskControl, ToolMissing
from comment_section_cuecraft.integrations.social_listening import normalize_query
from comment_section_cuecraft.llm_client import Completion, LLMClient
from comment_section_cuecraft.models import (
    Cue,
    CueComment,
    CueImage,
    CueRef,
    FetchedCue,
    NoteAccess,
    Observation,
    SearchBatch,
)
from comment_section_cuecraft.sources import xiaohongshu

# 最小合法 1x1 GIF 字节（仅动态写入 tmp_path 或内存流，不落入代码仓库）
TINY_GIF_BYTES = (
    b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!"
    b"\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00"
    b"\x00\x02\x02D\x01\x00;"
)


def _write_test_config(
    tmp_path: Path,
    *,
    kaobian_mode: str = "observe",
    sl_enabled: bool = False,
    sl_db_path: Path | None = None,
) -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    example = (repo_root / "config.example.toml").read_text(encoding="utf-8")
    data_dir = tmp_path / "cuecraft-data"
    skills_dir = tmp_path / "cuecraft-skills"

    text = (
        example.replace(
            'data_dir = "~/comment-section-cuecraft-data"',
            f'data_dir = "{data_dir.as_posix()}"',
        )
        .replace(
            'skills_dir = "~/comment-section-cuecraft-data/skills"',
            f'skills_dir = "{skills_dir.as_posix()}"',
        )
        .replace(
            'base_url = ""',
            'base_url = "http://127.0.0.1:9/v1"',
        )
        .replace(
            'model = ""',
            'model = "offline-test-model"',
        )
    )
    if kaobian_mode != "observe":
        text = text.replace(
            '[profiles."考编"]\nslug = "kaobian"\nmode = "observe"',
            f'[profiles."考编"]\nslug = "kaobian"\nmode = "{kaobian_mode}"',
            1,
        )
    if sl_enabled:
        text = text.replace("\nenabled = false", "\nenabled = true", 1)
    if sl_db_path is not None:
        text = text.replace('\ndb_path = ""', f'\ndb_path = "{sl_db_path.as_posix()}"', 1)

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(text, encoding="utf-8")
    return cfg_path


def _create_synthetic_sl_v4_db(db_path: Path) -> None:
    """构造离线合成的 social-listening-pipeline Schema v4 SQLite 库。"""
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
            "INSERT INTO creators VALUES "
            "('bilibili', 'up1', '申论拆题姐', 52000, 'https://space.bilibili.com/1')"
        )
        conn.execute(
            """INSERT INTO videos (
                   platform, video_id, url, title, creator_id, published_at, likes
               ) VALUES (
                   'bilibili', 'BV1evid', 'https://www.bilibili.com/video/BV1evid',
                   '2026省考申论拆题复盘', 'up1', 1764547200, 320
               )"""
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('bilibili', 'BV1evid', 'title', '', ?)",
            (normalize_query("2026省考申论拆题复盘"),),
        )
        conn.execute(
            "INSERT INTO search_text VALUES ('bilibili', 'BV1evid', 'transcript', '', ?)",
            (normalize_query("本节详细拆解省考申论A卷冲刺阶段小题圈词与大作文时间分配方法"),),
        )
        conn.execute("PRAGMA user_version=4")
        conn.commit()
    finally:
        conn.close()


@contextlib.contextmanager
def _running_workbench(
    cfg: config.Config,
) -> Iterator[tuple[workbench.WorkbenchServer, str, str]]:
    srv = workbench.make_server(
        cfg,
        port=0,
        draft_callback=cli.build_workbench_draft_callback(),
    )
    assert isinstance(srv, workbench.WorkbenchServer)
    port = int(srv.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(f"{base_url}/", headers={"Host": f"127.0.0.1:{port}"})
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            html_text = resp.read().decode("utf-8")
        m = re.search(r'<meta name="cuecraft-token" content="([^"]+)">', html_text)
        assert m is not None, "工作台首页未注入 cuecraft-token meta"
        yield srv, base_url, m.group(1)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=3.0)


def _workbench_post(
    base_url: str,
    token: str,
    route: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    host = base_url.removeprefix("http://")
    req = urllib.request.Request(
        f"{base_url}{route}",
        data=raw,
        method="POST",
        headers={
            "Host": host,
            "Origin": base_url,
            "Content-Type": "application/json",
            "X-Cuecraft-Token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8")
        err.close()
        return int(err.code), json.loads(body)


def test_e2e_init_profiles_import_cue_and_status(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)

    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    assert cfg.db_path.is_file()
    assert cfg.skills_dir.is_dir()
    assert cfg.skill_history_dir.is_dir()
    capsys.readouterr()

    assert cli.main(["--config", str(cfg_path), "profiles"]) == 0
    prof_out = capsys.readouterr().out
    assert "kaobian" in prof_out
    assert "liuxue-zexiao" in prof_out
    assert "bailing-ai" in prof_out

    # 空参数导入返回 1
    assert cli.main(["--config", str(cfg_path), "import-cue", "--profile", "liuxue-zexiao"]) == 1
    capsys.readouterr()

    note_id = "690000000000000000000011"
    xhs_url = f"https://www.xiaohongshu.com/explore/{note_id}?xsec_token=T1&xsec_source=pc_search"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "留学择校",
                "--title",
                "SIM课程怎么选",
                "--body",
                "DIB和DAC哪个更容易拿高分？",
                "--url",
                xhs_url,
                "--image-text",
                "图1：SIM Diploma 课程大纲",
                "--image-text",
                "图2：考核比重说明",
                "--author",
                "择校求助同学",
                "--comment",
                "最简单是DMS",
                "--comment",
                "DAC财报计算多",
            ]
        )
        == 0
    )
    imp_out = capsys.readouterr().out
    assert f"xiaohongshu/{note_id}" in imp_out
    assert "新入队" in imp_out

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        detail = db.get_cue_detail(conn, "liuxue-zexiao", "xiaohongshu", note_id)
        assert detail is not None
        assert "xsec_token" not in detail["cue"]["url"]
        assert [img["ocr_text"] for img in detail["images"]] == [
            "图1：SIM Diploma 课程大纲",
            "图2：考核比重说明",
        ]
        assert [c["text"] for c in detail["comments"]] == ["最简单是DMS", "DAC财报计算多"]
        acc = conn.execute(
            "SELECT xsec_token FROM note_access WHERE platform='xiaohongshu' AND note_id=?",
            (note_id,),
        ).fetchone()
        assert acc is not None and acc["xsec_token"] == "T1"
        db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 3600, "测试风控冷却")

    assert cli.main(["--config", str(cfg_path), "status"]) == 0
    st_out = capsys.readouterr().out
    assert "线索总数：1（待处理 1）" in st_out
    assert "留学择校(liuxue-zexiao): 1" in st_out
    assert "当前生效冷却期：xiaohongshu" in st_out
    assert "测试风控冷却" in st_out


def test_e2e_stage1_observe_guardrails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)

    note_id = "690000000000000000000012"
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "liuxue-zexiao",
                "--title",
                "阶段1禁止起草测试",
                "--url",
                f"https://www.xiaohongshu.com/explore/{note_id}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    rc = cli.main(["--config", str(cfg_path), "draft", "--profile", "liuxue-zexiao"])
    assert rc == 2
    err_out = capsys.readouterr().err
    assert "阶段 1（observe 模式）禁止 AI 起草" in err_out

    with _running_workbench(cfg) as (_srv, base_url, token):
        status_code, data = _workbench_post(
            base_url,
            token,
            "/api/draft",
            {
                "profile_key": "liuxue-zexiao",
                "platform": "xiaohongshu",
                "note_id": note_id,
            },
        )
        assert status_code == 403
        assert "observe" in data["error"] or "禁止" in data["error"]


def test_e2e_full_closed_loop_observe_distill_rollback_assist_sl_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sl_db_path = tmp_path / "synthetic_sl_v4.db"
    _create_synthetic_sl_v4_db(sl_db_path)

    cfg_path = _write_test_config(tmp_path, kaobian_mode="observe", sl_enabled=False)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0

    # 无样本蒸馏应返回 1
    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 1
    capsys.readouterr()

    n_reply = "690000000000000000000021"
    n_skip = "690000000000000000000022"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "省考申论归纳概括总漏点",
                "--body",
                "每次对照参考答案都少两三个采分词，求拆题顺序",
                "--url",
                f"https://www.xiaohongshu.com/explore/{n_reply}",
                "--image-text",
                "申论A卷练习题批改截图",
            ]
        )
        == 0
    )
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "考编机构冲刺营限时报名",
                "--body",
                "内部押题包过领资料",
                "--url",
                f"https://www.xiaohongshu.com/explore/{n_skip}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 通过真实 HTTP 工作台提交人工回复正样本与跳过负样本
    with _running_workbench(cfg) as (_srv, base_url, token):
        code1, res1 = _workbench_post(
            base_url,
            token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": n_reply,
                "action": "reply",
                "client_action_id": "e2e-obs-reply-1",
                "human_reply": "先按自然段圈高频动宾短语，再把同义表述合并成主谓短句。",
                "human_note": "直接给三步动作，不讲空泛鼓励话",
            },
        )
        assert code1 == 200 and res1["status"] == "handed_off"

        code2, res2 = _workbench_post(
            base_url,
            token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": n_skip,
                "action": "skip",
                "client_action_id": "e2e-obs-skip-1",
                "skip_reason": "机构软广",
            },
        )
        assert code2 == 200 and res2["status"] == "skipped"

    v1_llm_out = (
        "=== SUMMARY ===\n"
        "首版考编答疑 Skill：提炼申论拆题口吻与软广跳过边界\n"
        "=== FILE: SKILL.md ===\n"
        "---\n"
        "name: kaobian\n"
        "description: 公考与事业编真实备考求助帖的专业克制答疑风格\n"
        "---\n"
        "# 考编答疑规范（v1）\n"
        "- 直接给可执行拆题步骤，不写寒暄套话，不留联系方式。\n"
        "- 遇到机构招生、免费领资料帖直接跳过。\n"
        "=== FILE: references/faq.md ===\n"
        "# 高频答疑要点\n"
        "- 归纳概括：先圈高频动宾短语，再同类合并（适用常规省考，以当年大纲为准）。\n"
    )
    v2_llm_out = (
        "=== SUMMARY ===\n"
        "第二版考编答疑 Skill：补充大作文与小题时间分配口径\n"
        "=== FILE: SKILL.md ===\n"
        "---\n"
        "name: kaobian\n"
        "description: 公考与事业编真实备考求助帖的专业克制答疑风格（v2）\n"
        "---\n"
        "# 考编答疑规范（v2）\n"
        "- 直接给可执行拆题步骤与时间分配建议，绝不打包票。\n"
    )
    draft_llm_out = (
        "参考B站博主申论拆题姐《2026省考申论拆题复盘》的拆解思路（原博主经验分享，待核实，具体要求以最新官方考试大纲为准）："
        "冲刺期建议小题控制在每道20分钟内先圈高频词合并，给大作文留足55分钟列提纲和成文。"
    )

    llm_queue = [v1_llm_out, v2_llm_out, draft_llm_out, draft_llm_out, draft_llm_out]
    captured_messages: list[list[dict[str, Any]]] = []

    def _fake_complete(
        self: LLMClient,
        messages: list[dict[str, Any]],
        *,
        vision: bool = False,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> Completion:
        captured_messages.append(messages)
        return Completion(content=llm_queue.pop(0), model="mock-distill-drafter")

    monkeypatch.setattr(LLMClient, "complete", _fake_complete)

    # 1. distill 只生成提案 #1，绝不污染 skills_dir，且打印 apply-skill 指引
    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 0
    distill_preview_out = capsys.readouterr().out
    assert "cold_start" in distill_preview_out
    assert "cuecraft apply-skill --profile kaobian --version 1" in distill_preview_out
    assert not (cfg.skills_dir / "kaobian" / "SKILL.md").exists()
    proposals = list((cfg.skill_history_dir / "kaobian" / "proposals").glob("*.md"))
    assert len(proposals) == 1
    assert len(captured_messages) == 1

    # 2. apply-skill --version 1：不重新调模型，原子落盘第一版 SKILL.md + references/faq.md
    assert (
        cli.main(
            ["--config", str(cfg_path), "apply-skill", "--profile", "kaobian", "--version", "1"]
        )
        == 0
    )
    apply_v1_out = capsys.readouterr().out
    assert "已应用落盘" in apply_v1_out
    assert len(captured_messages) == 1
    skill_md_file = cfg.skills_dir / "kaobian" / "SKILL.md"
    faq_file = cfg.skills_dir / "kaobian" / "references" / "faq.md"
    assert skill_md_file.is_file() and "考编答疑规范（v1）" in skill_md_file.read_text("utf-8")
    assert faq_file.is_file()

    # 首版无上一版备份，回滚应被安全拒绝
    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 1
    capsys.readouterr()

    # 3. 已有现役 Skill 时自动进入 diff 模式生成提案 #2，再通过 apply-skill 应用为 v2
    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 0
    distill_v2_out = capsys.readouterr().out
    assert "模式：diff" in distill_v2_out
    assert len(captured_messages) == 2
    assert (
        cli.main(
            ["--config", str(cfg_path), "apply-skill", "--profile", "kaobian", "--version", "2"]
        )
        == 0
    )
    capsys.readouterr()
    assert len(captured_messages) == 2
    v2_bytes = skill_md_file.read_bytes()
    assert "考编答疑规范（v2）" in v2_bytes.decode("utf-8")

    # 4. 人工篡改现役 SKILL.md 后默认拒绝回滚（防止误删手改内容）
    skill_md_file.write_text(v2_bytes.decode("utf-8") + "\n# 人工临时批注\n", encoding="utf-8")
    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 1
    tamper_err = capsys.readouterr().err
    assert "人工修改" in tamper_err
    assert "人工临时批注" in skill_md_file.read_text(encoding="utf-8")

    # 还原未篡改指纹后正常回滚到 v1（连同 references/faq.md 一并恢复）
    skill_md_file.write_bytes(v2_bytes)
    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 0
    rb_out = capsys.readouterr().out
    assert "已回滚 Skill" in rb_out
    assert "考编答疑规范（v1）" in skill_md_file.read_text(encoding="utf-8")
    assert faq_file.is_file()

    # 5. 切换 mode="assist" 并启用合成 social-listening SQLite v4 知识库后生成阶段 2 草稿
    cfg_path = _write_test_config(
        tmp_path,
        kaobian_mode="assist",
        sl_enabled=True,
        sl_db_path=sl_db_path,
    )
    assist_cfg = config.load(cfg_path)

    n_stage2 = "690000000000000000000023"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "省考申论A卷冲刺",
                "--body",
                "最后两周小题和大作文时间怎么分配更稳？",
                "--url",
                f"https://www.xiaohongshu.com/explore/{n_stage2}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # 再导入一条 manual 帖触发跨全平台 social-listening v4 只读证据检索
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "省考申论A卷冲刺",
                "--body",
                "手工粘贴求助：申论A卷冲刺小题和大作文时间分配求建议",
            ]
        )
        == 0
    )
    manual_imp_out = capsys.readouterr().out
    m_match = re.search(r"manual/(m_[0-9a-f]+)", manual_imp_out)
    assert m_match is not None
    manual_nid = m_match.group(1)

    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "draft",
                "--profile",
                "kaobian",
                "--note-id",
                manual_nid,
            ]
        )
        == 0
    )
    draft_out = capsys.readouterr().out
    assert f"manual/{manual_nid}" in draft_out

    last_prompt = json.dumps(captured_messages[-1], ensure_ascii=False)
    assert "考编答疑规范（v1）" in last_prompt
    assert "2026省考申论拆题复盘" in last_prompt
    assert "申论拆题姐" in last_prompt

    with contextlib.closing(db.connect(assist_cfg.db_path)) as conn:
        saved_draft = db.latest_draft(conn, "kaobian", "manual", manual_nid)
        assert saved_draft is not None
        assert "申论拆题姐" in saved_draft["draft_text"]
        ev_list = json.loads(saved_draft["evidence_json"])
        assert len(ev_list) == 1
        assert ev_list[0]["source"] == "social-listening-sqlite"
        assert ev_list[0]["item_id"] == "BV1evid"
        pc = conn.execute(
            "SELECT status FROM profile_cues WHERE profile_key='kaobian' AND note_id=?",
            (manual_nid,),
        ).fetchone()
        assert pc is not None and pc["status"] == "drafted"

    # 批量 draft（不传 --note-id）自动处理剩余 status='new' 的 n_stage2
    assert cli.main(["--config", str(cfg_path), "draft", "--profile", "kaobian"]) == 0
    batch_out = capsys.readouterr().out
    assert "成功 1 条" in batch_out

    # 验证阶段 2 工作台在线 /api/draft 回调返回序列化后的草稿与证据
    n_stage2_ui = "690000000000000000000024"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "省考申论A卷冲刺",
                "--body",
                "工作台在线起草回调验证",
                "--url",
                f"https://www.xiaohongshu.com/explore/{n_stage2_ui}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    with _running_workbench(assist_cfg) as (_srv, base_url, token):
        d_code, d_res = _workbench_post(
            base_url,
            token,
            "/api/draft",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": n_stage2_ui,
            },
        )
        assert d_code == 200
        assert d_res["cached"] is False
        assert "draft_id" in d_res["draft"]
        assert "申论拆题姐" in d_res["draft"]["draft_text"]
        assert isinstance(d_res["draft"]["evidence"], list)


def test_e2e_fetch_cooldown_clear_and_image_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 7200, "触发滑块验证码")

    @contextlib.contextmanager
    def _must_not_open_browser(_cfg: config.Config) -> Iterator[Any]:
        raise AssertionError("冷却期内未加 --force 绝不能启动浏览器")
        yield  # pragma: no cover

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _must_not_open_browser)
    assert cli.main(["--config", str(cfg_path), "fetch", "--profile", "kaobian"]) == 3
    cd_out = capsys.readouterr().out
    assert "冷却保护期" in cd_out

    # 清除冷却后允许运行采集并跑通 image_hook（安全下载缓存 + OCR 回写 + 初筛复评）
    assert (
        cli.main(["--config", str(cfg_path), "clear-cooldown", "--platform", "xiaohongshu"]) == 0
    )
    assert "已清除" in capsys.readouterr().out

    note_id = "690000000000000000000031"
    img_url = "https://sns-webpic-qc.xhscdn.com/20261207/test_cover.gif"

    class _FakeSource:
        platform = "xiaohongshu"

        def search(self, profile: Any, keyword: str, limit: int) -> SearchBatch:
            return SearchBatch(
                refs=[
                    CueRef(
                        platform="xiaohongshu",
                        note_id=note_id,
                        xsec_token="T3",
                        xsec_source="pc_search",
                        card_type="image",
                    )
                ],
                filter_verified=True,
                applied={"sort_by": "latest", "note_type": "all", "publish_time": "week"},
            )

        def fetch(self, ref: CueRef, *, comments_top_n: int = 20) -> FetchedCue:
            now = int(time.time())
            return FetchedCue(
                cue=Cue(
                    platform="xiaohongshu",
                    note_id=ref.note_id,
                    origin="www.xiaohongshu.com",
                    url=f"https://www.xiaohongshu.com/explore/{ref.note_id}",
                    note_type="image",
                    title="在职考编求助",
                    body="请帮忙看看封面图里的时间表合理吗？",
                    published_at=now - 600,
                    content_fetched_at=now,
                ),
                images=[CueImage(idx=0, url=img_url)],
                comments=[
                    CueComment(
                        platform="xiaohongshu",
                        note_id=ref.note_id,
                        comment_id="c100",
                        text="同问在职怎么排时间",
                        likes=2,
                    )
                ],
                access=NoteAccess(xsec_token="T3", xsec_source="pc_search", observed_at=now),
            )

    @contextlib.contextmanager
    def _fake_open_source(_cfg: config.Config) -> Iterator[_FakeSource]:
        yield _FakeSource()

    class _FakeImageResp(io.BytesIO):
        def geturl(self) -> str:
            return img_url

        def __enter__(self) -> _FakeImageResp:
            return self

        def __exit__(self, *exc: object) -> None:
            self.close()

    class _FakeOCRReader:
        name = "local"
        model = "mock-ocr"

        def read(self, paths: list[Path]) -> list[str]:
            assert all(p.is_file() for p in paths)
            return ["在职备考每日3小时行测申论计划表" for _ in paths]

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _fake_open_source)
    monkeypatch.setattr(
        vision,
        "_open_image_stream",
        lambda req, **kwargs: _FakeImageResp(TINY_GIF_BYTES),
    )
    monkeypatch.setattr(vision, "build_image_reader", lambda _cfg, **kw: _FakeOCRReader())

    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "fetch",
                "--profile",
                "kaobian",
                "--keyword",
                "在职考编 时间安排",
                "--limit",
                "5",
            ]
        )
        == 0
    )
    fetch_out = capsys.readouterr().out
    assert "发现 1" in fetch_out and "新增 1" in fetch_out and "入队 1" in fetch_out

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        img_row = conn.execute(
            """SELECT fetch_status, local_relpath, ocr_status, ocr_text
               FROM cue_images WHERE platform='xiaohongshu' AND note_id=? AND idx=0""",
            (note_id,),
        ).fetchone()
        assert img_row is not None
        assert img_row["fetch_status"] == "ok"
        assert img_row["local_relpath"] != ""
        assert img_row["ocr_status"] == "ok"
        assert img_row["ocr_text"] == "在职备考每日3小时行测申论计划表"


def test_e2e_read_images_backfill_ocr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    capsys.readouterr()

    note_id = "690000000000000000000041"
    note_img_dir = cfg.images_dir / "xiaohongshu" / note_id
    note_img_dir.mkdir(parents=True, exist_ok=True)
    cached_gif = note_img_dir / "0.gif"
    cached_gif.write_bytes(TINY_GIF_BYTES)
    relpath = cached_gif.relative_to(cfg.images_dir).as_posix()

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=note_id,
                origin="www.xiaohongshu.com",
                url=f"https://www.xiaohongshu.com/explore/{note_id}",
                note_type="image",
                title="配图待补跑OCR测试",
            ),
        )
        db.enqueue(conn, "liuxue-zexiao", "xiaohongshu", note_id)
        db.save_images(
            conn,
            "xiaohongshu",
            note_id,
            [
                CueImage(
                    idx=0,
                    url="https://sns-webpic-qc.xhscdn.com/a.gif",
                    local_relpath=relpath,
                    mime="image/gif",
                    bytes_size=len(TINY_GIF_BYTES),
                    fetch_status="ok",
                    ocr_status="pending",
                )
            ],
        )

    # 先验证缺少本机 OCR 工具时返回非零退出码并输出清晰中文提示
    class _MissingReader:
        name = "local"
        model = ""

        def read(self, paths: list[Path]) -> list[str]:
            raise ToolMissing("未检测到本机 OCR 引擎")

    monkeypatch.setattr(vision, "build_image_reader", lambda _cfg, **kw: _MissingReader())
    assert cli.main(["--config", str(cfg_path), "read-images", "--profile", "liuxue-zexiao"]) == 2
    assert "未检测到本机 OCR 引擎" in capsys.readouterr().err

    # 注入可用 mock reader 后成功补跑并回写 cue_images.ocr_text
    class _WorkingReader:
        name = "local"
        model = "mock-vision"

        def read(self, paths: list[Path]) -> list[str]:
            return ["补跑识别成功：新加坡SIM选课学分对比" for _ in paths]

    monkeypatch.setattr(vision, "build_image_reader", lambda _cfg, **kw: _WorkingReader())
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "read-images",
                "--platform",
                "xiaohongshu",
                "--note-id",
                note_id,
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "处理帖子 1 条" in out and "成功识别图片 1 张" in out

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        row = conn.execute(
            """SELECT ocr_status, ocr_text, ocr_model FROM cue_images
               WHERE platform='xiaohongshu' AND note_id=? AND idx=0""",
            (note_id,),
        ).fetchone()
        assert row is not None
        assert row["ocr_status"] == "ok"
        assert row["ocr_text"] == "补跑识别成功：新加坡SIM选课学分对比"
        assert row["ocr_model"] == "mock-vision"


def test_e2e_verify_visibility_and_risk_control_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    capsys.readouterr()

    # 无待抽检记录时直接返回 0 且不开浏览器
    @contextlib.contextmanager
    def _no_browser(_cfg: config.Config) -> Iterator[Any]:
        raise AssertionError("无待抽检记录时不应打开浏览器")
        yield  # pragma: no cover

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _no_browser)
    assert cli.main(["--config", str(cfg_path), "verify-visibility"]) == 0
    capsys.readouterr()

    note1 = "690000000000000000000051"
    note2 = "690000000000000000000052"
    now = int(time.time())
    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        for nid in (note1, note2):
            db.upsert_cue(
                conn,
                Cue(
                    platform="xiaohongshu",
                    note_id=nid,
                    origin="www.xiaohongshu.com",
                    url=f"https://www.xiaohongshu.com/explore/{nid}",
                    title=f"抽检测试帖 {nid[-2:]}",
                ),
            )
            db.save_access(conn, "xiaohongshu", nid, NoteAccess("T5", "pc_search", now))
            db.enqueue(conn, "kaobian", "xiaohongshu", nid)

        obs1_id = db.record_observation(
            conn,
            Observation(
                profile_key="kaobian",
                platform="xiaohongshu",
                note_id=note1,
                action="reply",
                phase="observe",
                client_action_id="vis-obs-1",
                human_reply="选岗建议优先核对专业目录与近三年进面线。",
            ),
        )
        obs2_id = db.record_observation(
            conn,
            Observation(
                profile_key="kaobian",
                platform="xiaohongshu",
                note_id=note2,
                action="reply",
                phase="observe",
                client_action_id="vis-obs-2",
                human_reply="在职备考先把真题套卷拆到工作日晚上。",
            ),
        )
        d1_id = int(
            conn.execute(
                "SELECT delivery_id FROM deliveries WHERE obs_id=?", (obs1_id,)
            ).fetchone()["delivery_id"]
        )
        d2_id = int(
            conn.execute(
                "SELECT delivery_id FROM deliveries WHERE obs_id=?", (obs2_id,)
            ).fetchone()["delivery_id"]
        )

    class _VisibleCheckerSource:
        def check_comment_visibility(
            self,
            ref: CueRef,
            target_text: str,
            *,
            expected_comment_id: str = "",
        ) -> tuple[str, str, float]:
            assert ref.note_id == note1
            assert ref.xsec_token == "T5"
            assert expected_comment_id == ""
            assert "进面线" in target_text
            return "visible", "cm_visible_01", 0.98

    @contextlib.contextmanager
    def _open_visible(_cfg: config.Config) -> Iterator[_VisibleCheckerSource]:
        yield _VisibleCheckerSource()

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _open_visible)
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "verify-visibility",
                "--delivery-id",
                str(d1_id),
            ]
        )
        == 0
    )
    vis_out = capsys.readouterr().out
    assert "公开可见 1" in vis_out

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        chk = conn.execute(
            "SELECT checker, result, matched_comment_id, similarity "
            "FROM visibility_checks WHERE delivery_id=?",
            (d1_id,),
        ).fetchone()
        assert chk is not None
        assert chk["checker"] == "small_account"
        assert chk["result"] == "visible"
        assert chk["matched_comment_id"] == "cm_visible_01"
        assert chk["similarity"] == pytest.approx(0.98)
        deliv_status = conn.execute(
            "SELECT status FROM deliveries WHERE delivery_id=?", (d1_id,)
        ).fetchone()["status"]
        assert deliv_status == "publicly_verified"

    # 抽检途中遭遇 RiskControl：立即写持久冷却并返回退出码 3
    class _RiskCheckerSource:
        def check_comment_visibility(
            self,
            ref: CueRef,
            target_text: str,
            *,
            expected_comment_id: str = "",
        ) -> tuple[str, str, float]:
            _ = (ref, target_text, expected_comment_id)
            raise RiskControl("小红书风控：要求滑块验证")

    @contextlib.contextmanager
    def _open_risk(_cfg: config.Config) -> Iterator[_RiskCheckerSource]:
        yield _RiskCheckerSource()

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _open_risk)
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "verify-visibility",
                "--delivery-id",
                str(d2_id),
            ]
        )
        == 3
    )
    assert "风控" in capsys.readouterr().err

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        cd = db.active_cooldown(conn, "xiaohongshu")
        assert cd is not None
        assert "滑块验证" in cd["reason"]


def test_package_ui_resources_and_login_cooldown_handling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 7. 验证包内资源 ui/index.html 与 ui/app.js 可通过 importlib.resources 正常加载
    pkg_root = resources.files("comment_section_cuecraft")
    index_res = pkg_root.joinpath("ui", "index.html")
    app_js_res = pkg_root.joinpath("ui", "app.js")
    assert index_res.is_file()
    assert app_js_res.is_file()
    index_html = index_res.read_text(encoding="utf-8")
    app_js = app_js_res.read_text(encoding="utf-8")
    assert "<!doctype html>" in index_html.lower()
    assert "/api/meta" in app_js

    # 验证 login 命令：未实现平台返回 2；登录成功仅清理登录类冷却，保留风控类冷却
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    assert cli.main(["--config", str(cfg_path), "login", "douyin"]) == 2
    capsys.readouterr()

    monkeypatch.setattr(xiaohongshu, "login_xiaohongshu", lambda _cfg: True)
    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 3600, "小红书登录已过期")

    assert cli.main(["--config", str(cfg_path), "login", "xiaohongshu"]) == 0
    assert "已自动清除" in capsys.readouterr().out
    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        assert db.active_cooldown(conn, "xiaohongshu") is None
        db.set_cooldown(conn, "xiaohongshu", int(time.time()) + 3600, "小红书风控：频繁访问")

    assert cli.main(["--config", str(cfg_path), "login", "xiaohongshu"]) == 0
    assert "未自动清除" in capsys.readouterr().out
    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        assert db.active_cooldown(conn, "xiaohongshu") is not None


def test_e2e_ab_proposal_isolation_tamper_multi_rollback_and_draft_sha_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_test_config(tmp_path, kaobian_mode="observe")
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    note_id = "690000000000000000000081"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "选岗专业目录核对求助",
                "--body",
                "计算机类包含软件工程吗？",
                "--url",
                f"https://www.xiaohongshu.com/explore/{note_id}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    with _running_workbench(cfg) as (_srv, base_url, token):
        code, res = _workbench_post(
            base_url,
            token,
            "/api/observe",
            {
                "profile_key": "kaobian",
                "platform": "xiaohongshu",
                "note_id": note_id,
                "action": "reply",
                "client_action_id": "ab-obs-1",
                "human_reply": "先对照本省当年公务员专业参考目录确认一级学科代码。",
            },
        )
        assert code == 200 and res["status"] == "handed_off"

    def _skill_out(label: str) -> str:
        return (
            f"=== SUMMARY ===\n蒸馏提案 {label}\n"
            "=== FILE: SKILL.md ===\n"
            f"---\nname: kaobian\ndescription: 考编答疑 {label}\n---\n"
            f"# 规范版本 {label}\n- 核心规则 {label}\n"
        )

    # 队列中第 1 次返回 A，若发生第二次未预期模型调用则返回 B
    llm_outputs = [_skill_out("A"), _skill_out("B"), _skill_out("C"), "草稿输出内容"]
    llm_calls = 0

    def _fake_complete(
        self: LLMClient,
        messages: list[dict[str, Any]],
        *,
        vision: bool = False,
        temperature: float = 0.2,
        max_tokens: int | None = None,
    ) -> Completion:
        nonlocal llm_calls
        _ = (self, messages, vision, temperature, max_tokens)
        llm_calls += 1
        return Completion(content=llm_outputs.pop(0), model="mock-ab")

    monkeypatch.setattr(LLMClient, "complete", _fake_complete)

    # 旧版无参数 `--apply` 已被移除，绝不允许触发第二次模型生成
    with pytest.raises(SystemExit):
        cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian", "--apply"])
    capsys.readouterr()
    assert llm_calls == 0

    # 1. 首次 distill：模型返回 A（生成提案 #1）
    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 0
    capsys.readouterr()
    assert llm_calls == 1
    prop1_files = list((cfg.skill_history_dir / "kaobian" / "proposals").glob("*.md"))
    assert len(prop1_files) == 1
    prop1_file = prop1_files[0]
    orig_prop1_bytes = prop1_file.read_bytes()

    # 篡改提案 #1 文件后运行 apply-skill -> 必须拒绝且不落盘
    prop1_file.write_text(
        prop1_file.read_text(encoding="utf-8").replace("核心规则 A", "被篡改规则 X"),
        encoding="utf-8",
    )
    assert (
        cli.main(
            ["--config", str(cfg_path), "apply-skill", "--profile", "kaobian", "--version", "1"]
        )
        == 1
    )
    assert "篡改" in capsys.readouterr().err or llm_calls == 1
    assert not (cfg.skills_dir / "kaobian" / "SKILL.md").exists()

    # 还原提案 #1 文件后运行 apply-skill -> 绝不调模型（llm_calls 仍为 1），生效的必须是 A 而非 B
    prop1_file.write_bytes(orig_prop1_bytes)
    assert (
        cli.main(
            ["--config", str(cfg_path), "apply-skill", "--profile", "kaobian", "--version", "1"]
        )
        == 0
    )
    capsys.readouterr()
    assert llm_calls == 1
    active_md = cfg.skills_dir / "kaobian" / "SKILL.md"
    assert "规范版本 A" in active_md.read_text(encoding="utf-8")
    assert "规范版本 B" not in active_md.read_text(encoding="utf-8")

    # 2. 继续生成并应用 B(#2)（测 --apply-version 转发）与 C(#3)，验证连续回滚 C -> B -> A
    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 0
    capsys.readouterr()
    assert llm_calls == 2
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "distill",
                "--profile",
                "kaobian",
                "--apply-version",
                "2",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert llm_calls == 2
    assert "规范版本 B" in active_md.read_text(encoding="utf-8")

    assert cli.main(["--config", str(cfg_path), "distill", "--profile", "kaobian"]) == 0
    capsys.readouterr()
    assert llm_calls == 3
    assert (
        cli.main(
            ["--config", str(cfg_path), "apply-skill", "--profile", "kaobian", "--version", "3"]
        )
        == 0
    )
    capsys.readouterr()
    assert "规范版本 C" in active_md.read_text(encoding="utf-8")

    # 首次回滚 -> B；二次回滚 -> A；三次回滚 -> 报错返回 1
    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 0
    capsys.readouterr()
    assert "规范版本 B" in active_md.read_text(encoding="utf-8")

    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 0
    capsys.readouterr()
    assert "规范版本 A" in active_md.read_text(encoding="utf-8")

    assert cli.main(["--config", str(cfg_path), "rollback-skill", "--profile", "kaobian"]) == 1
    assert "初始版本" in capsys.readouterr().err

    # 3. 切到 assist 模式，篡改磁盘现役 SKILL.md 后运行 cuecraft draft -> 必须拒绝起草且不调模型
    cfg_path = _write_test_config(tmp_path, kaobian_mode="assist")
    note_draft = "690000000000000000000082"
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "import-cue",
                "--profile",
                "kaobian",
                "--title",
                "草稿指纹拦截测试",
                "--body",
                "测试篡改 SKILL.md 后拒绝起草",
                "--url",
                f"https://www.xiaohongshu.com/explore/{note_draft}",
            ]
        )
        == 0
    )
    capsys.readouterr()

    orig_active_bytes = active_md.read_bytes()
    active_md.write_text(
        active_md.read_text(encoding="utf-8") + "\n- 未审阅私自篡改条款\n",
        encoding="utf-8",
    )
    calls_before_draft = llm_calls
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "draft",
                "--profile",
                "kaobian",
                "--note-id",
                note_draft,
            ]
        )
        == 1
    )
    assert "不一致" in capsys.readouterr().err
    assert llm_calls == calls_before_draft

    assert cli.main(["--config", str(cfg_path), "draft", "--profile", "kaobian"]) == 1
    assert "不一致" in capsys.readouterr().err
    assert llm_calls == calls_before_draft

    # 恢复干净现役 SKILL.md 后正常起草成功
    active_md.write_bytes(orig_active_bytes)
    assert (
        cli.main(
            [
                "--config",
                str(cfg_path),
                "draft",
                "--profile",
                "kaobian",
                "--note-id",
                note_draft,
            ]
        )
        == 0
    )
    assert llm_calls == calls_before_draft + 1


def test_e2e_verify_visibility_unknown_recheck_expected_comment_id_and_access_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = config.load(cfg_path)
    assert cli.main(["--config", str(cfg_path), "init"]) == 0
    capsys.readouterr()

    note_expired = "690000000000000000000091"
    note_fresh = "690000000000000000000092"
    now = int(time.time())
    expired_ts = now - int((cfg.limits.token_ttl_hours + 3.0) * 3600)

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        for nid in (note_expired, note_fresh):
            db.upsert_cue(
                conn,
                Cue(
                    platform="xiaohongshu",
                    note_id=nid,
                    origin="www.xiaohongshu.com",
                    url=f"https://www.xiaohongshu.com/explore/{nid}",
                    title=f"抽检TTL与unknown重检 {nid[-2:]}",
                ),
            )
            db.enqueue(conn, "kaobian", "xiaohongshu", nid)

        # note_expired 写入已超过 token_ttl_hours 的过期凭证；note_fresh 写入新鲜凭证
        db.save_access(
            conn, "xiaohongshu", note_expired, NoteAccess("EXPIRED_TOK", "pc_search", expired_ts)
        )
        db.save_access(
            conn, "xiaohongshu", note_fresh, NoteAccess("FRESH_TOK", "pc_feed", now)
        )

        obs_exp = db.record_observation(
            conn,
            Observation(
                profile_key="kaobian",
                platform="xiaohongshu",
                note_id=note_expired,
                action="reply",
                phase="observe",
                client_action_id="ttl-obs-expired",
                human_reply="过期凭证且处于unknown状态的待重检回复。",
            ),
        )
        obs_fresh = db.record_observation(
            conn,
            Observation(
                profile_key="kaobian",
                platform="xiaohongshu",
                note_id=note_fresh,
                action="reply",
                phase="observe",
                client_action_id="ttl-obs-fresh",
                human_reply="有效凭证且带posted_comment_id的已发出回复。",
            ),
        )
        d_exp = int(
            conn.execute(
                "SELECT delivery_id FROM deliveries WHERE obs_id=?", (obs_exp,)
            ).fetchone()["delivery_id"]
        )
        d_fresh = int(
            conn.execute(
                "SELECT delivery_id FROM deliveries WHERE obs_id=?", (obs_fresh,)
            ).fetchone()["delivery_id"]
        )

        # 将 d_exp 置为 status='unknown'（模拟前次抽检网络抖动），同时回填 posted_comment_id
        db.mark_posted(conn, d_exp, posted_comment_id="cm_unknown_prev_01")
        db.add_visibility_check(conn, d_exp, checker="small_account", result="unknown")
        # 将 d_fresh 标记为 posted 并记录已知 posted_comment_id
        db.mark_posted(conn, d_fresh, posted_comment_id="cm_posted_known_02")

    seen_calls: dict[str, tuple[str, str, str]] = {}

    class _InspectingCheckerSource:
        def check_comment_visibility(
            self,
            ref: CueRef,
            target_text: str,
            *,
            expected_comment_id: str = "",
        ) -> tuple[str, str, float]:
            _ = target_text
            seen_calls[ref.note_id] = (ref.xsec_token, ref.xsec_source, expected_comment_id)
            return "visible", expected_comment_id or "cm_matched", 1.0

    @contextlib.contextmanager
    def _open_inspecting(_cfg: config.Config) -> Iterator[_InspectingCheckerSource]:
        yield _InspectingCheckerSource()

    monkeypatch.setattr(collect, "open_xiaohongshu_source", _open_inspecting)
    # 不传 --delivery-id，验证默认批量抽检自动纳入 status='unknown' 与 'posted'
    assert cli.main(["--config", str(cfg_path), "verify-visibility"]) == 0
    out = capsys.readouterr().out
    assert "共 2 条" in out and "公开可见 2" in out

    # 1. 过期 note_access 必须被忽略（xsec_token/xsec_source 为空），且 expected_comment_id 原样透传
    assert seen_calls[note_expired] == ("", "", "cm_unknown_prev_01")
    # 2. 未过期 note_access 正常携带凭证，且 expected_comment_id 原样透传
    assert seen_calls[note_fresh] == ("FRESH_TOK", "pc_feed", "cm_posted_known_02")

    with contextlib.closing(db.connect(cfg.db_path)) as conn:
        st_exp = conn.execute(
            "SELECT status FROM deliveries WHERE delivery_id=?", (d_exp,)
        ).fetchone()["status"]
        st_fresh = conn.execute(
            "SELECT status FROM deliveries WHERE delivery_id=?", (d_fresh,)
        ).fetchone()["status"]
        assert st_exp == "publicly_verified"
        assert st_fresh == "publicly_verified"
