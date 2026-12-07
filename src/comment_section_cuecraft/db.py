"""本机 SQLite 存储（Schema v1 冻结版：全部带外键、CHECK 约束与幂等状态机）。

核心表划分：
- 内容事实层：cues / cue_images / cue_comments / note_access（临时凭证独立隔离）
- 业务队列层：profile_cues（按 slug 隔离，多分组互不覆盖）
- 旁观学习层：observations（只追加、client_action_id 幂等、supersedes_obs_id 改稿链） / drafts
- 交接抽检层：deliveries（一条观察对应一条交接） / visibility_checks（只追加抽检历史）
- 治理与风控：runs / skill_versions / risk_cooldowns
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .errors import ConflictError
from .models import (
    Cue,
    CueComment,
    CueImage,
    NoteAccess,
    Observation,
    PostView,
    TrainingSample,
)

SCHEMA_VERSION = 1

DDL_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS runs (
        run_id          INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_key     TEXT NOT NULL,
        platform        TEXT NOT NULL,
        keyword         TEXT NOT NULL DEFAULT '',
        started_at      INTEGER NOT NULL,
        finished_at     INTEGER,
        status          TEXT NOT NULL DEFAULT 'running'
                        CHECK (status IN (
                            'running','ok','stopped_risk','stopped_login',
                            'filter_unverified','budget','error','interrupted'
                        )),
        stop_reason     TEXT NOT NULL DEFAULT '',
        filter_verified INTEGER NOT NULL DEFAULT 0 CHECK (filter_verified IN (0, 1)),
        found_count     INTEGER NOT NULL DEFAULT 0,
        new_count       INTEGER NOT NULL DEFAULT 0,
        detail_pages    INTEGER NOT NULL DEFAULT 0,
        stale_count     INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS cues (
        platform           TEXT NOT NULL,
        note_id            TEXT NOT NULL,
        origin             TEXT NOT NULL DEFAULT '',
        url                TEXT NOT NULL,
        note_type          TEXT NOT NULL DEFAULT 'unknown'
                           CHECK (note_type IN ('image','video','unknown')),
        title              TEXT NOT NULL DEFAULT '',
        body               TEXT NOT NULL DEFAULT '',
        tags_json          TEXT NOT NULL DEFAULT '[]',
        author_id          TEXT NOT NULL DEFAULT '',
        author_name        TEXT NOT NULL DEFAULT '',
        published_at       INTEGER,
        likes              INTEGER,
        collects           INTEGER,
        comments_count     INTEGER,
        shares             INTEGER,
        raw_json           TEXT NOT NULL DEFAULT '{}',
        first_seen_at      INTEGER NOT NULL,
        content_fetched_at INTEGER,
        updated_at         INTEGER NOT NULL,
        PRIMARY KEY (platform, note_id)
    )""",
    """CREATE TABLE IF NOT EXISTS note_access (
        platform    TEXT NOT NULL,
        note_id     TEXT NOT NULL,
        xsec_token  TEXT NOT NULL DEFAULT '',
        xsec_source TEXT NOT NULL DEFAULT '',
        observed_at INTEGER NOT NULL,
        PRIMARY KEY (platform, note_id),
        FOREIGN KEY (platform, note_id) REFERENCES cues(platform, note_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS cue_images (
        platform      TEXT NOT NULL,
        note_id       TEXT NOT NULL,
        idx           INTEGER NOT NULL,
        image_key     TEXT NOT NULL DEFAULT '',
        url           TEXT NOT NULL,
        local_relpath TEXT NOT NULL DEFAULT '',
        mime          TEXT NOT NULL DEFAULT '',
        bytes         INTEGER,
        sha256        TEXT NOT NULL DEFAULT '',
        fetch_status  TEXT NOT NULL DEFAULT 'pending'
                      CHECK (fetch_status IN ('pending','ok','failed')),
        fetch_error   TEXT NOT NULL DEFAULT '',
        fetched_at    INTEGER,
        ocr_text      TEXT NOT NULL DEFAULT '',
        ocr_backend   TEXT NOT NULL DEFAULT '',
        ocr_model     TEXT NOT NULL DEFAULT '',
        ocr_status    TEXT NOT NULL DEFAULT 'pending'
                      CHECK (ocr_status IN ('pending','ok','failed','skipped')),
        ocr_at        INTEGER,
        PRIMARY KEY (platform, note_id, idx),
        FOREIGN KEY (platform, note_id) REFERENCES cues(platform, note_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS cue_comments (
        platform     TEXT NOT NULL,
        note_id      TEXT NOT NULL,
        comment_id   TEXT NOT NULL,
        text         TEXT NOT NULL,
        likes        INTEGER,
        published_at INTEGER,
        author_name  TEXT NOT NULL DEFAULT '',
        parent_id    TEXT NOT NULL DEFAULT '',
        rank         INTEGER NOT NULL DEFAULT 0,
        fetched_at   INTEGER NOT NULL,
        PRIMARY KEY (platform, note_id, comment_id),
        FOREIGN KEY (platform, note_id) REFERENCES cues(platform, note_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS profile_cues (
        profile_key    TEXT NOT NULL,
        platform       TEXT NOT NULL,
        note_id        TEXT NOT NULL,
        source_keyword TEXT NOT NULL DEFAULT '',
        first_run_id   INTEGER,
        status         TEXT NOT NULL DEFAULT 'new'
                       CHECK (status IN (
                           'new','filtered','expired','handled_elsewhere',
                           'drafted','handed_off','skipped'
                       )),
        triage_score   REAL,
        triage_reason  TEXT NOT NULL DEFAULT '',
        queued_at      INTEGER NOT NULL,
        updated_at     INTEGER NOT NULL,
        PRIMARY KEY (profile_key, platform, note_id),
        FOREIGN KEY (platform, note_id) REFERENCES cues(platform, note_id) ON DELETE CASCADE,
        FOREIGN KEY (first_run_id) REFERENCES runs(run_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_profile_cues_queue
        ON profile_cues (profile_key, status, queued_at DESC)""",
    """CREATE TABLE IF NOT EXISTS skill_versions (
        version_id        INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_key       TEXT NOT NULL,
        slug              TEXT NOT NULL,
        kind              TEXT NOT NULL
                          CHECK (kind IN ('cold_start','diff','manual_import','rollback')),
        parent_version_id INTEGER,
        status            TEXT NOT NULL DEFAULT 'proposed'
                          CHECK (status IN ('proposed','applied','rolled_back')),
        content_sha256    TEXT NOT NULL DEFAULT '',
        proposal_path     TEXT NOT NULL DEFAULT '',
        backup_dir        TEXT NOT NULL DEFAULT '',
        sample_count      INTEGER NOT NULL DEFAULT 0,
        obs_watermark     INTEGER NOT NULL DEFAULT 0,
        model             TEXT NOT NULL DEFAULT '',
        prompt_hash       TEXT NOT NULL DEFAULT '',
        summary           TEXT NOT NULL DEFAULT '',
        created_at        INTEGER NOT NULL,
        applied_at        INTEGER,
        FOREIGN KEY (parent_version_id) REFERENCES skill_versions(version_id)
    )""",
    """CREATE TABLE IF NOT EXISTS drafts (
        draft_id         INTEGER PRIMARY KEY AUTOINCREMENT,
        profile_key      TEXT NOT NULL,
        platform         TEXT NOT NULL,
        note_id          TEXT NOT NULL,
        skill_version_id INTEGER NOT NULL,
        model            TEXT NOT NULL DEFAULT '',
        prompt_hash      TEXT NOT NULL DEFAULT '',
        draft_text       TEXT NOT NULL,
        evidence_json    TEXT NOT NULL DEFAULT '[]',
        status           TEXT NOT NULL DEFAULT 'ready'
                         CHECK (status IN ('ready','failed','superseded')),
        error            TEXT NOT NULL DEFAULT '',
        created_at       INTEGER NOT NULL,
        FOREIGN KEY (profile_key, platform, note_id)
            REFERENCES profile_cues(profile_key, platform, note_id) ON DELETE CASCADE,
        FOREIGN KEY (skill_version_id) REFERENCES skill_versions(version_id)
    )""",
    """CREATE TABLE IF NOT EXISTS observations (
        obs_id            INTEGER PRIMARY KEY AUTOINCREMENT,
        client_action_id  TEXT NOT NULL UNIQUE,
        profile_key       TEXT NOT NULL,
        platform          TEXT NOT NULL,
        note_id           TEXT NOT NULL,
        action            TEXT NOT NULL CHECK (action IN ('reply','skip')),
        phase             TEXT NOT NULL CHECK (phase IN ('observe','assist')),
        draft_id          INTEGER,
        draft_visible     INTEGER NOT NULL DEFAULT 0 CHECK (draft_visible IN (0, 1)),
        human_reply       TEXT NOT NULL DEFAULT '',
        skip_reason       TEXT NOT NULL DEFAULT '',
        human_note        TEXT NOT NULL DEFAULT '',
        supersedes_obs_id INTEGER,
        created_at        INTEGER NOT NULL,
        CHECK (
            (phase = 'observe' AND draft_id IS NULL AND draft_visible = 0)
            OR phase = 'assist'
        ),
        CHECK (
            (action = 'reply' AND length(trim(human_reply)) > 0)
            OR (action = 'skip' AND length(trim(skip_reason)) > 0)
        ),
        FOREIGN KEY (profile_key, platform, note_id)
            REFERENCES profile_cues(profile_key, platform, note_id) ON DELETE CASCADE,
        FOREIGN KEY (draft_id) REFERENCES drafts(draft_id),
        FOREIGN KEY (supersedes_obs_id) REFERENCES observations(obs_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_observations_profile_action
        ON observations (profile_key, action, obs_id DESC)""",
    """CREATE TABLE IF NOT EXISTS deliveries (
        delivery_id       INTEGER PRIMARY KEY AUTOINCREMENT,
        obs_id            INTEGER NOT NULL UNIQUE,
        platform          TEXT NOT NULL,
        note_id           TEXT NOT NULL,
        account_label     TEXT NOT NULL DEFAULT 'main',
        mode              TEXT NOT NULL DEFAULT 'manual_handoff'
                          CHECK (mode IN ('manual_handoff')),
        status            TEXT NOT NULL DEFAULT 'handed_off'
                          CHECK (status IN (
                              'handed_off','posted','publicly_verified',
                              'not_visible','deleted','unknown'
                          )),
        posted_text       TEXT,
        posted_comment_id TEXT NOT NULL DEFAULT '',
        handed_off_at     INTEGER NOT NULL,
        posted_at         INTEGER,
        updated_at        INTEGER NOT NULL,
        FOREIGN KEY (obs_id) REFERENCES observations(obs_id) ON DELETE CASCADE,
        FOREIGN KEY (platform, note_id) REFERENCES cues(platform, note_id) ON DELETE CASCADE
    )""",
    """CREATE INDEX IF NOT EXISTS idx_deliveries_note_account
        ON deliveries (platform, note_id, account_label)""",
    """CREATE TABLE IF NOT EXISTS visibility_checks (
        check_id           INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery_id        INTEGER NOT NULL,
        checked_at         INTEGER NOT NULL,
        checker            TEXT NOT NULL CHECK (checker IN ('manual','small_account')),
        result             TEXT NOT NULL
                           CHECK (result IN ('visible','not_found','note_gone','unknown')),
        matched_comment_id TEXT NOT NULL DEFAULT '',
        similarity         REAL,
        note               TEXT NOT NULL DEFAULT '',
        FOREIGN KEY (delivery_id) REFERENCES deliveries(delivery_id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS risk_cooldowns (
        platform TEXT PRIMARY KEY,
        until    INTEGER NOT NULL,
        reason   TEXT NOT NULL DEFAULT '',
        run_id   INTEGER,
        set_at   INTEGER NOT NULL,
        FOREIGN KEY (run_id) REFERENCES runs(run_id)
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_obs_supersedes_unique
        ON observations (supersedes_obs_id)
        WHERE supersedes_obs_id IS NOT NULL""",
    """CREATE VIEW IF NOT EXISTS v_effective_observations AS
        SELECT o.*
        FROM observations o
        WHERE NOT EXISTS (
            SELECT 1 FROM observations newer
            WHERE newer.supersedes_obs_id = o.obs_id
        )""",
    """CREATE VIEW IF NOT EXISTS v_export_cues AS
        SELECT
            platform, note_id, origin, url, note_type, title, body, tags_json,
            author_id, author_name, published_at, likes, collects, comments_count,
            shares, first_seen_at, content_fetched_at, updated_at
        FROM cues
        WHERE platform != 'manual'""",
)


class SchemaMismatch(Exception):
    pass


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _validate_existing_schema(conn: sqlite3.Connection) -> None:
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current < SCHEMA_VERSION:
        raise SchemaMismatch(
            f"库的结构版本是 {current}，低于当前代码要求的 {SCHEMA_VERSION}。"
            "请先在终端运行一次 cuecraft status 完成升级。"
        )
    if current > SCHEMA_VERSION:
        raise SchemaMismatch(
            f"库的结构版本是 {current}，比代码认识的 {SCHEMA_VERSION} 新。请更新代码。"
        )


def _has_unmerged_wal(resolved_db: Path) -> bool:
    wal_path = Path(f"{resolved_db}-wal")
    try:
        return wal_path.is_file() and wal_path.stat().st_size > 0
    except OSError:
        return True


def connect_existing(db_path: Path, *, readonly: bool = True) -> sqlite3.Connection:
    """打开已初始化的现有 SQLite 库（绝不新建目录/空库，绝不执行静默迁移）。

    只读连接强制使用 SQLite 原生 mode=ro + PRAGMA query_only=ON，避免关闭读写连接时
    触发 WAL checkpoint 改写主库字节。仅当 mode=ro 因缺少 sidecar 或只读目录失败且确认
    不存在未合并 WAL（无 -wal 或 0 字节）时，才回退到 mode=ro&immutable=1。
    """
    if not db_path.is_file():
        raise FileNotFoundError("数据库还没初始化，在终端运行 cuecraft init。")
    resolved = db_path.resolve()
    base_uri = resolved.as_uri()

    if readonly:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"{base_uri}?mode=ro", uri=True, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA query_only=ON")
            _validate_existing_schema(conn)
            return conn
        except sqlite3.OperationalError:
            if conn is not None:
                conn.close()
                conn = None
            if _has_unmerged_wal(resolved):
                raise
            # 确认无未合并 WAL 后再以 immutable 只读打开，兼容无 sidecar 的 SQLite 与只读目录
            conn = sqlite3.connect(
                f"{base_uri}?mode=ro&immutable=1", uri=True, isolation_level=None
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA query_only=ON")
                _validate_existing_schema(conn)
                return conn
            except BaseException:
                conn.close()
                raise
        except BaseException:
            if conn is not None:
                conn.close()
            raise

    conn = sqlite3.connect(f"{base_uri}?mode=rw", uri=True, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        _validate_existing_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式 BEGIN IMMEDIATE 写事务；若已在事务中则用 SAVEPOINT 嵌套。"""
    if conn.in_transaction:
        sp = f"sp_{uuid.uuid4().hex[:12]}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
        except BaseException:
            conn.execute(f"ROLLBACK TO {sp}")
            conn.execute(f"RELEASE {sp}")
            raise
        conn.execute(f"RELEASE {sp}")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _linearize_legacy_observation_forks(conn: sqlite3.Connection) -> None:
    """升级旧库时把遗留的同父版本分叉修订按 obs_id 升序串成线性链，确保唯一索引可平滑创建。"""
    has_obs = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observations'"
        ).fetchone()
        is not None
    )
    if not has_obs:
        return
    dup_parents = conn.execute(
        """SELECT DISTINCT profile_key, platform, note_id
           FROM observations
           WHERE supersedes_obs_id IS NOT NULL
           GROUP BY supersedes_obs_id
           HAVING COUNT(*) > 1"""
    ).fetchall()
    if not dup_parents:
        return
    for grp in dup_parents:
        rows = conn.execute(
            """SELECT obs_id FROM observations
               WHERE profile_key=? AND platform=? AND note_id=?
               ORDER BY obs_id ASC""",
            (grp["profile_key"], grp["platform"], grp["note_id"]),
        ).fetchall()
        prev_id: int | None = None
        for r in rows:
            oid = int(r["obs_id"])
            conn.execute(
                "UPDATE observations SET supersedes_obs_id=? WHERE obs_id=?",
                (prev_id, oid),
            )
            prev_id = oid


def init(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RuntimeError("db.init 要在没有未提交改动的连接上调用")
    with write_tx(conn):
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current > SCHEMA_VERSION:
            raise SchemaMismatch(
                f"库的结构版本是 {current}，比代码认识的 {SCHEMA_VERSION} 新。请更新代码。"
            )
        for stmt in DDL_STATEMENTS:
            if "idx_obs_supersedes_unique" in stmt:
                _linearize_legacy_observation_forks(conn)
            conn.execute(stmt)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def start_run(conn: sqlite3.Connection, profile_key: str, platform: str, keyword: str = "") -> int:
    with write_tx(conn):
        cur = conn.execute(
            """INSERT INTO runs (profile_key, platform, keyword, started_at, status)
               VALUES (?,?,?,?,'running')""",
            (profile_key, platform, keyword, int(time.time())),
        )
        return int(cur.lastrowid)


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    stop_reason: str = "",
    *,
    filter_verified: bool | None = None,
    found_count: int | None = None,
    new_count: int | None = None,
    detail_pages: int | None = None,
    stale_count: int | None = None,
) -> None:
    sets = ["finished_at=?", "status=?", "stop_reason=?"]
    params: list[Any] = [int(time.time()), status, stop_reason]
    if filter_verified is not None:
        sets.append("filter_verified=?")
        params.append(1 if filter_verified else 0)
    if found_count is not None:
        sets.append("found_count=?")
        params.append(found_count)
    if new_count is not None:
        sets.append("new_count=?")
        params.append(new_count)
    if detail_pages is not None:
        sets.append("detail_pages=?")
        params.append(detail_pages)
    if stale_count is not None:
        sets.append("stale_count=?")
        params.append(stale_count)
    params.append(run_id)
    with write_tx(conn):
        conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE run_id=?", params)


def set_cooldown(
    conn: sqlite3.Connection,
    platform: str,
    until: int,
    reason: str,
    run_id: int | None = None,
) -> None:
    now = int(time.time())
    with write_tx(conn):
        conn.execute(
            """INSERT INTO risk_cooldowns (platform, until, reason, run_id, set_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(platform) DO UPDATE SET
                 until=MAX(risk_cooldowns.until, excluded.until),
                 reason=excluded.reason,
                 run_id=COALESCE(excluded.run_id, risk_cooldowns.run_id),
                 set_at=excluded.set_at""",
            (platform, until, reason, run_id, now),
        )


def active_cooldown(
    conn: sqlite3.Connection, platform: str, *, now: int | None = None
) -> sqlite3.Row | None:
    ts = int(time.time()) if now is None else now
    row = conn.execute(
        "SELECT * FROM risk_cooldowns WHERE platform=? AND until > ?",
        (platform, ts),
    ).fetchone()
    return row


def clear_cooldown(conn: sqlite3.Connection, platform: str) -> None:
    with write_tx(conn):
        conn.execute("DELETE FROM risk_cooldowns WHERE platform=?", (platform,))


def upsert_cue(conn: sqlite3.Connection, cue: Cue) -> bool:
    """写入或补充一条平台内容事实。空值不会覆盖已有非空字段。返回 True 表示首次入库。"""
    now = int(time.time())
    tags_json = json.dumps(cue.tags, ensure_ascii=False)
    raw_json = json.dumps(cue.raw, ensure_ascii=False)
    with write_tx(conn):
        existed = (
            conn.execute(
                "SELECT 1 FROM cues WHERE platform=? AND note_id=?",
                (cue.platform, cue.note_id),
            ).fetchone()
            is not None
        )
        conn.execute(
            """INSERT INTO cues (
                 platform, note_id, origin, url, note_type, title, body, tags_json,
                 author_id, author_name, published_at, likes, collects, comments_count,
                 shares, raw_json, first_seen_at, content_fetched_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(platform, note_id) DO UPDATE SET
                 origin=COALESCE(NULLIF(excluded.origin, ''), cues.origin),
                 url=COALESCE(NULLIF(excluded.url, ''), cues.url),
                 note_type=CASE
                   WHEN excluded.note_type != 'unknown' THEN excluded.note_type
                   ELSE cues.note_type
                 END,
                 title=COALESCE(NULLIF(excluded.title, ''), cues.title),
                 body=COALESCE(NULLIF(excluded.body, ''), cues.body),
                 tags_json=CASE
                   WHEN excluded.tags_json != '[]' THEN excluded.tags_json
                   ELSE cues.tags_json
                 END,
                 author_id=COALESCE(NULLIF(excluded.author_id, ''), cues.author_id),
                 author_name=COALESCE(NULLIF(excluded.author_name, ''), cues.author_name),
                 published_at=COALESCE(excluded.published_at, cues.published_at),
                 likes=COALESCE(excluded.likes, cues.likes),
                 collects=COALESCE(excluded.collects, cues.collects),
                 comments_count=COALESCE(excluded.comments_count, cues.comments_count),
                 shares=COALESCE(excluded.shares, cues.shares),
                 raw_json=CASE
                   WHEN excluded.raw_json != '{}' THEN excluded.raw_json
                   ELSE cues.raw_json
                 END,
                 content_fetched_at=COALESCE(excluded.content_fetched_at, cues.content_fetched_at),
                 updated_at=excluded.updated_at""",
            (
                cue.platform,
                cue.note_id,
                cue.origin,
                cue.url,
                cue.note_type,
                cue.title,
                cue.body,
                tags_json,
                cue.author_id,
                cue.author_name,
                cue.published_at,
                cue.likes,
                cue.collects,
                cue.comments_count,
                cue.shares,
                raw_json,
                now,
                cue.content_fetched_at,
                now,
            ),
        )
        return not existed


def save_access(
    conn: sqlite3.Connection, platform: str, note_id: str, access: NoteAccess
) -> None:
    with write_tx(conn):
        conn.execute(
            """INSERT INTO note_access (platform, note_id, xsec_token, xsec_source, observed_at)
               VALUES (?,?,?,?,?)
               ON CONFLICT(platform, note_id) DO UPDATE SET
                 xsec_token=COALESCE(NULLIF(excluded.xsec_token, ''), note_access.xsec_token),
                 xsec_source=COALESCE(NULLIF(excluded.xsec_source, ''), note_access.xsec_source),
                 observed_at=excluded.observed_at""",
            (platform, note_id, access.xsec_token, access.xsec_source, access.observed_at),
        )


def get_valid_access(
    conn: sqlite3.Connection,
    platform: str,
    note_id: str,
    *,
    ttl_hours: float,
    now: int | None = None,
) -> dict[str, Any] | None:
    """读取未过期的临时访问凭证（超过 token_ttl_hours 返回 None）。"""
    row = conn.execute(
        """SELECT xsec_token, xsec_source, observed_at
           FROM note_access
           WHERE platform=? AND note_id=?""",
        (platform, note_id),
    ).fetchone()
    if row is None:
        return None
    token = str(row["xsec_token"] or "").strip()
    if not token:
        return None
    if ttl_hours <= 0:
        return None
    current = int(time.time()) if now is None else int(now)
    observed_at = int(row["observed_at"] or 0)
    if (current - observed_at) > ttl_hours * 3600:
        return None
    return {
        "xsec_token": token,
        "xsec_source": str(row["xsec_source"] or ""),
        "observed_at": observed_at,
    }


def save_images(
    conn: sqlite3.Connection, platform: str, note_id: str, images: list[CueImage]
) -> int:
    with write_tx(conn):
        for img in images:
            existing = conn.execute(
                "SELECT image_key, url FROM cue_images WHERE platform=? AND note_id=? AND idx=?",
                (platform, note_id, img.idx),
            ).fetchone()
            source_changed = False
            if existing is not None:
                old_key = str(existing["image_key"] or "")
                old_url = str(existing["url"] or "")
                if img.image_key and old_key and img.image_key != old_key:
                    source_changed = True
                elif (
                    img.url
                    and old_url
                    and img.url != old_url
                    and (not img.image_key or img.image_key != old_key)
                ):
                    source_changed = True

            if source_changed:
                conn.execute(
                    """UPDATE cue_images
                       SET image_key=?,
                           url=?,
                           local_relpath=?,
                           mime=?,
                           bytes=?,
                           sha256=?,
                           fetch_status=?,
                           fetch_error=?,
                           fetched_at=?,
                           ocr_text=?,
                           ocr_backend=?,
                           ocr_model=?,
                           ocr_status=?,
                           ocr_at=?
                       WHERE platform=? AND note_id=? AND idx=?""",
                    (
                        img.image_key,
                        img.url,
                        img.local_relpath,
                        img.mime,
                        img.bytes_size,
                        img.sha256,
                        img.fetch_status,
                        img.fetch_error,
                        img.fetched_at,
                        img.ocr_text,
                        img.ocr_backend,
                        img.ocr_model,
                        img.ocr_status,
                        img.ocr_at,
                        platform,
                        note_id,
                        img.idx,
                    ),
                )
                continue

            conn.execute(
                """INSERT INTO cue_images (
                     platform, note_id, idx, image_key, url, local_relpath, mime,
                     bytes, sha256, fetch_status, fetch_error, fetched_at,
                     ocr_text, ocr_backend, ocr_model, ocr_status, ocr_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(platform, note_id, idx) DO UPDATE SET
                     image_key=COALESCE(NULLIF(excluded.image_key, ''), cue_images.image_key),
                     url=COALESCE(NULLIF(excluded.url, ''), cue_images.url),
                     local_relpath=COALESCE(
                       NULLIF(excluded.local_relpath, ''), cue_images.local_relpath
                     ),
                     mime=COALESCE(NULLIF(excluded.mime, ''), cue_images.mime),
                     bytes=COALESCE(excluded.bytes, cue_images.bytes),
                     sha256=COALESCE(NULLIF(excluded.sha256, ''), cue_images.sha256),
                     fetch_status=CASE
                       WHEN excluded.fetch_status != 'pending' THEN excluded.fetch_status
                       ELSE cue_images.fetch_status
                     END,
                     fetch_error=CASE
                       WHEN excluded.fetch_status != 'pending' THEN excluded.fetch_error
                       ELSE cue_images.fetch_error
                     END,
                     fetched_at=COALESCE(excluded.fetched_at, cue_images.fetched_at),
                     ocr_text=CASE
                       WHEN excluded.ocr_status != 'pending' THEN excluded.ocr_text
                       ELSE cue_images.ocr_text
                     END,
                     ocr_backend=CASE
                       WHEN excluded.ocr_status != 'pending' THEN excluded.ocr_backend
                       ELSE cue_images.ocr_backend
                     END,
                     ocr_model=CASE
                       WHEN excluded.ocr_status != 'pending' THEN excluded.ocr_model
                       ELSE cue_images.ocr_model
                     END,
                     ocr_status=CASE
                       WHEN excluded.ocr_status != 'pending' THEN excluded.ocr_status
                       ELSE cue_images.ocr_status
                     END,
                     ocr_at=COALESCE(excluded.ocr_at, cue_images.ocr_at)""",
                (
                    platform,
                    note_id,
                    img.idx,
                    img.image_key,
                    img.url,
                    img.local_relpath,
                    img.mime,
                    img.bytes_size,
                    img.sha256,
                    img.fetch_status,
                    img.fetch_error,
                    img.fetched_at,
                    img.ocr_text,
                    img.ocr_backend,
                    img.ocr_model,
                    img.ocr_status,
                    img.ocr_at,
                ),
            )
    return len(images)


def save_comments(conn: sqlite3.Connection, comments: list[CueComment]) -> int:
    now = int(time.time())
    with write_tx(conn):
        for idx, c in enumerate(comments):
            conn.execute(
                """INSERT INTO cue_comments (
                     platform, note_id, comment_id, text, likes, published_at,
                     author_name, parent_id, rank, fetched_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(platform, note_id, comment_id) DO UPDATE SET
                     text=excluded.text,
                     likes=COALESCE(excluded.likes, cue_comments.likes),
                     published_at=COALESCE(excluded.published_at, cue_comments.published_at),
                     author_name=COALESCE(
                       NULLIF(excluded.author_name, ''), cue_comments.author_name
                     ),
                     parent_id=COALESCE(NULLIF(excluded.parent_id, ''), cue_comments.parent_id),
                     rank=excluded.rank,
                     fetched_at=excluded.fetched_at""",
                (
                    c.platform,
                    c.note_id,
                    c.comment_id,
                    c.text,
                    c.likes,
                    c.published_at,
                    c.author_name,
                    c.parent_id,
                    c.rank or idx,
                    c.fetched_at or now,
                ),
            )
    return len(comments)


def known_ids(conn: sqlite3.Connection, platform: str, note_ids: Iterable[str]) -> set[str]:
    """返回已有正文/配图/评论内容的 note_id（仅导入 URL 的空壳条目除外，允许后续补齐详情）。"""
    ids = [nid for nid in note_ids if nid]
    if not ids:
        return set()
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"""SELECT c.note_id FROM cues c
            WHERE c.platform=?
              AND (
                c.title != ''
                OR c.body != ''
                OR EXISTS (
                    SELECT 1 FROM cue_images ci
                    WHERE ci.platform=c.platform AND ci.note_id=c.note_id
                )
                OR EXISTS (
                    SELECT 1 FROM cue_comments cc
                    WHERE cc.platform=c.platform AND cc.note_id=c.note_id
                )
              )
              AND c.note_id IN ({placeholders})""",
        (platform, *ids),
    ).fetchall()
    return {str(r["note_id"]) for r in rows}


def enqueue(
    conn: sqlite3.Connection,
    profile_key: str,
    platform: str,
    note_id: str,
    *,
    source_keyword: str = "",
    run_id: int | None = None,
    status: str = "new",
    triage_score: float | None = None,
    triage_reason: str = "",
    account_label: str = "",
) -> bool:
    """将帖子加入指定分组队列；同主号已交接的晚入队条目自动标为 handled_elsewhere。"""
    now = int(time.time())
    effective_status = status
    with write_tx(conn):
        if account_label and effective_status in ("new", "filtered", "drafted"):
            handed = conn.execute(
                """SELECT 1
                   FROM deliveries d
                   JOIN observations o ON o.obs_id = d.obs_id
                   WHERE d.platform=? AND d.note_id=? AND d.account_label=?
                     AND o.profile_key != ?
                   LIMIT 1""",
                (platform, note_id, account_label, profile_key),
            ).fetchone()
            if handed is not None:
                effective_status = "handled_elsewhere"
        cur = conn.execute(
            """INSERT OR IGNORE INTO profile_cues (
                 profile_key, platform, note_id, source_keyword, first_run_id,
                 status, triage_score, triage_reason, queued_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (
                profile_key,
                platform,
                note_id,
                source_keyword,
                run_id,
                effective_status,
                triage_score,
                triage_reason,
                now,
                now,
            ),
        )
        return cur.rowcount > 0


def update_queue_triage(
    conn: sqlite3.Connection,
    profile_key: str,
    platform: str,
    note_id: str,
    *,
    status: str,
    triage_score: float | None = None,
    triage_reason: str = "",
) -> None:
    """更新待处理条目的初筛结果（不覆盖已交接/已跳过的条目）。"""
    with write_tx(conn):
        conn.execute(
            """UPDATE profile_cues
               SET status=?, triage_score=COALESCE(?, triage_score),
                   triage_reason=?, updated_at=?
               WHERE profile_key=? AND platform=? AND note_id=?
                 AND status IN ('new', 'filtered', 'expired')""",
            (status, triage_score, triage_reason, int(time.time()), profile_key, platform, note_id),
        )


def queue(
    conn: sqlite3.Connection,
    profile_key: str,
    *,
    status: str = "new",
    limit: int = 50,
    offset: int = 0,
    search: str = "",
) -> list[sqlite3.Row]:
    where = ["pc.profile_key = ?"]
    params: list[Any] = [profile_key]
    if status and status != "all":
        where.append("pc.status = ?")
        params.append(status)
    if search.strip():
        like = f"%{search.strip()}%"
        where.append(
            "(c.title LIKE ? OR c.body LIKE ? OR EXISTS ("
            "SELECT 1 FROM cue_images ci WHERE ci.platform=c.platform "
            "AND ci.note_id=c.note_id AND ci.ocr_text LIKE ?))"
        )
        params.extend([like, like, like])
    params.extend([limit, offset])
    return conn.execute(
        f"""SELECT pc.*, c.origin, c.url, c.note_type, c.title, c.body, c.tags_json,
                   c.author_id, c.author_name, c.published_at, c.likes, c.collects,
                   c.comments_count, c.shares,
                   (SELECT COUNT(*) FROM cue_images ci
                    WHERE ci.platform=c.platform AND ci.note_id=c.note_id) AS image_count
            FROM profile_cues pc
            JOIN cues c ON c.platform=pc.platform AND c.note_id=pc.note_id
            WHERE {' AND '.join(where)}
            ORDER BY COALESCE(pc.triage_score, 0.0) DESC,
                     COALESCE(c.published_at, pc.queued_at) DESC,
                     pc.queued_at DESC
            LIMIT ? OFFSET ?""",
        params,
    ).fetchall()


def get_cue_detail(
    conn: sqlite3.Connection, profile_key: str, platform: str, note_id: str
) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT pc.*, c.origin, c.url, c.note_type, c.title, c.body, c.tags_json,
                  c.author_id, c.author_name, c.published_at, c.likes, c.collects,
                  c.comments_count, c.shares, c.first_seen_at, c.content_fetched_at
           FROM profile_cues pc
           JOIN cues c ON c.platform=pc.platform AND c.note_id=pc.note_id
           WHERE pc.profile_key=? AND pc.platform=? AND pc.note_id=?""",
        (profile_key, platform, note_id),
    ).fetchone()
    if row is None:
        return None
    images = conn.execute(
        """SELECT idx, image_key, url, local_relpath, mime, bytes, fetch_status,
                  fetch_error, ocr_text, ocr_backend, ocr_status
           FROM cue_images
           WHERE platform=? AND note_id=?
           ORDER BY idx ASC""",
        (platform, note_id),
    ).fetchall()
    comments = conn.execute(
        """SELECT comment_id, text, likes, published_at, author_name, parent_id, rank
           FROM cue_comments
           WHERE platform=? AND note_id=?
           ORDER BY rank ASC, COALESCE(likes, 0) DESC""",
        (platform, note_id),
    ).fetchall()
    observations = conn.execute(
        """SELECT * FROM observations
           WHERE profile_key=? AND platform=? AND note_id=?
           ORDER BY obs_id DESC""",
        (profile_key, platform, note_id),
    ).fetchall()
    deliveries = conn.execute(
        """SELECT d.*, o.profile_key, o.human_reply
           FROM deliveries d
           JOIN observations o ON o.obs_id = d.obs_id
           WHERE o.profile_key=? AND d.platform=? AND d.note_id=?
           ORDER BY d.delivery_id DESC""",
        (profile_key, platform, note_id),
    ).fetchall()
    checks_by_delivery: dict[int, list[dict[str, Any]]] = {}
    for d in deliveries:
        did = int(d["delivery_id"])
        checks_by_delivery[did] = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM visibility_checks WHERE delivery_id=? ORDER BY check_id DESC",
                (did,),
            ).fetchall()
        ]
    return {
        "cue": dict(row),
        "images": [dict(r) for r in images],
        "comments": [dict(r) for r in comments],
        "observations": [dict(r) for r in observations],
        "deliveries": [
            {**dict(d), "checks": checks_by_delivery.get(int(d["delivery_id"]), [])}
            for d in deliveries
        ],
    }


def record_observation(
    conn: sqlite3.Connection,
    obs: Observation,
    *,
    sibling_profiles_same_account: Iterable[str] = (),
) -> int:
    """同一事务内幂等落库观察样本、强校验并发前置条件、创建独立 delivery 并标记同主号其他分组。"""
    action_id = obs.client_action_id.strip() or uuid.uuid4().hex
    now = obs.created_at or int(time.time())
    with write_tx(conn):
        existing = conn.execute(
            """SELECT obs_id, profile_key, platform, note_id, action
               FROM observations WHERE client_action_id=?""",
            (action_id,),
        ).fetchone()
        if existing is not None:
            if (
                str(existing["profile_key"]) != obs.profile_key
                or str(existing["platform"]) != obs.platform
                or str(existing["note_id"]) != obs.note_id
                or str(existing["action"]) != obs.action
            ):
                raise ConflictError("client_action_id 已被其他条目或动作占用")
            return int(existing["obs_id"])

        pc_row = conn.execute(
            """SELECT status FROM profile_cues
               WHERE profile_key=? AND platform=? AND note_id=?""",
            (obs.profile_key, obs.platform, obs.note_id),
        ).fetchone()
        if pc_row is not None and obs.action == "reply":
            if str(pc_row["status"]) == "handled_elsewhere":
                raise ConflictError("该帖子已由同主号其他分组处理，不能重复交接")
            if obs.account_label:
                sibling_delivery = conn.execute(
                    """SELECT 1
                       FROM deliveries d
                       JOIN observations o ON o.obs_id = d.obs_id
                       WHERE d.platform=? AND d.note_id=? AND d.account_label=?
                         AND o.profile_key != ?
                       LIMIT 1""",
                    (obs.platform, obs.note_id, obs.account_label, obs.profile_key),
                ).fetchone()
                if sibling_delivery is not None:
                    raise ConflictError("同主号已在其他分组交接过该帖子，请刷新后查看")

        if pc_row is not None:
            head_rows = conn.execute(
                """SELECT obs_id FROM v_effective_observations
                   WHERE profile_key=? AND platform=? AND note_id=?
                   ORDER BY obs_id DESC""",
                (obs.profile_key, obs.platform, obs.note_id),
            ).fetchall()
            current_head = int(head_rows[0]["obs_id"]) if head_rows else None
            if current_head is None:
                if obs.supersedes_obs_id is not None:
                    raise ConflictError("supersedes_obs_id 无效：该条目尚无既有观察记录")
            elif obs.supersedes_obs_id != current_head:
                raise ConflictError("该条目已有更新的观察记录，请刷新页面后重试")

        try:
            cur = conn.execute(
                """INSERT INTO observations (
                     client_action_id, profile_key, platform, note_id, action, phase,
                     draft_id, draft_visible, human_reply, skip_reason, human_note,
                     supersedes_obs_id, created_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    action_id,
                    obs.profile_key,
                    obs.platform,
                    obs.note_id,
                    obs.action,
                    obs.phase,
                    obs.draft_id,
                    1 if obs.draft_visible else 0,
                    obs.human_reply,
                    obs.skip_reason,
                    obs.human_note,
                    obs.supersedes_obs_id,
                    now,
                ),
            )
        except sqlite3.IntegrityError as e:
            if "supersedes_obs_id" in str(e):
                raise ConflictError("并发修订冲突：该观察记录已被其他提交覆盖，请刷新后重试") from e
            raise
        obs_id = int(cur.lastrowid)
        new_status = "handed_off" if obs.action == "reply" else "skipped"
        conn.execute(
            """UPDATE profile_cues
               SET status=?, updated_at=?
               WHERE profile_key=? AND platform=? AND note_id=?""",
            (new_status, now, obs.profile_key, obs.platform, obs.note_id),
        )
        if obs.action == "reply":
            conn.execute(
                """INSERT INTO deliveries (
                     obs_id, platform, note_id, account_label, mode, status,
                     handed_off_at, updated_at
                   ) VALUES (?,?,?,?, 'manual_handoff', 'handed_off', ?, ?)""",
                (obs_id, obs.platform, obs.note_id, obs.account_label, now, now),
            )
            siblings = [s for s in sibling_profiles_same_account if s != obs.profile_key]
            if siblings:
                placeholders = ",".join("?" for _ in siblings)
                conn.execute(
                    f"""UPDATE profile_cues
                        SET status='handled_elsewhere', updated_at=?
                        WHERE platform=? AND note_id=?
                          AND profile_key IN ({placeholders})
                          AND status IN ('new', 'filtered', 'drafted')""",
                    (now, obs.platform, obs.note_id, *siblings),
                )
        return obs_id


def mark_posted(
    conn: sqlite3.Connection,
    delivery_id: int,
    *,
    posted_text: str | None = None,
    posted_comment_id: str | None = None,
) -> None:
    """记录实际发出定稿与发出时间，保留已有的公开可见性核验结论不被回退。"""
    now = int(time.time())
    with write_tx(conn):
        cur = conn.execute(
            """UPDATE deliveries
               SET status=CASE WHEN status = 'handed_off' THEN 'posted' ELSE status END,
                   posted_text=COALESCE(?, posted_text),
                   posted_comment_id=COALESCE(NULLIF(?, ''), posted_comment_id),
                   posted_at=COALESCE(posted_at, ?),
                   updated_at=?
               WHERE delivery_id=?""",
            (posted_text, posted_comment_id or "", now, now, delivery_id),
        )
        if cur.rowcount == 0:
            raise LookupError(f"找不到交接记录：{delivery_id}")


def add_visibility_check(
    conn: sqlite3.Connection,
    delivery_id: int,
    *,
    checker: str,
    result: str,
    matched_comment_id: str = "",
    similarity: float | None = None,
    note: str = "",
) -> int:
    """只追加抽检记录，并同步更新 delivery 当前可见性状态。"""
    now = int(time.time())
    status_map = {
        "visible": "publicly_verified",
        "not_found": "not_visible",
        "note_gone": "deleted",
        "unknown": "unknown",
    }
    if result not in status_map:
        raise ValueError(f"不支持的抽检结果：{result}")
    with write_tx(conn):
        cur = conn.execute(
            """INSERT INTO visibility_checks (
                 delivery_id, checked_at, checker, result, matched_comment_id, similarity, note
               ) VALUES (?,?,?,?,?,?,?)""",
            (delivery_id, now, checker, result, matched_comment_id, similarity, note),
        )
        conn.execute(
            """UPDATE deliveries
               SET status=?,
                   posted_comment_id=COALESCE(NULLIF(?, ''), posted_comment_id),
                   updated_at=?
               WHERE delivery_id=?""",
            (status_map[result], matched_comment_id, now, delivery_id),
        )
        return int(cur.lastrowid)


def create_skill_version(
    conn: sqlite3.Connection,
    *,
    profile_key: str,
    slug: str,
    kind: str,
    parent_version_id: int | None = None,
    status: str = "proposed",
    content_sha256: str = "",
    proposal_path: str = "",
    backup_dir: str = "",
    sample_count: int = 0,
    obs_watermark: int = 0,
    model: str = "",
    prompt_hash: str = "",
    summary: str = "",
) -> int:
    now = int(time.time())
    applied_at = now if status == "applied" else None
    with write_tx(conn):
        cur = conn.execute(
            """INSERT INTO skill_versions (
                 profile_key, slug, kind, parent_version_id, status, content_sha256,
                 proposal_path, backup_dir, sample_count, obs_watermark, model,
                 prompt_hash, summary, created_at, applied_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                profile_key,
                slug,
                kind,
                parent_version_id,
                status,
                content_sha256,
                proposal_path,
                backup_dir,
                sample_count,
                obs_watermark,
                model,
                prompt_hash,
                summary,
                now,
                applied_at,
            ),
        )
        return int(cur.lastrowid)


def get_skill_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM skill_versions WHERE version_id=?",
        (version_id,),
    ).fetchone()


def latest_applied_skill(conn: sqlite3.Connection, profile_key: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM skill_versions
           WHERE profile_key=? AND status='applied'
           ORDER BY version_id DESC LIMIT 1""",
        (profile_key,),
    ).fetchone()


def save_draft(
    conn: sqlite3.Connection,
    *,
    profile_key: str,
    platform: str,
    note_id: str,
    skill_version_id: int,
    model: str,
    prompt_hash: str,
    draft_text: str,
    evidence: list[dict[str, Any]] | None = None,
) -> int:
    now = int(time.time())
    with write_tx(conn):
        conn.execute(
            """UPDATE drafts SET status='superseded'
               WHERE profile_key=? AND platform=? AND note_id=? AND status='ready'""",
            (profile_key, platform, note_id),
        )
        cur = conn.execute(
            """INSERT INTO drafts (
                 profile_key, platform, note_id, skill_version_id, model,
                 prompt_hash, draft_text, evidence_json, status, created_at
               ) VALUES (?,?,?,?,?,?,?,?,'ready',?)""",
            (
                profile_key,
                platform,
                note_id,
                skill_version_id,
                model,
                prompt_hash,
                draft_text,
                json.dumps(evidence or [], ensure_ascii=False),
                now,
            ),
        )
        conn.execute(
            """UPDATE profile_cues SET status='drafted', updated_at=?
               WHERE profile_key=? AND platform=? AND note_id=? AND status='new'""",
            (now, profile_key, platform, note_id),
        )
        return int(cur.lastrowid)


def latest_draft(
    conn: sqlite3.Connection, profile_key: str, platform: str, note_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT * FROM drafts
           WHERE profile_key=? AND platform=? AND note_id=? AND status='ready'
           ORDER BY draft_id DESC LIMIT 1""",
        (profile_key, platform, note_id),
    ).fetchone()


def training_samples(
    conn: sqlite3.Connection,
    profile_key: str,
    *,
    since_obs_id: int = 0,
    before_obs_id: int | None = None,
    limit: int = 40,
) -> list[TrainingSample]:
    """从 v_effective_observations 读取最新有效学习样本（自动关联原帖、OCR文字、热评与草稿）。

    若主号在 App 端修改了实际发出正文（deliveries.posted_text），优先以 posted_text 为准。
    """
    where = ["o.profile_key = ?", "o.obs_id > ?"]
    params: list[Any] = [profile_key, since_obs_id]
    if before_obs_id is not None:
        where.append("o.obs_id < ?")
        params.append(before_obs_id)
    params.append(limit)
    rows = conn.execute(
        f"""SELECT o.obs_id, o.action, o.phase, o.human_reply, o.skip_reason, o.human_note,
                   o.platform, o.note_id,
                   d.draft_text,
                   deliv.posted_text,
                   c.title, c.body
            FROM v_effective_observations o
            JOIN cues c ON c.platform=o.platform AND c.note_id=o.note_id
            LEFT JOIN drafts d ON d.draft_id = o.draft_id
            LEFT JOIN deliveries deliv ON deliv.obs_id = o.obs_id
            WHERE {' AND '.join(where)}
            ORDER BY o.obs_id DESC
            LIMIT ?""",
        params,
    ).fetchall()
    samples: list[TrainingSample] = []
    for r in reversed(rows):
        img_texts = [
            str(x["ocr_text"])
            for x in conn.execute(
                """SELECT ocr_text FROM cue_images
                   WHERE platform=? AND note_id=? AND ocr_text != ''
                   ORDER BY idx ASC""",
                (r["platform"], r["note_id"]),
            ).fetchall()
        ]
        top_comments = [
            str(x["text"])
            for x in conn.execute(
                """SELECT text FROM cue_comments
                   WHERE platform=? AND note_id=?
                   ORDER BY rank ASC, COALESCE(likes, 0) DESC LIMIT 5""",
                (r["platform"], r["note_id"]),
            ).fetchall()
        ]
        final_reply = (r["posted_text"] or r["human_reply"] or "") if r["action"] == "reply" else ""
        samples.append(
            TrainingSample(
                obs_id=int(r["obs_id"]),
                action=str(r["action"]),
                phase=str(r["phase"]),
                post=PostView(
                    title=str(r["title"] or ""),
                    body=str(r["body"] or ""),
                    image_texts=img_texts,
                    top_comments=top_comments,
                ),
                human_reply=str(final_reply),
                skip_reason=str(r["skip_reason"] or ""),
                human_note=str(r["human_note"] or ""),
                draft_text=str(r["draft_text"]) if r["draft_text"] is not None else None,
            )
        )
    return samples


def counts_summary(conn: sqlite3.Connection) -> dict[str, int]:
    cues = conn.execute("SELECT COUNT(*) FROM cues").fetchone()[0]
    pending = conn.execute(
        "SELECT COUNT(*) FROM profile_cues WHERE status IN ('new', 'drafted')"
    ).fetchone()[0]
    replies = conn.execute(
        "SELECT COUNT(*) FROM v_effective_observations WHERE action='reply'"
    ).fetchone()[0]
    skips = conn.execute(
        "SELECT COUNT(*) FROM v_effective_observations WHERE action='skip'"
    ).fetchone()[0]
    skills = conn.execute(
        "SELECT COUNT(*) FROM skill_versions WHERE status='applied'"
    ).fetchone()[0]
    return {
        "cues": int(cues),
        "pending": int(pending),
        "replies": int(replies),
        "skips": int(skips),
        "skills": int(skills),
    }
