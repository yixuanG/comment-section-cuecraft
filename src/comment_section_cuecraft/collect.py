"""只读采集编排：冷却期拦截、预算控制、known_ids 预去重、连续超窗停词与风控持久冷却。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import browser as browser_mod
from . import db, runner, triage
from .config import Config
from .errors import (
    BrowserError,
    CollectError,
    FilterNotApplied,
    ItemUnavailable,
    LoginRequired,
    RiskControl,
)
from .interfaces import CueSource
from .models import Cue, CueImage, KeywordProfile, NoteAccess
from .sources.xiaohongshu import XiaohongshuSource
from .throttle import Throttle


@dataclass
class FetchSummary:
    """一次分组采集运行的统计汇总与退出码。"""

    profile_key: str
    runs: int = 0
    found: int = 0
    new_cues: int = 0
    enqueued: int = 0
    skipped_known: int = 0
    detail_pages: int = 0
    expired: int = 0
    filtered: int = 0
    errors: list[str] = field(default_factory=list)
    stopped_reason: str = ""
    exit_code: int = 0


class _TooManyFailures(Exception):
    pass


def _format_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _load_known_cue_for_triage(
    conn: sqlite3.Connection,
    platform: str,
    note_id: str,
) -> tuple[Cue | None, list[str]]:
    row = conn.execute(
        """SELECT platform, note_id, origin, url, note_type, title, body, tags_json,
                  author_id, author_name, published_at, likes, collects, comments_count,
                  shares, content_fetched_at
           FROM cues WHERE platform=? AND note_id=?""",
        (platform, note_id),
    ).fetchone()
    if row is None:
        return None, []
    try:
        tags = json.loads(row["tags_json"] or "[]")
    except ValueError:
        tags = []
    cue = Cue(
        platform=str(row["platform"]),
        note_id=str(row["note_id"]),
        url=str(row["url"]),
        origin=str(row["origin"] or ""),
        note_type=str(row["note_type"] or "unknown"),
        title=str(row["title"] or ""),
        body=str(row["body"] or ""),
        tags=tags if isinstance(tags, list) else [],
        author_id=str(row["author_id"] or ""),
        author_name=str(row["author_name"] or ""),
        published_at=row["published_at"],
        likes=row["likes"],
        collects=row["collects"],
        comments_count=row["comments_count"],
        shares=row["shares"],
        content_fetched_at=row["content_fetched_at"],
    )
    img_texts = [
        str(r["ocr_text"])
        for r in conn.execute(
            """SELECT ocr_text FROM cue_images
               WHERE platform=? AND note_id=? AND ocr_text != ''
               ORDER BY idx ASC""",
            (platform, note_id),
        ).fetchall()
    ]
    return cue, img_texts


def _read_ocr_texts(conn: sqlite3.Connection, platform: str, note_id: str) -> list[str]:
    return [
        str(r["ocr_text"])
        for r in conn.execute(
            """SELECT ocr_text FROM cue_images
               WHERE platform=? AND note_id=? AND ocr_text != ''
               ORDER BY idx ASC""",
            (platform, note_id),
        ).fetchall()
    ]


def _persist_risk_cooldown(
    conn: sqlite3.Connection,
    cfg: Config,
    platform: str,
    reason: str,
    run_id: int,
) -> None:
    hours = cfg.limits.risk_cooldown_hours
    if hours <= 0:
        return
    until = int(time.time() + hours * 3600)
    db.set_cooldown(conn, platform, until, reason, run_id=run_id)


@contextmanager
def open_xiaohongshu_source(cfg: Config) -> Iterator[XiaohongshuSource]:
    """按平台浏览器资料目录加跨进程互斥锁并启动真浏览器采集源。"""
    with runner.exclusive_lock(cfg.browser_lock_path("xiaohongshu"), label="小红书采集"):
        binary = browser_mod.find_browser(cfg.browser.path)
        opened = browser_mod.launch(
            binary,
            cfg.browser_profile_dir("xiaohongshu"),
            headless=cfg.browser.headless,
            track="/api/sns/web/",
        )
        try:
            throttle = Throttle(cfg.limits.delay_min_seconds, cfg.limits.delay_max_seconds)
            yield XiaohongshuSource(opened.page, throttle)
        finally:
            opened.close()


def run_fetch(
    conn: sqlite3.Connection,
    cfg: Config,
    profile: KeywordProfile,
    *,
    source: CueSource,
    keywords: Sequence[str] | None = None,
    limit: int | None = None,
    force: bool = False,
    image_hook: Callable[[sqlite3.Connection, Config, Cue, list[CueImage]], Any] | None = None,
    log: Callable[[str], None] = print,
) -> FetchSummary:
    """按分组编排多关键词只读采集、预去重、规则初筛、预算控制与风控冷却。"""
    summary = FetchSummary(profile_key=profile.slug)

    cooldown = db.active_cooldown(conn, profile.platform)
    if cooldown is not None and not force:
        until_str = _format_ts(int(cooldown["until"]))
        reason_str = str(cooldown["reason"] or "触发风控或登录失效")
        msg = (
            f"平台 {profile.platform} 当前处于冷却保护期（原因：{reason_str}，"
            f"解锁时间：{until_str}）。若已确认恢复，可加 --force 强制运行。"
        )
        log(msg)
        summary.stopped_reason = msg
        summary.exit_code = 3
        return summary

    if cooldown is not None and force:
        log(f"检测到平台 {profile.platform} 冷却期未满，已按 --force 强制继续运行。")

    raw_kws = keywords if keywords is not None else profile.keywords
    kw_list = [k.strip() for k in raw_kws if k and k.strip()]
    if not kw_list:
        log(f"分组 {profile.name}({profile.slug}) 未配置任何搜索关键词。")
        return summary

    per_kw_limit = (
        limit if (limit is not None and limit > 0) else cfg.limits.max_notes_per_keyword
    )
    max_searches = cfg.limits.max_searches_per_run
    max_details = cfg.limits.max_detail_pages_per_run
    max_failures = cfg.limits.max_consecutive_failures
    stale_limit = cfg.limits.stale_abort_after
    comments_top_n = cfg.limits.comments_top_n

    consecutive_failures = 0
    ok_runs = 0
    budget_exhausted = False

    for kw in kw_list:
        runner.check_stop()
        if summary.runs >= max_searches:
            msg = f"已达到单次运行搜索次数预算上限（{max_searches}）"
            summary.stopped_reason = msg
            log(msg)
            break
        if budget_exhausted:
            break

        run_id = db.start_run(conn, profile.slug, profile.platform, kw)
        summary.runs += 1
        run_found = 0
        run_new = 0
        run_details = 0
        run_stale = 0
        filter_verified = False

        try:
            log(f"正在搜索关键词：{kw}（上限 {per_kw_limit} 条）")
            batch = source.search(profile, kw, per_kw_limit)
            filter_verified = bool(batch.filter_verified)
            if not filter_verified:
                unverified_msg = f"搜索返回的筛选核验未通过（filter_verified=False，关键词：{kw}）"
                summary.errors.append(f"{kw}: {unverified_msg}")
                db.finish_run(
                    conn,
                    run_id,
                    "filter_unverified",
                    unverified_msg,
                    filter_verified=False,
                    found_count=0,
                    new_count=0,
                    detail_pages=0,
                    stale_count=0,
                )
                log(f"关键词「{kw}」筛选未核验生效，零入队并继续下一个词：{unverified_msg}")
                continue
            refs = list(batch.refs[:per_kw_limit])
            run_found = len(refs)
            summary.found += run_found

            known = db.known_ids(conn, profile.platform, [r.note_id for r in refs])
            consecutive_stale = 0
            run_stop_reason = ""
            run_status = "ok"

            for ref in refs:
                runner.check_stop()

                # 预去重：已在 cues 表中的老帖绝不重开详情页
                if ref.note_id in known:
                    summary.skipped_known += 1
                    now_ts = int(time.time())
                    if ref.xsec_token:
                        db.save_access(
                            conn,
                            profile.platform,
                            ref.note_id,
                            NoteAccess(
                                xsec_token=ref.xsec_token,
                                xsec_source=ref.xsec_source or "pc_search",
                                observed_at=now_ts,
                            ),
                        )
                    known_cue, known_imgs = _load_known_cue_for_triage(
                        conn, profile.platform, ref.note_id
                    )
                    if known_cue is not None:
                        known_triage = triage.evaluate_cue(profile, known_cue, known_imgs)
                        enqueued = db.enqueue(
                            conn,
                            profile.slug,
                            profile.platform,
                            ref.note_id,
                            source_keyword=kw,
                            run_id=run_id,
                            status=known_triage.status,
                            triage_score=known_triage.score,
                            triage_reason=known_triage.reason,
                            account_label=profile.account_label,
                        )
                    else:
                        enqueued = db.enqueue(
                            conn,
                            profile.slug,
                            profile.platform,
                            ref.note_id,
                            source_keyword=kw,
                            run_id=run_id,
                            account_label=profile.account_label,
                        )
                    if enqueued:
                        summary.enqueued += 1
                    continue

                if summary.detail_pages >= max_details:
                    run_status = "budget"
                    run_stop_reason = f"已达到单次运行详情页预算上限（{max_details}）"
                    summary.stopped_reason = run_stop_reason
                    budget_exhausted = True
                    log(run_stop_reason)
                    break

                summary.detail_pages += 1
                run_details += 1
                try:
                    fetched = source.fetch(ref, comments_top_n=comments_top_n)
                except (RiskControl, LoginRequired):
                    raise
                except ItemUnavailable as e:
                    consecutive_failures = 0
                    log(f"  跳过不可用笔记 {ref.note_id}：{e}")
                    continue
                except (CollectError, BrowserError) as e:
                    summary.errors.append(f"{kw}/{ref.note_id}: {e}")
                    consecutive_failures += 1
                    log(f"  单条采集失败（{ref.note_id}）：{e}")
                    if consecutive_failures >= max_failures:
                        raise _TooManyFailures(
                            f"连续 {consecutive_failures} 次单条采集失败：{e}"
                        ) from e
                    continue

                consecutive_failures = 0
                initial_texts = [img.ocr_text for img in fetched.images if img.ocr_text]
                res = triage.evaluate_cue(
                    profile,
                    fetched.cue,
                    image_texts=initial_texts,
                    comments=fetched.comments,
                )

                with db.write_tx(conn):
                    is_first = db.upsert_cue(conn, fetched.cue)
                    if fetched.access is not None and fetched.access.xsec_token:
                        db.save_access(
                            conn,
                            fetched.cue.platform,
                            fetched.cue.note_id,
                            fetched.access,
                        )
                    if fetched.images:
                        db.save_images(
                            conn,
                            fetched.cue.platform,
                            fetched.cue.note_id,
                            fetched.images,
                        )
                    if fetched.comments:
                        db.save_comments(conn, fetched.comments)
                    enqueued = db.enqueue(
                        conn,
                        profile.slug,
                        fetched.cue.platform,
                        fetched.cue.note_id,
                        source_keyword=kw,
                        run_id=run_id,
                        status=res.status,
                        triage_score=res.score,
                        triage_reason=res.reason,
                        account_label=profile.account_label,
                    )

                known.add(fetched.cue.note_id)
                if is_first:
                    summary.new_cues += 1
                    run_new += 1
                if enqueued:
                    summary.enqueued += 1

                if image_hook is not None:
                    try:
                        image_hook(conn, cfg, fetched.cue, fetched.images)
                    except Exception as hook_err:  # noqa: BLE001 单条读图失败绝不中断采集
                        log(f"  图片缓存/读图失败（{fetched.cue.note_id}，已忽略）：{hook_err}")
                    else:
                        ocr_texts = _read_ocr_texts(
                            conn, fetched.cue.platform, fetched.cue.note_id
                        ) or [img.ocr_text for img in fetched.images if img.ocr_text]
                        if ocr_texts and ocr_texts != initial_texts:
                            updated_res = triage.evaluate_cue(
                                profile,
                                fetched.cue,
                                image_texts=ocr_texts,
                                comments=fetched.comments,
                            )
                            if updated_res != res:
                                db.update_queue_triage(
                                    conn,
                                    profile.slug,
                                    fetched.cue.platform,
                                    fetched.cue.note_id,
                                    status=updated_res.status,
                                    triage_score=updated_res.score,
                                    triage_reason=updated_res.reason,
                                )
                                res = updated_res

                if res.status == "expired":
                    summary.expired += 1
                    run_stale += 1
                    consecutive_stale += 1
                    if consecutive_stale >= stale_limit:
                        run_stop_reason = (
                            f"连续 {consecutive_stale} 条笔记超过发布时间窗口，"
                            "判定筛选失效并中止当前词"
                        )
                        log(f"  {run_stop_reason}（关键词：{kw}）")
                        break
                else:
                    consecutive_stale = 0
                    if res.status == "filtered":
                        summary.filtered += 1

            db.finish_run(
                conn,
                run_id,
                run_status,
                run_stop_reason,
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            ok_runs += 1

        except FilterNotApplied as e:
            summary.errors.append(f"{kw}: {e}")
            db.finish_run(
                conn,
                run_id,
                "filter_unverified",
                str(e),
                filter_verified=False,
                found_count=0,
                new_count=0,
                detail_pages=0,
                stale_count=0,
            )
            log(f"关键词「{kw}」筛选未核验生效，零入队并继续下一个词：{e}")
            continue

        except RiskControl as e:
            _persist_risk_cooldown(conn, cfg, profile.platform, str(e), run_id)
            db.finish_run(
                conn,
                run_id,
                "stopped_risk",
                str(e),
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            summary.stopped_reason = str(e)
            summary.exit_code = 3
            log(f"触发平台风控，已写入冷却期并立即停批：{e}")
            break

        except LoginRequired as e:
            _persist_risk_cooldown(conn, cfg, profile.platform, str(e), run_id)
            db.finish_run(
                conn,
                run_id,
                "stopped_login",
                str(e),
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            summary.stopped_reason = str(e)
            summary.exit_code = 2
            log(f"登录态失效，已写入冷却期并立即停批：{e}")
            break

        except _TooManyFailures as e:
            db.finish_run(
                conn,
                run_id,
                "error",
                str(e),
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            summary.stopped_reason = str(e)
            summary.exit_code = 1
            log(f"连续单条失败达上限，停止采集：{e}")
            break

        except (CollectError, BrowserError) as e:
            summary.errors.append(f"{kw}: {e}")
            consecutive_failures += 1
            db.finish_run(
                conn,
                run_id,
                "error",
                str(e),
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            log(f"关键词「{kw}」采集失败：{e}")
            if consecutive_failures >= max_failures:
                summary.stopped_reason = f"连续 {consecutive_failures} 次采集失败：{e}"
                summary.exit_code = 1
                break
            continue

        except KeyboardInterrupt:
            db.finish_run(
                conn,
                run_id,
                "interrupted",
                "用户中断",
                filter_verified=filter_verified,
                found_count=run_found,
                new_count=run_new,
                detail_pages=run_details,
                stale_count=run_stale,
            )
            summary.stopped_reason = "用户中断"
            summary.exit_code = 130
            raise

    if summary.exit_code == 0 and ok_runs == 0 and summary.errors:
        summary.exit_code = 1

    return summary
