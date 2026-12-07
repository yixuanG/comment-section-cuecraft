"""本机 SQLite 存储：线索队列、旁观样本、草稿与交接状态机。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from .models import Cue, CueComment, Observation

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_name TEXT NOT NULL,
    platform     TEXT NOT NULL,
    keyword      TEXT NOT NULL DEFAULT '',
    started_at   INTEGER NOT NULL,
    finished_at  INTEGER,
    found_count  INTEGER NOT NULL DEFAULT 0,
    new_count    INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cues (
    platform         TEXT NOT NULL,
    note_id          TEXT NOT NULL,
    domain           TEXT NOT NULL DEFAULT '',
    url              TEXT NOT NULL,
    profile_name     TEXT NOT NULL,
    note_type        TEXT NOT NULL DEFAULT 'image',
    title            TEXT NOT NULL DEFAULT '',
    body             TEXT NOT NULL DEFAULT '',
    image_urls_json  TEXT NOT NULL DEFAULT '[]',
    image_texts_json TEXT NOT NULL DEFAULT '[]',
    tags_json        TEXT NOT NULL DEFAULT '[]',
    author_id        TEXT NOT NULL DEFAULT '',
    author_name      TEXT NOT NULL DEFAULT '',
    published_at     INTEGER,
    likes            INTEGER,
    comments_count   INTEGER,
    triage_status    TEXT NOT NULL DEFAULT 'new',
    source_keyword   TEXT NOT NULL DEFAULT '',
    raw_json         TEXT NOT NULL DEFAULT '{}',
    first_seen_at    INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    PRIMARY KEY (platform, note_id)
);
CREATE INDEX IF NOT EXISTS idx_cues_profile_status
    ON cues (profile_name, triage_status, published_at DESC);
CREATE TABLE IF NOT EXISTS cue_comments (
    platform     TEXT NOT NULL,
    note_id      TEXT NOT NULL,
    comment_id   TEXT NOT NULL,
    text         TEXT NOT NULL,
    likes        INTEGER,
    published_at INTEGER,
    author_name  TEXT NOT NULL DEFAULT '',
    parent_id    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, note_id, comment_id)
);
CREATE TABLE IF NOT EXISTS drafts (
    draft_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    platform      TEXT NOT NULL,
    note_id       TEXT NOT NULL,
    profile_name  TEXT NOT NULL,
    skill_version TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL DEFAULT '',
    draft_text    TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '[]',
    created_at    INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    obs_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    platform     TEXT NOT NULL,
    note_id      TEXT NOT NULL,
    profile_name TEXT NOT NULL,
    action       TEXT NOT NULL,       -- reply / skip
    human_reply  TEXT NOT NULL DEFAULT '',
    skip_reason  TEXT NOT NULL DEFAULT '',
    human_note   TEXT NOT NULL DEFAULT '',
    draft_id     INTEGER,
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observations_profile_action
    ON observations (profile_name, action, created_at DESC);
CREATE TABLE IF NOT EXISTS deliveries (
    delivery_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    platform          TEXT NOT NULL,
    note_id           TEXT NOT NULL,
    target_comment_id TEXT NOT NULL DEFAULT '',
    obs_id            INTEGER NOT NULL,
    mode              TEXT NOT NULL DEFAULT 'manual_handoff',
    status            TEXT NOT NULL DEFAULT 'handed_off',
    account_label     TEXT NOT NULL DEFAULT '',
    updated_at        INTEGER NOT NULL,
    UNIQUE (platform, note_id, target_comment_id, account_label)
);
CREATE TABLE IF NOT EXISTS skill_versions (
    version_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    profile_name TEXT NOT NULL,
    skill_path   TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    summary      TEXT NOT NULL DEFAULT '',
    applied_at   INTEGER NOT NULL
);
"""


class SchemaMismatch(Exception):
    pass


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("db.init 要在没有未提交改动的连接上调用")
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise SchemaMismatch(
                f"库的结构版本是 {current}，比代码认识的 {SCHEMA_VERSION} 新。请更新代码。"
            )
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(stmt)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def upsert_cue(conn: sqlite3.Connection, cue: Cue, commit: bool = True) -> bool:
    """写入或更新一条求助帖线索。返回 True 表示首次入库。"""
    now = int(time.time())
    existed = (
        conn.execute(
            "SELECT 1 FROM cues WHERE platform=? AND note_id=?",
            (cue.platform, cue.note_id),
        ).fetchone()
        is not None
    )
    conn.execute(
        """INSERT INTO cues (
             platform, note_id, domain, url, profile_name, note_type,
             title, body, image_urls_json, image_texts_json, tags_json,
             author_id, author_name, published_at, likes, comments_count,
             triage_status, source_keyword, raw_json, first_seen_at, updated_at
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(platform, note_id) DO UPDATE SET
             domain=excluded.domain,
             url=excluded.url,
             note_type=excluded.note_type,
             title=excluded.title,
             body=excluded.body,
             image_urls_json=excluded.image_urls_json,
             image_texts_json=CASE
               WHEN excluded.image_texts_json != '[]' THEN excluded.image_texts_json
               ELSE cues.image_texts_json
             END,
             tags_json=excluded.tags_json,
             author_id=excluded.author_id,
             author_name=excluded.author_name,
             published_at=COALESCE(excluded.published_at, cues.published_at),
             likes=excluded.likes,
             comments_count=excluded.comments_count,
             raw_json=excluded.raw_json,
             updated_at=excluded.updated_at""",
        (
            cue.platform,
            cue.note_id,
            cue.domain,
            cue.url,
            cue.profile_name,
            cue.note_type,
            cue.title,
            cue.body,
            json.dumps(cue.image_urls, ensure_ascii=False),
            json.dumps(cue.image_texts, ensure_ascii=False),
            json.dumps(cue.tags, ensure_ascii=False),
            cue.author_id,
            cue.author_name,
            cue.published_at,
            cue.likes,
            cue.comments_count,
            cue.triage_status,
            cue.source_keyword,
            json.dumps(cue.raw, ensure_ascii=False),
            now,
            now,
        ),
    )
    if commit:
        conn.commit()
    return not existed


def save_comments(
    conn: sqlite3.Connection, comments: list[CueComment], commit: bool = True
) -> int:
    for c in comments:
        conn.execute(
            """INSERT INTO cue_comments (
                 platform, note_id, comment_id, text, likes, published_at, author_name, parent_id
               ) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(platform, note_id, comment_id) DO UPDATE SET
                 text=excluded.text,
                 likes=excluded.likes,
                 author_name=excluded.author_name""",
            (
                c.platform,
                c.note_id,
                c.comment_id,
                c.text,
                c.likes,
                c.published_at,
                c.author_name,
                c.parent_id,
            ),
        )
    if commit:
        conn.commit()
    return len(comments)


def record_observation(
    conn: sqlite3.Connection,
    obs: Observation,
    *,
    account_label: str = "primary_manual",
    commit: bool = True,
) -> int:
    """记录一次人工操作（阶段 1 手写回复或跳过），同步更新线索状态。"""
    now = obs.created_at or int(time.time())
    cur = conn.execute(
        """INSERT INTO observations (
             platform, note_id, profile_name, action,
             human_reply, skip_reason, human_note, draft_id, created_at
           ) VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            obs.platform,
            obs.note_id,
            obs.profile_name,
            obs.action,
            obs.human_reply,
            obs.skip_reason,
            obs.human_note,
            obs.draft_id,
            now,
        ),
    )
    obs_id = int(cur.lastrowid)
    new_status = "handed_off" if obs.action == "reply" else "skipped"
    conn.execute(
        "UPDATE cues SET triage_status=?, updated_at=? WHERE platform=? AND note_id=?",
        (new_status, now, obs.platform, obs.note_id),
    )
    if obs.action == "reply":
        conn.execute(
            """INSERT INTO deliveries (
                 platform, note_id, target_comment_id, obs_id,
                 mode, status, account_label, updated_at
               ) VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(platform, note_id, target_comment_id, account_label) DO UPDATE SET
                 obs_id=excluded.obs_id,
                 status=excluded.status,
                 updated_at=excluded.updated_at""",
            (
                obs.platform,
                obs.note_id,
                "",
                obs_id,
                "manual_handoff",
                "handed_off",
                account_label,
                now,
            ),
        )
    if commit:
        conn.commit()
    return obs_id


def counts_summary(conn: sqlite3.Connection) -> dict[str, int]:
    cues = conn.execute("SELECT COUNT(*) FROM cues").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM cues WHERE triage_status='new'").fetchone()[0]
    replies = conn.execute(
        "SELECT COUNT(*) FROM observations WHERE action='reply'"
    ).fetchone()[0]
    skips = conn.execute(
        "SELECT COUNT(*) FROM observations WHERE action='skip'"
    ).fetchone()[0]
    skills = conn.execute("SELECT COUNT(*) FROM skill_versions").fetchone()[0]
    return {
        "cues": int(cues),
        "pending": int(pending),
        "replies": int(replies),
        "skips": int(skips),
        "skills": int(skills),
    }
