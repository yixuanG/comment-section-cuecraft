"""命令行入口：cuecraft（阶段 0 基础命令，后续命令由各实现模块逐步接入）。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, config, db


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cuecraft",
        description="社媒评论区专业答疑与回复风格蒸馏工作台",
    )
    p.add_argument("--config", type=Path, default=None, help="指定配置文件路径")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="初始化本机数据目录与 SQLite 数据库")
    sub.add_parser("profiles", help="列出当前配置的所有自定义搜索分组与关键词")
    sub.add_parser("status", help="查看当前线索与旁观样本概况")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        cfg = config.load(args.config)
    except config.ConfigError as e:
        print(f"配置错误：{e}", file=sys.stderr)
        return 1

    if args.cmd == "init":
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

    if args.cmd == "profiles":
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

    if args.cmd == "status":
        if not cfg.db_path.exists():
            print(f"数据库还没有初始化：{cfg.db_path}。先运行 cuecraft init")
            return 1
        conn = db.connect(cfg.db_path)
        try:
            db.init(conn)
            s = db.counts_summary(conn)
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
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
