"""阶段 0 基础骨架测试：配置加载、预设分组、仓库安全边界、SQLite 状态流转与 CLI。"""

from __future__ import annotations

from pathlib import Path

import pytest

from comment_section_cuecraft import cli, config, db
from comment_section_cuecraft.interfaces import NullKnowledgeProvider
from comment_section_cuecraft.models import Cue, CueComment, Observation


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
        + 'description = "验证任意自定义关键词分组"\n'
        + 'keywords = ["自定义词1", "自定义词2"]\n',
        encoding="utf-8",
    )
    cfg = config.load(cfg_file)
    assert set(["考编", "留学择校", "白领AI教培", "自定义赛道"]).issubset(cfg.profiles)
    assert cfg.profiles["考编"].sort_by == "latest"
    assert cfg.profiles["留学择校"].note_type == "all"
    assert cfg.profiles["自定义赛道"].keywords == ("自定义词1", "自定义词2")
    assert cfg.social_listening.enabled is False


def test_reject_data_dir_inside_repo(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg_file = tmp_path / "bad.toml"
    cfg_file.write_text(f'data_dir = "{(repo_root / "data").as_posix()}"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="仓库目录"):
        config.load(cfg_file)


def test_db_cue_observation_and_idempotency(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "cuecraft.db")
    try:
        db.init(conn)
        cue = Cue(
            platform="xiaohongshu",
            note_id="690000000000000000000001",
            url="https://www.xiaohongshu.com/explore/690000000000000000000001",
            profile_name="留学择校",
            note_type="image",
            title="求助！！",
            body="这两个课程上课模式大概是什么样子的？",
            image_urls=["https://example.com/1.jpg"],
            image_texts=["SIM diploma dib 还是 dac"],
            source_keyword="新加坡 留学 课程 推荐",
        )
        assert db.upsert_cue(conn, cue) is True
        # 重复入库不报错，且保持去重
        assert db.upsert_cue(conn, cue) is False

        db.save_comments(
            conn,
            [
                CueComment(
                    platform="xiaohongshu",
                    note_id=cue.note_id,
                    comment_id="c1",
                    text="最简单就是dms",
                    likes=1,
                    author_name="Manago",
                )
            ],
        )

        obs_id = db.record_observation(
            conn,
            Observation(
                platform="xiaohongshu",
                note_id=cue.note_id,
                profile_name="留学择校",
                action="reply",
                human_reply="如果后面想接会计或金融本科，DAC会更稳……",
                human_note="只给客观课程差异，不硬推服务",
            ),
        )
        assert obs_id > 0

        summary = db.counts_summary(conn)
        assert summary == {"cues": 1, "pending": 0, "replies": 1, "skips": 0, "skills": 0}
        assert NullKnowledgeProvider().search_evidence("SIM") == []
    finally:
        conn.close()


def test_cli_init_profiles_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_file = _write_example_with_tmp_data(tmp_path)
    assert cli.main(["--config", str(cfg_file), "init"]) == 0
    assert cli.main(["--config", str(cfg_file), "profiles"]) == 0
    out = capsys.readouterr().out
    assert "考编" in out and "留学择校" in out and "白领AI教培" in out

    assert cli.main(["--config", str(cfg_file), "status"]) == 0
    status_out = capsys.readouterr().out
    assert "线索总数：0" in status_out
    assert "social-listening 挂接：关闭" in status_out
