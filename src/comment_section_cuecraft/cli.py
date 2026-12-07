"""命令行入口：cuecraft（全量子命令接线）。"""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, config, db
from .errors import (
    BrowserError,
    CuecraftError,
    LLMBusy,
    LLMOutputError,
    LLMUnavailable,
    LockBusy,
    LoginRequired,
    RiskControl,
    ToolMissing,
)
from .models import PLATFORMS, Cue, CueImage, CueRef
from .sources import manual


def _format_ts(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


@contextlib.contextmanager
def _open_db(cfg: config.Config) -> Iterator[sqlite3.Connection]:
    """确保数据目录与 Schema v1 已初始化，返回自动关闭的 SQLite 连接。"""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg.db_path)
    try:
        db.init(conn)
        yield conn
    finally:
        conn.close()


def _persist_cooldown(
    conn: sqlite3.Connection,
    cfg: config.Config,
    platform: str,
    reason: str,
) -> None:
    hours = cfg.limits.risk_cooldown_hours
    if hours <= 0:
        return
    until = int(time.time() + hours * 3600)
    db.set_cooldown(conn, platform, until, reason, run_id=None)


def build_workbench_draft_callback() -> (
    Callable[[config.Config, sqlite3.Connection, str, str, str], dict[str, Any]]
):
    """构造传给本机工作台的阶段 2 在线起草回调（严格遵守阶段 1 双重硬拦截）。"""

    def _draft_callback(
        cb_cfg: config.Config,
        conn: sqlite3.Connection,
        profile_slug: str,
        platform: str,
        note_id: str,
    ) -> dict[str, Any]:
        from . import drafter, workbench
        from .integrations.social_listening import build_knowledge_provider
        from .llm_client import LLMClient

        prof = cb_cfg.resolve_profile(profile_slug)
        stage2_drafter = drafter.Stage2Drafter(LLMClient(cb_cfg.llm))
        knowledge = build_knowledge_provider(cb_cfg)
        drafter.generate_draft_for_cue(
            conn,
            cb_cfg,
            prof,
            platform,
            note_id,
            drafter=stage2_drafter,
            knowledge=knowledge,
        )
        saved = db.latest_draft(conn, prof.slug, platform, note_id)
        if saved is None:
            raise CuecraftError("起草完成后未找到最新草稿记录")
        return workbench._serialize_draft(saved)

    return _draft_callback


def _build_parser() -> argparse.ArgumentParser:
    from . import mcp_config

    p = argparse.ArgumentParser(
        prog="cuecraft",
        description="社媒评论区专业答疑与回复风格蒸馏工作台",
    )
    p.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化本机数据目录与 SQLite 数据库")
    sub.add_parser("profiles", help="列出当前配置的所有自定义搜索分组与关键词")
    sub.add_parser("status", help="查看当前线索、分组待处理数、旁观样本与冷却概况")

    p_login = sub.add_parser("login", help="打开独立浏览器供采集小号扫码登录")
    p_login.add_argument("platform", help="目标平台（目前支持 xiaohongshu）")

    p_fetch = sub.add_parser("fetch", help="按自定义分组只读搜索最新求助帖、缓存配图并读图入库")
    p_fetch.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_fetch.add_argument(
        "--keyword",
        action="append",
        default=None,
        help="临时指定搜索关键词（可多次传入；不传则使用分组配置的关键词列表）",
    )
    p_fetch.add_argument("--limit", type=int, default=None, help="每个关键词最多抓取条数")
    p_fetch.add_argument("--force", action="store_true", help="忽略平台冷却保护期强制运行")
    p_fetch.add_argument("--no-images", action="store_true", help="跳过配图下载缓存与读图")
    p_fetch.add_argument("--no-ocr", action="store_true", help="仅下载缓存配图，跳过文字识别")

    p_import = sub.add_parser("import-cue", help="手工导入单条求助帖链接或纯文本入队")
    p_import.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_import.add_argument("--title", default="", help="帖子标题")
    p_import.add_argument("--body", default="", help="帖子正文")
    p_import.add_argument("--url", default="", help="原帖链接（支持识别小红书 note_id）")
    p_import.add_argument(
        "--image-text",
        action="append",
        default=[],
        help="配图文字（可多次传入，按传入顺序作为第 1、2... 张图文字）",
    )
    p_import.add_argument("--author", default="", help="原作者昵称")
    p_import.add_argument(
        "--comment",
        action="append",
        default=[],
        help="已有热评文本（可多次传入）",
    )

    p_read_imgs = sub.add_parser("read-images", help="对未缓存或待识别的配图补跑下载缓存与 OCR")
    p_read_imgs.add_argument("--profile", default=None, help="仅处理指定分组队列中的帖子")
    p_read_imgs.add_argument("--platform", default=None, help="按平台过滤（如 xiaohongshu）")
    p_read_imgs.add_argument("--note-id", default=None, help="按单条 note_id 精确过滤")
    p_read_imgs.add_argument("--limit", type=int, default=50, help="最多处理的帖子条数（默认 50）")

    p_ui = sub.add_parser("ui", help="启动本机旁观与草稿校正工作台（仅监听 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=None, help="指定监听端口（0 为自动分配）")
    p_ui.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")

    p_distill = sub.add_parser(
        "distill",
        help="从旁观样本或修改差异提炼 SKILL.md 更新提案（只保存提案，不直接覆盖现役目录）",
    )
    p_distill.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_distill.add_argument(
        "--apply-version",
        type=int,
        default=None,
        metavar="VERSION_ID",
        help="兼容转发：直接应用已审阅的指定提案版本号（不重新调用大模型）",
    )
    p_distill.add_argument("--limit", type=int, default=40, help="分层抽样样本上限（默认 40）")
    p_distill.add_argument(
        "--since-obs-id",
        type=int,
        default=0,
        help="仅读取 obs_id 大于该水位的样本（默认 0）",
    )

    p_apply_skill = sub.add_parser(
        "apply-skill",
        help="校验提案文件指纹并原子应用已审阅的 Skill 提案版本（不调用大模型）",
    )
    p_apply_skill.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_apply_skill.add_argument(
        "--version",
        type=int,
        required=True,
        help="待应用的已保存提案版本号（version_id）",
    )

    p_rollback = sub.add_parser("rollback-skill", help="校验现役指纹并回滚到上一版已生效的 Skill")
    p_rollback.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_rollback.add_argument(
        "--force",
        action="store_true",
        help="忽略现役目录人工手改指纹校验，强制从备份恢复",
    )

    p_draft = sub.add_parser("draft", help="阶段 2（assist 模式）：加载现役 Skill 生成回复初稿")
    p_draft.add_argument("--profile", required=True, help="目标分组（slug 或中文名称）")
    p_draft.add_argument("--note-id", default=None, help="仅为指定单条 note_id 生成草稿")
    p_draft.add_argument("--platform", default=None, help="配合 --note-id 指定平台")
    p_draft.add_argument("--limit", type=int, default=10, help="批量起草最大条数（默认 10）")

    p_verify = sub.add_parser(
        "verify-visibility",
        help="用采集小号只读抽检已交接/已发出评论在原帖下是否公开可见",
    )
    p_verify.add_argument("--profile", default=None, help="仅抽检指定分组的交接记录")
    p_verify.add_argument(
        "--since-hours",
        type=float,
        default=48.0,
        help="回溯最近多少小时内的交接记录（默认 48）",
    )
    p_verify.add_argument("--delivery-id", type=int, default=None, help="仅抽检指定 delivery_id")
    p_verify.add_argument("--limit", type=int, default=20, help="最多抽检条数（默认 20）")

    p_clear = sub.add_parser("clear-cooldown", help="手动清除指定平台的风控/登录冷却记录")
    p_clear.add_argument("--platform", required=True, help="目标平台名称（如 xiaohongshu）")

    p_mcp = sub.add_parser("mcp", help="启动本机 MCP stdio 协议服务（默认 read-only 只读模式）")
    p_mcp.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="指定配置文件路径（覆盖顶层 --config 与 CUECRAFT_CONFIG）",
    )
    p_mcp.add_argument(
        "--mode",
        choices=mcp_config.MODES,
        default="read-only",
        help="权限模式：read-only（默认，仅开放 8 个读工具）或 workbench（开放全部 13 个工具）",
    )

    p_mcp_cfg = sub.add_parser(
        "mcp-config",
        help="生成各客户端（Harness）接入本机 MCP 服务的配置片段（只打印到 stdout，不写文件）",
    )
    p_mcp_cfg.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="指定配置文件路径（生成绝对路径写入启动参数）",
    )
    p_mcp_cfg.add_argument(
        "--mode",
        choices=mcp_config.MODES,
        default="read-only",
        help="权限模式：read-only（默认）或 workbench",
    )
    p_mcp_cfg.add_argument(
        "--format",
        choices=mcp_config.FORMATS,
        default="json",
        help="目标客户端配置格式（默认 json）",
    )
    p_mcp_cfg.add_argument(
        "--name",
        default="cuecraft",
        help="注册到客户端的 MCP 服务名称（默认 cuecraft）",
    )

    return p


def _cmd_init(cfg: config.Config) -> int:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.skills_dir.mkdir(parents=True, exist_ok=True)
    cfg.skill_history_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(cfg.db_path)
    try:
        db.init(conn)
    finally:
        conn.close()
    print(f"已初始化：{cfg.db_path}")
    print(f"Skills 目录：{cfg.skills_dir}")
    return 0


def _cmd_profiles(cfg: config.Config) -> int:
    if not cfg.profiles:
        print("当前配置里还没有任何搜索分组（[profiles.*]）。")
        return 0
    for slug, prof in cfg.profiles.items():
        kws = "、".join(prof.keywords) or "（未填关键词）"
        meta = (
            f"{prof.platform} | {prof.mode} | {prof.sort_by} | "
            f"{prof.note_type} | {prof.publish_time}"
        )
        print(f"- {prof.name} ({slug}) [{meta}]")
        if prof.description:
            print(f"  说明：{prof.description}")
        print(f"  关键词（{len(prof.keywords)}）：{kws}")
    return 0


def _cmd_status(cfg: config.Config) -> int:
    if not cfg.db_path.exists():
        print(f"数据库还没有初始化：{cfg.db_path}。先运行 cuecraft init")
        return 1

    conn = db.connect(cfg.db_path)
    try:
        db.init(conn)
        s = db.counts_summary(conn)
        pending_by_profile: dict[str, int] = {
            str(r["profile_key"]): int(r["cnt"])
            for r in conn.execute(
                """SELECT profile_key, COUNT(*) AS cnt
                   FROM profile_cues
                   WHERE status IN ('new', 'drafted')
                   GROUP BY profile_key"""
            ).fetchall()
        }
        platforms_to_check = list(dict.fromkeys([
            *PLATFORMS,
            *(
                str(r["platform"])
                for r in conn.execute("SELECT platform FROM risk_cooldowns").fetchall()
            ),
        ]))
        active_cooldowns: list[sqlite3.Row] = []
        for plat in platforms_to_check:
            cd = db.active_cooldown(conn, plat)
            if cd is not None:
                active_cooldowns.append(cd)
    finally:
        conn.close()

    print(
        f"线索总数：{s['cues']}（待处理 {s['pending']}） | "
        f"人工回复样本：{s['replies']} | 跳过样本：{s['skips']} | "
        f"已生效 Skill 版本：{s['skills']}"
    )
    names = "、".join(f"{p.name}({p.slug})" for p in cfg.profiles.values()) or "无"
    print(
        f"已配置分组：{len(cfg.profiles)}（{names}） | "
        f"social-listening 挂接：{'开启' if cfg.social_listening.enabled else '关闭'}"
    )
    if cfg.profiles:
        per_prof = " | ".join(
            f"{p.name}({p.slug}): {pending_by_profile.get(p.slug, 0)}"
            for p in cfg.profiles.values()
        )
        print(f"各分组待处理：{per_prof}")
    for cd in active_cooldowns:
        until_str = _format_ts(int(cd["until"]))
        reason = str(cd["reason"] or "未知原因")
        print(f"当前生效冷却期：{cd['platform']} 至 {until_str}（原因：{reason}）")
    return 0


def _cmd_login(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import runner
    from .sources import xiaohongshu

    platform = str(args.platform or "").strip().lower()
    if platform != "xiaohongshu":
        print(
            f"暂不支持平台 {args.platform!r} 的浏览器扫码登录（目前仅支持 xiaohongshu）。",
            file=sys.stderr,
        )
        return 2

    try:
        with runner.install_signal_handlers():
            ok = xiaohongshu.login_xiaohongshu(cfg)
    except KeyboardInterrupt:
        print("登录已中断。", file=sys.stderr)
        return 130
    except ToolMissing as e:
        print(f"登录失败（缺少浏览器依赖）：{e}", file=sys.stderr)
        return 2
    except (LockBusy, BrowserError, CuecraftError) as e:
        print(f"登录失败：{e}", file=sys.stderr)
        return 1

    if not ok:
        return 1

    if cfg.db_path.exists():
        with _open_db(cfg) as conn:
            cd = db.active_cooldown(conn, "xiaohongshu")
            if cd is not None:
                reason = str(cd["reason"] or "")
                if "登录" in reason:
                    db.clear_cooldown(conn, "xiaohongshu")
                    print("检测到此前因登录失效写入的冷却记录，已自动清除冷却保护。")
                else:
                    until_str = _format_ts(int(cd["until"]))
                    print(
                        f"提示：平台 xiaohongshu 仍存在生效中的风控冷却期"
                        f"（原因：{reason}，解锁时间：{until_str}），未自动清除。"
                        "如需手动解除可运行：cuecraft clear-cooldown --platform xiaohongshu"
                    )
    return 0


def _cmd_fetch(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import collect, runner, vision

    if args.limit is not None and args.limit <= 0:
        print("参数错误：--limit 必须为正整数。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(args.profile)
    if profile.platform != "xiaohongshu":
        print(
            f"分组 {profile.slug} 的平台 {profile.platform!r} 暂不支持自动浏览器采集"
            "（目前仅支持 xiaohongshu，或使用 cuecraft import-cue 手工导入）。",
            file=sys.stderr,
        )
        return 2

    with _open_db(cfg) as conn:
        cooldown = db.active_cooldown(conn, profile.platform)
        if cooldown is not None and not args.force:
            until_str = _format_ts(int(cooldown["until"]))
            reason_str = str(cooldown["reason"] or "触发风控或登录失效")
            print(
                f"平台 {profile.platform} 当前处于冷却保护期（原因：{reason_str}，"
                f"解锁时间：{until_str}）。若已确认恢复，可加 --force 强制运行，"
                f"或运行 cuecraft clear-cooldown --platform {profile.platform}。"
            )
            return 3

        reader = (
            vision.build_image_reader(cfg)
            if (not args.no_images and not args.no_ocr and cfg.ocr.backend != "none")
            else None
        )
        ocr_warned = False

        def _image_hook(
            hook_conn: sqlite3.Connection,
            hook_cfg: config.Config,
            cue: Cue,
            images: list[CueImage],
        ) -> None:
            nonlocal ocr_warned
            if images:
                vision.cache_cue_images(hook_conn, hook_cfg, cue.platform, cue.note_id, images)
            if reader is not None:
                try:
                    vision.run_ocr_for_cue(
                        hook_conn,
                        hook_cfg,
                        cue.platform,
                        cue.note_id,
                        reader=reader,
                    )
                except (ToolMissing, LLMUnavailable) as e:
                    if not ocr_warned:
                        ocr_warned = True
                        print(f"  读图工具暂不可用（后续仅缓存图片不中断采集）：{e}")

        image_hook = None if args.no_images else _image_hook

        try:
            with runner.install_signal_handlers():
                with collect.open_xiaohongshu_source(cfg) as source:
                    summary = collect.run_fetch(
                        conn,
                        cfg,
                        profile,
                        source=source,
                        keywords=args.keyword,
                        limit=args.limit,
                        force=args.force,
                        image_hook=image_hook,
                    )
        except KeyboardInterrupt:
            print("采集已中断。", file=sys.stderr)
            return 130
        except ToolMissing as e:
            print(f"采集失败（缺少浏览器依赖）：{e}", file=sys.stderr)
            return 2
        except (LockBusy, BrowserError, CuecraftError) as e:
            print(f"采集失败：{e}", file=sys.stderr)
            return 1

    print(
        f"采集汇总（{profile.slug}）：发现 {summary.found} | 新增 {summary.new_cues} | "
        f"入队 {summary.enqueued} | 跳过已知 {summary.skipped_known} | "
        f"详情页 {summary.detail_pages} | 过滤 {summary.filtered} | 超窗 {summary.expired}"
    )
    return summary.exit_code


def _cmd_import_cue(cfg: config.Config, args: argparse.Namespace) -> int:
    profile = cfg.resolve_profile(args.profile)
    with _open_db(cfg) as conn:
        try:
            platform, note_id, is_new = manual.import_manual_cue(
                conn,
                profile,
                title=args.title,
                body=args.body,
                url=args.url,
                image_texts=args.image_text or (),
                comments=args.comment or (),
                author_name=args.author,
            )
        except ValueError as e:
            print(f"导入失败：{e}", file=sys.stderr)
            return 1

    queue_state = "新入队" if is_new else "已在队列中（已补充内容）"
    print(f"已导入线索：{platform}/{note_id}（分组：{profile.slug}，{queue_state}）")
    return 0


def _cmd_read_images(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import runner, vision

    if args.limit <= 0:
        print("参数错误：--limit 必须为正整数。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(args.profile) if args.profile else None
    platform_filter = str(args.platform).strip() if args.platform else ""
    if platform_filter and platform_filter not in PLATFORMS:
        print(f"参数错误：不支持的平台 {platform_filter!r}。", file=sys.stderr)
        return 2
    note_id_filter = str(args.note_id).strip() if args.note_id else ""

    with _open_db(cfg) as conn:
        joins = "JOIN cues c ON c.platform = ci.platform AND c.note_id = ci.note_id"
        where = [
            "((ci.fetch_status = 'pending' AND ci.url != '' AND ci.idx < ?) "
            "OR (ci.fetch_status = 'ok' AND ci.ocr_status IN ('pending', 'failed')))"
        ]
        params: list[Any] = [cfg.images.max_per_note]

        if profile is not None:
            joins += (
                " JOIN profile_cues pc"
                " ON pc.platform = ci.platform AND pc.note_id = ci.note_id"
            )
            where.append("pc.profile_key = ?")
            params.append(profile.slug)
        if platform_filter:
            where.append("ci.platform = ?")
            params.append(platform_filter)
        if note_id_filter:
            where.append("ci.note_id = ?")
            params.append(note_id_filter)

        params.append(args.limit)
        targets = conn.execute(
            f"""SELECT ci.platform, ci.note_id
                FROM cue_images ci
                {joins}
                WHERE {' AND '.join(where)}
                GROUP BY ci.platform, ci.note_id
                ORDER BY MAX(c.updated_at) DESC, ci.platform ASC, ci.note_id ASC
                LIMIT ?""",
            params,
        ).fetchall()

        if not targets:
            print("没有待下载缓存或待识别的图片。")
            return 0

        reader = vision.build_image_reader(cfg)
        processed_cues = 0
        cached_images = 0
        recognized_images = 0
        failed_cues = 0

        try:
            with runner.install_signal_handlers():
                for row in targets:
                    runner.check_stop()
                    plat = str(row["platform"])
                    nid = str(row["note_id"])
                    try:
                        pending_rows = conn.execute(
                            """SELECT idx, image_key, url, ocr_text, ocr_backend,
                                      ocr_model, ocr_status, ocr_at
                               FROM cue_images
                               WHERE platform=? AND note_id=?
                                 AND fetch_status='pending'
                                 AND url != ''
                                 AND idx < ?
                               ORDER BY idx ASC""",
                            (plat, nid, cfg.images.max_per_note),
                        ).fetchall()
                        if pending_rows:
                            pending_imgs = [
                                CueImage(
                                    idx=int(r["idx"]),
                                    url=str(r["url"]),
                                    image_key=str(r["image_key"] or ""),
                                    ocr_text=str(r["ocr_text"] or ""),
                                    ocr_backend=str(r["ocr_backend"] or ""),
                                    ocr_model=str(r["ocr_model"] or ""),
                                    ocr_status=str(r["ocr_status"] or "pending"),
                                    ocr_at=r["ocr_at"],
                                )
                                for r in pending_rows
                            ]
                            cached_list = vision.cache_cue_images(
                                conn, cfg, plat, nid, pending_imgs
                            )
                            cached_images += sum(
                                1 for img in cached_list if img.fetch_status == "ok"
                            )

                        ocr_cnt = vision.run_ocr_for_cue(
                            conn, cfg, plat, nid, reader=reader
                        )
                        if reader.name != "none":
                            recognized_images += ocr_cnt
                        processed_cues += 1
                    except (ToolMissing, LLMUnavailable, LLMBusy):
                        raise
                    except (LLMOutputError, CuecraftError, OSError, ValueError) as e:
                        failed_cues += 1
                        print(
                            f"单条读图失败（{plat}/{nid}，已跳过）：{e}",
                            file=sys.stderr,
                        )
        except KeyboardInterrupt:
            print("读图已中断。", file=sys.stderr)
            return 130
        except (ToolMissing, LLMUnavailable) as e:
            print(f"读图不可用：{e}", file=sys.stderr)
            return 2
        except LLMBusy as e:
            print(f"视觉模型繁忙或限流：{e}", file=sys.stderr)
            return 1

    msg = (
        f"读图完成：处理帖子 {processed_cues} 条 | "
        f"新缓存图片 {cached_images} 张 | 成功识别图片 {recognized_images} 张"
    )
    if failed_cues:
        msg += f" | 单条失败 {failed_cues} 条"
    print(msg)
    return 0


def _cmd_ui(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import workbench

    if args.port is not None and not (0 <= args.port <= 65535):
        print("参数错误：--port 必须在 0 到 65535 之间。", file=sys.stderr)
        return 2
    return workbench.serve(
        cfg,
        port=args.port,
        open_browser=not args.no_browser,
        draft_callback=build_workbench_draft_callback(),
    )


def _apply_skill_version(cfg: config.Config, profile_arg: str, version_id: int) -> int:
    from . import distill, runner

    if version_id <= 0:
        print("参数错误：提案版本号必须为正整数。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(profile_arg)
    with _open_db(cfg) as conn:
        try:
            with runner.install_signal_handlers():
                applied_dir = distill.apply_saved_proposal(conn, cfg, profile, version_id)
        except KeyboardInterrupt:
            print("应用 Skill 提案已中断。", file=sys.stderr)
            return 130
        except (LockBusy, CuecraftError, ValueError) as e:
            print(f"应用 Skill 提案失败：{e}", file=sys.stderr)
            return 1

    print(f"已应用落盘（applied）：版本 #{version_id} -> {applied_dir}")
    return 0


def _cmd_apply_skill(cfg: config.Config, args: argparse.Namespace) -> int:
    return _apply_skill_version(cfg, args.profile, int(args.version))


def _cmd_distill(cfg: config.Config, args: argparse.Namespace) -> int:
    if args.apply_version is not None:
        return _apply_skill_version(cfg, args.profile, int(args.apply_version))

    from . import distill, runner
    from .llm_client import LLMClient

    if args.limit <= 0:
        print("参数错误：--limit 必须为正整数。", file=sys.stderr)
        return 2
    if args.since_obs_id < 0:
        print("参数错误：--since-obs-id 不能小于 0。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(args.profile)
    sample_limit = args.limit

    with _open_db(cfg) as conn:
        samples = db.training_samples(
            conn,
            profile.slug,
            since_obs_id=args.since_obs_id,
            limit=max(sample_limit * 4, 200),
        )
        if not samples:
            print(
                f"分组 {profile.name}({profile.slug}) 暂无可用于蒸馏的学习样本"
                f"（since_obs_id={args.since_obs_id}）。"
                "请先在工作台完成人工回复或跳过标注后再运行蒸馏。",
                file=sys.stderr,
            )
            return 1

        applied = db.latest_applied_skill(conn, profile.slug)
        skill_dir = cfg.skill_dir_for(profile)
        current_bundle = distill.load_skill_bundle(skill_dir)
        base_version_id = int(applied["version_id"]) if applied is not None else None

        distiller = distill.LLMSkillDistiller(
            LLMClient(cfg.llm),
            sample_limit=sample_limit,
            base_version_id=base_version_id,
        )
        try:
            with runner.install_signal_handlers():
                proposal = distiller.propose(
                    profile,
                    samples,
                    current_bundle,
                    base_version_id=base_version_id,
                )
                version_id, proposal_path = distill.save_proposal(conn, cfg, profile, proposal)
        except KeyboardInterrupt:
            print("蒸馏已中断。", file=sys.stderr)
            return 130
        except (LLMUnavailable, LLMBusy, LLMOutputError, CuecraftError, ValueError) as e:
            print(f"蒸馏失败：{e}", file=sys.stderr)
            return 1

    print(
        f"Skill 蒸馏提案已生成：版本 #{version_id} | 模式：{proposal.kind} | "
        f"选入样本：{proposal.sample_count} 条（水位 obs_id={proposal.obs_watermark}）"
    )
    print(f"提案文件：{proposal_path}")
    print(f"变更摘要：{proposal.summary}")
    print("--- Unified Diff ---")
    print(proposal.diff.rstrip() or "（与现役版本无内容差异）")
    print("--------------------")
    print(
        f"当前仅保存为提案（未修改现役目录 {skill_dir}）。\n"
        f"请审阅上方提案文件；确认无误后运行以下命令应用该已审阅版本：\n"
        f"  cuecraft apply-skill --profile {profile.slug} --version {version_id}"
    )
    return 0


def _cmd_rollback_skill(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import distill

    profile = cfg.resolve_profile(args.profile)
    with _open_db(cfg) as conn:
        try:
            new_version_id = distill.rollback_skill(conn, cfg, profile, force=args.force)
        except CuecraftError as e:
            print(f"回滚失败：{e}", file=sys.stderr)
            return 1

    print(f"已回滚 Skill：新版本 #{new_version_id} -> {cfg.skill_dir_for(profile)}")
    return 0


def _cmd_draft(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import distill, drafter, runner
    from .integrations.social_listening import build_knowledge_provider
    from .llm_client import LLMClient

    if args.limit <= 0:
        print("参数错误：--limit 必须为正整数。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(args.profile)
    if profile.mode != "assist":
        print("阶段 1（observe 模式）禁止 AI 起草", file=sys.stderr)
        return 2

    with _open_db(cfg) as conn:
        applied = db.latest_applied_skill(conn, profile.slug)
        skill_dir = cfg.skill_dir_for(profile)
        if applied is None or distill.load_skill_bundle(skill_dir) is None:
            skill_md = skill_dir / "SKILL.md"
            print(
                f"分组 {profile.slug} 尚无已生效（applied）的现役 Skill（{skill_md}），"
                "请先完成蒸馏并运行 apply-skill 应用后再起草。",
                file=sys.stderr,
            )
            return 2

        expected_sha = str(applied["content_sha256"] or "")
        if not expected_sha or distill.bundle_sha256(skill_dir) != expected_sha:
            print(
                f"生成草稿失败：分组 {profile.slug} 的现役 Skill 目录（{skill_dir}）SHA256 指纹"
                f"与已生效版本 #{applied['version_id']} 不一致，拒绝使用未经核验的文件起草。",
                file=sys.stderr,
            )
            return 1

        try:
            knowledge = build_knowledge_provider(cfg)
        except (config.ConfigError, CuecraftError) as e:
            print(f"加载外部知识源失败：{e}", file=sys.stderr)
            return 1

        stage2_drafter = drafter.Stage2Drafter(LLMClient(cfg.llm))

        if args.note_id:
            note_id = str(args.note_id).strip()
            if args.platform:
                target_platform = str(args.platform).strip()
            else:
                target_platform = profile.platform
                has_default = conn.execute(
                    """SELECT 1 FROM profile_cues
                       WHERE profile_key=? AND platform=? AND note_id=?""",
                    (profile.slug, target_platform, note_id),
                ).fetchone()
                if has_default is None:
                    alt_rows = conn.execute(
                        """SELECT platform FROM profile_cues
                           WHERE profile_key=? AND note_id=?""",
                        (profile.slug, note_id),
                    ).fetchall()
                    if len(alt_rows) == 1:
                        target_platform = str(alt_rows[0]["platform"])

            try:
                with runner.install_signal_handlers():
                    draft_id = drafter.generate_draft_for_cue(
                        conn,
                        cfg,
                        profile,
                        target_platform,
                        note_id,
                        drafter=stage2_drafter,
                        knowledge=knowledge,
                    )
            except KeyboardInterrupt:
                print("起草已中断。", file=sys.stderr)
                return 130
            except (LookupError, CuecraftError, PermissionError) as e:
                print(f"生成草稿失败：{e}", file=sys.stderr)
                return 1

            print(f"已生成草稿 #{draft_id}：{target_platform}/{note_id}（分组：{profile.slug}）")
            return 0

        candidates = conn.execute(
            """SELECT pc.platform, pc.note_id
               FROM profile_cues pc
               JOIN cues c ON c.platform = pc.platform AND c.note_id = pc.note_id
               WHERE pc.profile_key = ?
                 AND pc.status = 'new'
                 AND NOT EXISTS (
                     SELECT 1 FROM drafts d
                     WHERE d.profile_key = pc.profile_key
                       AND d.platform = pc.platform
                       AND d.note_id = pc.note_id
                       AND d.status = 'ready'
                 )
               ORDER BY COALESCE(pc.triage_score, 0.0) DESC,
                        COALESCE(c.published_at, pc.queued_at) DESC,
                        pc.queued_at DESC
               LIMIT ?""",
            (profile.slug, args.limit),
        ).fetchall()

        if not candidates:
            print(f"分组 {profile.slug} 当前没有待生成草稿的新线索。")
            return 0

        ok_count = 0
        fail_count = 0
        try:
            with runner.install_signal_handlers():
                for row in candidates:
                    runner.check_stop()
                    plat = str(row["platform"])
                    nid = str(row["note_id"])
                    try:
                        draft_id = drafter.generate_draft_for_cue(
                            conn,
                            cfg,
                            profile,
                            plat,
                            nid,
                            drafter=stage2_drafter,
                            knowledge=knowledge,
                        )
                        ok_count += 1
                        print(f"  已生成草稿 #{draft_id}：{plat}/{nid}")
                    except LLMOutputError as e:
                        fail_count += 1
                        print(f"  单条起草输出异常（{plat}/{nid}，已跳过）：{e}", file=sys.stderr)
                    except (LLMUnavailable, LLMBusy) as e:
                        print(f"大模型接口不可用或繁忙，已停止批量起草：{e}", file=sys.stderr)
                        return 1
                    except CuecraftError as e:
                        print(f"起草中止：{e}", file=sys.stderr)
                        return 1
        except KeyboardInterrupt:
            print("批量起草已中断。", file=sys.stderr)
            return 130

    print(f"批量起草完成（{profile.slug}）：成功 {ok_count} 条 | 失败 {fail_count} 条")
    return 0 if (ok_count > 0 or fail_count == 0) else 1


def _cmd_verify_visibility(cfg: config.Config, args: argparse.Namespace) -> int:
    from . import collect, runner

    if args.limit <= 0:
        print("参数错误：--limit 必须为正整数。", file=sys.stderr)
        return 2
    if args.since_hours <= 0:
        print("参数错误：--since-hours 必须大于 0。", file=sys.stderr)
        return 2

    profile = cfg.resolve_profile(args.profile) if args.profile else None

    with _open_db(cfg) as conn:
        if args.delivery_id is not None:
            where = ["d.delivery_id = ?", "d.platform = 'xiaohongshu'"]
            params: list[Any] = [args.delivery_id]
            if profile is not None:
                where.append("o.profile_key = ?")
                params.append(profile.slug)
            rows = conn.execute(
                f"""SELECT d.delivery_id, d.platform, d.note_id, d.status,
                           d.posted_text, d.posted_comment_id,
                           o.profile_key, o.human_reply
                    FROM deliveries d
                    JOIN observations o ON o.obs_id = d.obs_id
                    WHERE {' AND '.join(where)}""",
                params,
            ).fetchall()
        else:
            cutoff = int(time.time() - args.since_hours * 3600)
            where = [
                "d.platform = 'xiaohongshu'",
                "d.status IN ('handed_off', 'posted', 'unknown')",
                "COALESCE(d.posted_at, d.handed_off_at) >= ?",
            ]
            params = [cutoff]
            if profile is not None:
                where.append("o.profile_key = ?")
                params.append(profile.slug)
            params.append(args.limit)
            rows = conn.execute(
                f"""SELECT d.delivery_id, d.platform, d.note_id, d.status,
                           d.posted_text, d.posted_comment_id,
                           o.profile_key, o.human_reply
                    FROM deliveries d
                    JOIN observations o ON o.obs_id = d.obs_id
                    WHERE {' AND '.join(where)}
                    ORDER BY COALESCE(d.posted_at, d.handed_off_at) DESC, d.delivery_id DESC
                    LIMIT ?""",
                params,
            ).fetchall()

        if not rows:
            print("当前没有待抽检的小红书交接记录。")
            return 0

        cooldown = db.active_cooldown(conn, "xiaohongshu")
        if cooldown is not None:
            until_str = _format_ts(int(cooldown["until"]))
            reason_str = str(cooldown["reason"] or "触发风控或登录失效")
            print(
                f"平台 xiaohongshu 当前处于冷却保护期（原因：{reason_str}，"
                f"解锁时间：{until_str}），已跳过抽检。"
            )
            return 3

        counts: dict[str, int] = {"visible": 0, "not_found": 0, "note_gone": 0, "unknown": 0}
        try:
            with runner.install_signal_handlers():
                with collect.open_xiaohongshu_source(cfg) as source:
                    for r in rows:
                        runner.check_stop()
                        delivery_id = int(r["delivery_id"])
                        note_id = str(r["note_id"])
                        acc = db.get_valid_access(
                            conn,
                            "xiaohongshu",
                            note_id,
                            ttl_hours=cfg.limits.token_ttl_hours,
                        )
                        ref = CueRef(
                            platform="xiaohongshu",
                            note_id=note_id,
                            xsec_token=str(acc["xsec_token"] or "") if acc is not None else "",
                            xsec_source=str(acc["xsec_source"] or "") if acc is not None else "",
                        )
                        target_text = str(r["posted_text"] or r["human_reply"] or "").strip()
                        result, matched_comment_id, similarity = source.check_comment_visibility(
                            ref,
                            target_text,
                            expected_comment_id=str(r["posted_comment_id"] or ""),
                        )
                        db.add_visibility_check(
                            conn,
                            delivery_id,
                            checker="small_account",
                            result=result,
                            matched_comment_id=matched_comment_id,
                            similarity=similarity,
                        )
                        counts[result] = counts.get(result, 0) + 1
                        print(
                            f"  delivery #{delivery_id} ({note_id}) -> {result}"
                            f"（similarity={similarity:.2f}）"
                        )
        except RiskControl as e:
            _persist_cooldown(conn, cfg, "xiaohongshu", str(e))
            print(f"抽检触发平台风控，已写入持久冷却期并立即中止：{e}", file=sys.stderr)
            return 3
        except LoginRequired as e:
            _persist_cooldown(conn, cfg, "xiaohongshu", str(e))
            print(f"小号登录态失效，已写入持久冷却期并立即中止：{e}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            print("公开可见性抽检已中断。", file=sys.stderr)
            return 130
        except ToolMissing as e:
            print(f"抽检失败（缺少浏览器依赖）：{e}", file=sys.stderr)
            return 2
        except (LockBusy, BrowserError, CuecraftError) as e:
            print(f"抽检失败：{e}", file=sys.stderr)
            return 1

    total = sum(counts.values())
    print(
        f"抽检完成：共 {total} 条 | 公开可见 {counts['visible']} | "
        f"未找到 {counts['not_found']} | 原帖不可见 {counts['note_gone']} | "
        f"未知 {counts['unknown']}"
    )
    return 0


def _cmd_clear_cooldown(cfg: config.Config, args: argparse.Namespace) -> int:
    platform = str(args.platform or "").strip()
    if not platform:
        print("参数错误：--platform 不能为空。", file=sys.stderr)
        return 2

    with _open_db(cfg) as conn:
        existed = (
            conn.execute(
                "SELECT 1 FROM risk_cooldowns WHERE platform=?",
                (platform,),
            ).fetchone()
            is not None
        )
        db.clear_cooldown(conn, platform)

    if existed:
        print(f"已清除平台 {platform} 的冷却保护记录。")
    else:
        print(f"平台 {platform} 当前没有冷却记录。")
    return 0


def _cmd_mcp_config(args: argparse.Namespace) -> int:
    from . import mcp_config

    target = (args.config if args.config is not None else config.config_path()).expanduser()
    try:
        rendered = mcp_config.render_mcp_config(
            target,
            fmt=args.format,
            mode=args.mode,
            name=args.name,
        )
    except ValueError as e:
        print(f"参数错误：{e}", file=sys.stderr)
        return 2
    print(rendered)
    print(f"# 提示：{mcp_config.paste_hint(args.format)}", file=sys.stderr)
    if not target.is_file():
        print(
            f"# 警告：配置文件尚不存在（{target}），使用前请先创建配置并运行 cuecraft init。",
            file=sys.stderr,
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "mcp":
        from . import mcp_server

        mcp_argv: list[str] = ["--mode", str(args.mode)]
        if args.config is not None:
            mcp_argv.extend(["--config", str(args.config)])
        return mcp_server.main(mcp_argv)
    if args.cmd == "mcp-config":
        return _cmd_mcp_config(args)

    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print(f"配置错误：{e}", file=sys.stderr)
        return 1

    try:
        if args.cmd == "init":
            return _cmd_init(cfg)
        if args.cmd == "profiles":
            return _cmd_profiles(cfg)
        if args.cmd == "status":
            return _cmd_status(cfg)
        if args.cmd == "login":
            return _cmd_login(cfg, args)
        if args.cmd == "fetch":
            return _cmd_fetch(cfg, args)
        if args.cmd == "import-cue":
            return _cmd_import_cue(cfg, args)
        if args.cmd == "read-images":
            return _cmd_read_images(cfg, args)
        if args.cmd == "ui":
            return _cmd_ui(cfg, args)
        if args.cmd == "distill":
            return _cmd_distill(cfg, args)
        if args.cmd == "apply-skill":
            return _cmd_apply_skill(cfg, args)
        if args.cmd == "rollback-skill":
            return _cmd_rollback_skill(cfg, args)
        if args.cmd == "draft":
            return _cmd_draft(cfg, args)
        if args.cmd == "verify-visibility":
            return _cmd_verify_visibility(cfg, args)
        if args.cmd == "clear-cooldown":
            return _cmd_clear_cooldown(cfg, args)
    except config.ConfigError as e:
        print(f"配置错误：{e}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
