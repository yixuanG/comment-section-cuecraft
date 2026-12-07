"""冻结版基础骨架与架构评审回归测试（Schema v1 / 配置类型校验 / 幂等状态机 / CLI）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from comment_section_cuecraft import cli, config, db
from comment_section_cuecraft.interfaces import NullKnowledgeProvider
from comment_section_cuecraft.models import Cue, CueComment, CueImage, NoteAccess, Observation


def _write_example_with_tmp_data(tmp_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    example = (repo_root / "config.example.toml").read_text(encoding="utf-8")
    data_dir = tmp_path / "cuecraft-data"
    skills_dir = data_dir / "skills"
    text = example.replace(
        'data_dir = "~/comment-section-cuecraft-data"',
        f'data_dir = "{data_dir.as_posix()}"',
    ).replace(
        'skills_dir = "~/comment-section-cuecraft-data/skills"',
        f'skills_dir = "{skills_dir.as_posix()}"',
    )
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(text, encoding="utf-8")
    return cfg_file


def test_example_config_presets_and_custom_profile(tmp_path: Path) -> None:
    cfg_file = _write_example_with_tmp_data(tmp_path)
    cfg_file.write_text(
        cfg_file.read_text(encoding="utf-8")
        + '\n[profiles."自定义赛道"]\n'
        + 'slug = "custom-track"\n'
        + 'description = "验证任意自定义关键词分组"\n'
        + 'keywords = ["自定义词1", "自定义词2"]\n',
        encoding="utf-8",
    )
    cfg = config.load(cfg_file)
    assert {"kaobian", "liuxue-zexiao", "bailing-ai", "custom-track"}.issubset(cfg.profiles)
    assert cfg.resolve_profile("考编").slug == "kaobian"
    assert cfg.resolve_profile("kaobian").mode == "observe"
    assert cfg.profiles["liuxue-zexiao"].note_type == "all"
    assert cfg.profiles["custom-track"].keywords == ("自定义词1", "自定义词2")
    assert cfg.social_listening.enabled is False


def test_config_strict_validation_regressions(tmp_path: Path, monkeypatch) -> None:
    repo_root = Path(__file__).resolve().parents[1]

    # 1. data_dir 和 skills_dir 均不得落在代码仓库内
    bad_data = tmp_path / "bad_data.toml"
    bad_data.write_text(f'data_dir = "{(repo_root / "data").as_posix()}"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="仓库"):
        config.load(bad_data)

    bad_skills = tmp_path / "bad_skills.toml"
    bad_skills.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n'
        f'skills_dir = "{(repo_root / "skills").as_posix()}"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="仓库"):
        config.load(bad_skills)

    # 2. headless = "false" 字符串必须被拒绝（防止真值判断变成 True）
    bad_bool = tmp_path / "bad_bool.toml"
    bad_bool.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n[browser]\nheadless = "false"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="布尔值"):
        config.load(bad_bool)

    # 3. delay_min > delay_max 必须拒绝
    bad_delay = tmp_path / "bad_delay.toml"
    bad_delay.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n'
        "[limits]\ndelay_min_seconds = 9\ndelay_max_seconds = 1\n",
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="delay_min_seconds"):
        config.load(bad_delay)

    # 4. 路径穿越 slug 必须拒绝
    bad_slug = tmp_path / "bad_slug.toml"
    bad_slug.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n'
        '[profiles."恶意"]\nslug = "../../etc"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="slug"):
        config.load(bad_slug)

    # 5. api_key_env 支持从环境变量解析
    monkeypatch.setenv("CUECRAFT_TEST_KEY", "env-secret-val")
    good_env = tmp_path / "env.toml"
    good_env.write_text(
        f'data_dir = "{(tmp_path / "d").as_posix()}"\n[llm]\napi_key_env = "CUECRAFT_TEST_KEY"\n',
        encoding="utf-8",
    )
    assert config.load(good_env).llm.resolved_api_key() == "env-secret-val"


def test_db_schema_v1_regressions_and_state_machine(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "cuecraft.db")
    try:
        db.init(conn)
        cue = Cue(
            platform="xiaohongshu",
            note_id="690000000000000000000001",
            origin="www.xiaohongshu.com",
            url="https://www.xiaohongshu.com/explore/690000000000000000000001",
            note_type="image",
            title="求助！！",
            body="这两个课程上课模式大概是什么样子的？",
            likes=5,
            comments_count=3,
        )
        assert db.upsert_cue(conn, cue) is True

        # 回归：再次 upsert 带空 title / None likes 时，不得清空已有非空字段
        sparse = Cue(
            platform="xiaohongshu",
            note_id=cue.note_id,
            url=cue.url,
            note_type="unknown",
            title="",
            likes=None,
        )
        assert db.upsert_cue(conn, sparse) is False
        row = conn.execute(
            "SELECT title, likes, note_type FROM cues WHERE platform=? AND note_id=?",
            (cue.platform, cue.note_id),
        ).fetchone()
        assert (row["title"], row["likes"], row["note_type"]) == ("求助！！", 5, "image")

        # 外键保护：未入队的帖子不能记录观察
        with pytest.raises(sqlite3.IntegrityError):
            db.record_observation(
                conn,
                Observation(
                    profile_key="liuxue-zexiao",
                    platform="xiaohongshu",
                    note_id="nonexistent_note",
                    action="skip",
                    skip_reason="机构软广",
                ),
            )

        # 同一帖进入两个同主号分组（liuxue-zexiao & bailing-ai）
        assert db.enqueue(conn, "liuxue-zexiao", cue.platform, cue.note_id, source_keyword="择校")
        assert db.enqueue(conn, "bailing-ai", cue.platform, cue.note_id, source_keyword="课程")
        assert db.known_ids(conn, "xiaohongshu", [cue.note_id, "missing"]) == {cue.note_id}

        db.save_access(conn, cue.platform, cue.note_id, NoteAccess("T1", "pc_search", 1796550000))
        db.save_images(
            conn,
            cue.platform,
            cue.note_id,
            [
                CueImage(
                    idx=0,
                    url="https://sns-webpic-qc.xhscdn.com/a.webp",
                    ocr_text="SIM diploma dib 还是 dac",
                    ocr_status="ok",
                )
            ],
        )
        db.save_comments(
            conn,
            [
                CueComment(
                    platform=cue.platform,
                    note_id=cue.note_id,
                    comment_id="c1",
                    text="最简单就是dms",
                    likes=1,
                    author_name="Manago",
                )
            ],
        )

        # client_action_id 幂等 & 跨分组 handled_elsewhere
        obs1 = Observation(
            profile_key="liuxue-zexiao",
            platform=cue.platform,
            note_id=cue.note_id,
            action="reply",
            phase="observe",
            client_action_id="act-001",
            human_reply="DAC偏会计财务，DIB偏国际商务，最友好的是DMS。",
            human_note="只讲课程差异，不硬推服务",
            account_label="main",
        )
        id1 = db.record_observation(
            conn, obs1, sibling_profiles_same_account=("liuxue-zexiao", "bailing-ai")
        )
        assert db.record_observation(conn, obs1) == id1  # 重复提交幂等返回同 ID

        sibling_row = conn.execute(
            "SELECT status FROM profile_cues WHERE profile_key='bailing-ai' AND note_id=?",
            (cue.note_id,),
        ).fetchone()
        assert sibling_row["status"] == "handled_elsewhere"

        # 抽检历史只追加，二次改稿交接不覆盖旧抽检历史
        d1_row = conn.execute(
            "SELECT delivery_id FROM deliveries WHERE obs_id=?", (id1,)
        ).fetchone()
        d1_id = d1_row["delivery_id"]
        db.add_visibility_check(conn, d1_id, checker="manual", result="not_found", note="疑似吞评")
        db.mark_posted(conn, d1_id, posted_text="DAC会计课多，DIB偏商科管理。")

        obs2 = Observation(
            profile_key="liuxue-zexiao",
            platform=cue.platform,
            note_id=cue.note_id,
            action="reply",
            phase="observe",
            client_action_id="act-002",
            human_reply="重发版：DAC会计财报课重，DIB偏供应链与商务。",
            supersedes_obs_id=id1,
        )
        id2 = db.record_observation(conn, obs2)
        assert id2 > id1
        # 旧 delivery 抽检历史仍完整保留
        checks = conn.execute(
            "SELECT result FROM visibility_checks WHERE delivery_id=?", (d1_id,)
        ).fetchall()
        assert [c["result"] for c in checks] == ["not_found"]

        # v_effective_observations 只返回最新有效那条（不重复统计被 supersede 的）
        samples = db.training_samples(conn, "liuxue-zexiao")
        assert len(samples) == 1
        assert samples[0].obs_id == id2
        assert samples[0].post.image_texts == ["SIM diploma dib 还是 dac"]
        assert samples[0].post.top_comments == ["最简单就是dms"]

        # v_export_cues 不含 note_access / manual 数据
        export_rows = conn.execute("SELECT * FROM v_export_cues").fetchall()
        assert len(export_rows) == 1 and "xsec_token" not in export_rows[0].keys()

        # 持久化冷却期
        run_id = db.start_run(conn, "liuxue-zexiao", "xiaohongshu", "择校")
        db.set_cooldown(conn, "xiaohongshu", 9_999_999_999, "触发验证码", run_id=run_id)
        assert db.active_cooldown(conn, "xiaohongshu", now=1_000_000_000) is not None
        db.finish_run(conn, run_id, "stopped_risk", "触发验证码")
        assert NullKnowledgeProvider().search_evidence("SIM") == []
        assert NullKnowledgeProvider().topic_brief("SIM") is None
    finally:
        conn.close()


def test_observation_model_guards() -> None:
    with pytest.raises(ValueError, match="human_reply"):
        Observation(profile_key="k", platform="xiaohongshu", note_id="n1", action="reply")
    with pytest.raises(ValueError, match="skip_reason"):
        Observation(profile_key="k", platform="xiaohongshu", note_id="n1", action="skip")
    with pytest.raises(ValueError, match="observe"):
        Observation(
            profile_key="k",
            platform="xiaohongshu",
            note_id="n1",
            action="reply",
            phase="observe",
            human_reply="ok",
            draft_id=1,
        )


def test_cli_init_profiles_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_file = _write_example_with_tmp_data(tmp_path)
    assert cli.main(["--config", str(cfg_file), "init"]) == 0
    assert cli.main(["--config", str(cfg_file), "profiles"]) == 0
    out = capsys.readouterr().out
    assert "kaobian" in out and "liuxue-zexiao" in out and "bailing-ai" in out

    assert cli.main(["--config", str(cfg_file), "status"]) == 0
    status_out = capsys.readouterr().out
    assert "线索总数：0" in status_out
    assert "social-listening 挂接：关闭" in status_out


def test_config_symlink_overlap_nan_and_plaintext_warning(tmp_path: Path) -> None:
    # 1) nan / inf 数值拒绝
    bad_nan = tmp_path / "nan.toml"
    bad_nan.write_text(
        f'data_dir = "{tmp_path / "d1"}"\n'
        f'skills_dir = "{tmp_path / "s1"}"\n'
        "[limits]\ndelay_min_seconds = nan\n",
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="有限数值"):
        config.load(bad_nan)

    # 2) skills_dir 与 data_dir 重合或相互包含拒绝
    overlap = tmp_path / "overlap.toml"
    overlap.write_text(
        f'data_dir = "{tmp_path / "same"}"\nskills_dir = "{tmp_path / "same"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="重合"):
        config.load(overlap)

    # 3) data_dir 内的子目录软链指回代码仓库拒绝
    if config.REPO_ROOT is not None:
        tricky = tmp_path / "tricky_data"
        tricky.mkdir()
        (tricky / "images").symlink_to(config.REPO_ROOT)
        sym_cfg = tmp_path / "sym.toml"
        sym_cfg.write_text(
            f'data_dir = "{tricky}"\nskills_dir = "{tmp_path / "sk"}"\n',
            encoding="utf-8",
        )
        with pytest.raises(config.ConfigError, match="仓库"):
            config.load(sym_cfg)

    # 4) 两个分组共用同一个 skill_dir 拒绝
    dup_sd = tmp_path / "dup_sd.toml"
    shared_sd = tmp_path / "shared_skill"
    dup_sd.write_text(
        f'data_dir = "{tmp_path / "d2"}"\nskills_dir = "{tmp_path / "s2"}"\n'
        f'[profiles."A"]\nslug = "a"\nskill_dir = "{shared_sd}"\n'
        f'[profiles."B"]\nslug = "b"\nskill_dir = "{shared_sd}"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="重合或互为父子"):
        config.load(dup_sd)

    # 4b) 两个分组的 skill_dir 互为父子目录必须拒绝
    nested_sd = tmp_path / "nested_sd.toml"
    parent_sd = tmp_path / "parent_skill"
    nested_sd.write_text(
        f'data_dir = "{tmp_path / "d2b"}"\nskills_dir = "{tmp_path / "s2b"}"\n'
        f'[profiles."A"]\nslug = "a"\nskill_dir = "{parent_sd}"\n'
        f'[profiles."B"]\nslug = "b"\nskill_dir = "{parent_sd / "child"}"\n',
        encoding="utf-8",
    )
    with pytest.raises(config.ConfigError, match="重合或互为父子"):
        config.load(nested_sd)

    # 5) 明文 api_key 发出 UserWarning 且不回显密钥值
    secret = "sk-test-never-echo-1234567890"
    warn_cfg = tmp_path / "warn.toml"
    warn_cfg.write_text(
        f'data_dir = "{tmp_path / "d3"}"\nskills_dir = "{tmp_path / "s3"}"\n'
        f'[llm]\napi_key = "{secret}"\n',
        encoding="utf-8",
    )
    with pytest.warns(UserWarning, match="明文") as caught:
        config.load(warn_cfg)
    assert all(secret not in str(w.message) for w in caught)


def test_db_concurrency_guards_ttl_image_invalidation_and_mark_posted(tmp_path: Path) -> None:
    from comment_section_cuecraft.errors import ConflictError
    from comment_section_cuecraft.models import CueImage, NoteAccess

    conn = db.connect(tmp_path / "cuecraft.db")
    try:
        db.init(conn)
        cue = Cue(
            platform="xiaohongshu",
            note_id="690000000000000000000099",
            url="https://www.xiaohongshu.com/explore/690000000000000000000099",
            title="求助贴",
            content_fetched_at=1000,
        )
        db.upsert_cue(conn, cue)
        db.enqueue(conn, "prof-a", cue.platform, cue.note_id, account_label="main")

        # 1) 分组 A 交接后，晚入队的同主号分组 B 直接落为 handled_elsewhere
        obs1_id = db.record_observation(
            conn,
            Observation(
                profile_key="prof-a",
                platform=cue.platform,
                note_id=cue.note_id,
                action="reply",
                human_reply="先看大纲再选方向",
                client_action_id="act-1",
                account_label="main",
            ),
        )
        assert db.enqueue(conn, "prof-b", cue.platform, cue.note_id, account_label="main") is True
        b_status = conn.execute(
            "SELECT status FROM profile_cues WHERE profile_key='prof-b' AND note_id=?",
            (cue.note_id,),
        ).fetchone()["status"]
        assert b_status == "handled_elsewhere"

        # 2) handled_elsewhere 不能重复交接；同 client_action_id 换动作/换条目报 ConflictError
        with pytest.raises(ConflictError, match="同主号"):
            db.record_observation(
                conn,
                Observation(
                    profile_key="prof-b",
                    platform=cue.platform,
                    note_id=cue.note_id,
                    action="reply",
                    human_reply="重复交接",
                    account_label="main",
                ),
            )
        with pytest.raises(ConflictError, match="client_action_id"):
            db.record_observation(
                conn,
                Observation(
                    profile_key="prof-a",
                    platform=cue.platform,
                    note_id=cue.note_id,
                    action="skip",
                    skip_reason="其他",
                    client_action_id="act-1",
                ),
            )

        # 3) 过期编辑 / 并发分叉 supersedes 报 ConflictError
        with pytest.raises(ConflictError, match="已有更新"):
            db.record_observation(
                conn,
                Observation(
                    profile_key="prof-a",
                    platform=cue.platform,
                    note_id=cue.note_id,
                    action="reply",
                    human_reply="没带 supersedes",
                    supersedes_obs_id=None,
                ),
            )
        obs2_id = db.record_observation(
            conn,
            Observation(
                profile_key="prof-a",
                platform=cue.platform,
                note_id=cue.note_id,
                action="reply",
                human_reply="正常修订版",
                supersedes_obs_id=obs1_id,
            ),
        )
        with pytest.raises(ConflictError, match="已有更新"):
            db.record_observation(
                conn,
                Observation(
                    profile_key="prof-a",
                    platform=cue.platform,
                    note_id=cue.note_id,
                    action="reply",
                    human_reply="旧父版本并发抢写",
                    supersedes_obs_id=obs1_id,
                ),
            )
        assert len(db.training_samples(conn, "prof-a")) == 1
        assert db.training_samples(conn, "prof-a")[0].obs_id == obs2_id

        # 4) mark_posted 不得回退已公开核验的 delivery 状态
        d_id = conn.execute(
            "SELECT delivery_id FROM deliveries WHERE obs_id=?", (obs1_id,)
        ).fetchone()["delivery_id"]
        db.add_visibility_check(conn, int(d_id), checker="small_account", result="visible")
        db.mark_posted(conn, int(d_id), posted_text="补充实际发出文字")
        d_row = conn.execute(
            "SELECT status, posted_text FROM deliveries WHERE delivery_id=?", (d_id,)
        ).fetchone()
        assert d_row["status"] == "publicly_verified"
        assert d_row["posted_text"] == "补充实际发出文字"

        # 5) image_key 变更时成组失效缓存与 OCR 状态
        db.save_images(
            conn,
            cue.platform,
            cue.note_id,
            [
                CueImage(
                    idx=0,
                    image_key="img/v1.jpg",
                    url="https://sns-webpic-qc.xhscdn.com/img/v1.jpg",
                    local_relpath="xiaohongshu/x/0.jpg",
                    mime="image/jpeg",
                    bytes_size=1234,
                    sha256="aaa",
                    fetch_status="ok",
                    ocr_text="旧图文字",
                    ocr_status="ok",
                )
            ],
        )
        db.save_images(
            conn,
            cue.platform,
            cue.note_id,
            [
                CueImage(
                    idx=0,
                    image_key="img/v2.jpg",
                    url="https://sns-webpic-qc.xhscdn.com/img/v2.jpg",
                )
            ],
        )
        img_row = conn.execute(
            "SELECT image_key, local_relpath, sha256, fetch_status, ocr_text, ocr_status "
            "FROM cue_images WHERE platform=? AND note_id=? AND idx=0",
            (cue.platform, cue.note_id),
        ).fetchone()
        assert dict(img_row) == {
            "image_key": "img/v2.jpg",
            "local_relpath": "",
            "sha256": "",
            "fetch_status": "pending",
            "ocr_text": "",
            "ocr_status": "pending",
        }

        # 6) get_valid_access 严格执行 TTL
        db.save_access(
            conn,
            cue.platform,
            cue.note_id,
            NoteAccess(xsec_token="tok_ttl", xsec_source="pc_search", observed_at=10_000),
        )
        assert (
            db.get_valid_access(
                conn, cue.platform, cue.note_id, ttl_hours=1.0, now=12_000
            )
            is not None
        )
        assert (
            db.get_valid_access(
                conn, cue.platform, cue.note_id, ttl_hours=1.0, now=20_000
            )
            is None
        )

        # 7) 旧库仅 URL 空壳（空标题/空正文/无图无评但带旧 content_fetched_at）不被 known_ids 跳过
        stub_id = "690000000000000000000088"
        db.upsert_cue(
            conn,
            Cue(
                platform="xiaohongshu",
                note_id=stub_id,
                url=f"https://www.xiaohongshu.com/explore/{stub_id}",
                title="",
                body="",
                content_fetched_at=12345,
            ),
        )
        assert stub_id not in db.known_ids(conn, "xiaohongshu", [stub_id])
    finally:
        conn.close()


def test_db_init_linearizes_legacy_forked_observations_on_upgrade(tmp_path: Path) -> None:
    """回归：旧版 0b38e7f 写入过同父分叉 observations 时，新版 db.init() 必须平滑升级不报错。"""
    db_file = tmp_path / "legacy_fork.db"
    conn = db.connect(db_file)
    try:
        db.init(conn)
        # 模拟旧库：删掉唯一索引并写入指向同一父 obs_id 的两条分叉修订
        conn.execute("DROP INDEX idx_obs_supersedes_unique")
        cue = Cue(
            platform="xiaohongshu",
            note_id="690000000000000000000077",
            url="https://www.xiaohongshu.com/explore/690000000000000000000077",
            title="旧库测试帖",
            content_fetched_at=1000,
        )
        db.upsert_cue(conn, cue)
        db.enqueue(conn, "kaobian", cue.platform, cue.note_id)
        with db.write_tx(conn):
            c1 = conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     human_reply, created_at
                   ) VALUES ('a1','kaobian','xiaohongshu',?,'reply','observe','初版',100)""",
                (cue.note_id,),
            )
            p_id = int(c1.lastrowid)
            conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     human_reply, supersedes_obs_id, created_at
                   ) VALUES ('a2','kaobian','xiaohongshu',?,'reply','observe','分叉1',?,101)""",
                (cue.note_id, p_id),
            )
            c3 = conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     human_reply, supersedes_obs_id, created_at
                   ) VALUES ('a3','kaobian','xiaohongshu',?,'reply','observe','分叉2',?,102)""",
                (cue.note_id, p_id),
            )
            newest_id = int(c3.lastrowid)

        # 升级初始化不得抛 UNIQUE constraint failed
        db.init(conn)
        samples = db.training_samples(conn, "kaobian")
        assert len(samples) == 1
        assert samples[0].obs_id == newest_id
        assert samples[0].human_reply == "分叉2"
    finally:
        conn.close()
