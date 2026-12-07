"""本机配置读取与严格类型校验。配置文件在仓库之外，不进版本管理。"""

from __future__ import annotations

import math
import os
import tomllib
import warnings
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .models import DEFAULT_SKIP_REASONS, KeywordProfile

DEFAULT_CONFIG_PATH = Path("~/.config/comment-section-cuecraft/config.toml")
OCR_BACKENDS = ("local", "llm", "none")
DEFAULT_IMAGE_HOSTS = ("*.xhscdn.com", "*.xiaohongshu.com")


def _find_git_repo_from(start: Path) -> Path | None:
    resolved = start.resolve()
    candidates = [resolved, *resolved.parents]
    for parent in candidates:
        if (parent / "pyproject.toml").is_file() and (parent / ".git").exists():
            return parent
    return None


def _detect_repo_root() -> Path | None:
    """定位源码检出目录根，用于阻止数据目录与 Skill 目录落进仓库。"""
    return _find_git_repo_from(Path(__file__))


def _active_repo_roots() -> tuple[Path, ...]:
    """同时检查源码所在仓库与当前工作目录所在仓库（覆盖 wheel 安装后在仓库内运行的场景）。"""
    roots: list[Path] = []
    if REPO_ROOT is not None:
        roots.append(REPO_ROOT)
    try:
        cwd_root = _find_git_repo_from(Path.cwd())
    except OSError:
        cwd_root = None
    if cwd_root is not None and cwd_root not in roots:
        roots.append(cwd_root)
    return tuple(roots)


REPO_ROOT: Path | None = _detect_repo_root()


@dataclass(frozen=True)
class Limits:
    comments_top_n: int = 20
    max_notes_per_keyword: int = 20
    max_searches_per_run: int = 20
    max_detail_pages_per_run: int = 40
    max_consecutive_failures: int = 3
    stale_abort_after: int = 3
    risk_cooldown_hours: float = 24.0
    token_ttl_hours: float = 12.0
    delay_min_seconds: float = 3.0
    delay_max_seconds: float = 10.0


@dataclass(frozen=True)
class Images:
    max_per_note: int = 3
    max_bytes: int = 5 * 1024 * 1024
    allowed_hosts: tuple[str, ...] = DEFAULT_IMAGE_HOSTS


@dataclass(frozen=True)
class OCR:
    backend: str = "local"  # local | llm | none


@dataclass(frozen=True)
class Workbench:
    port: int = 0


@dataclass(frozen=True)
class Browser:
    path: str = ""
    headless: bool = False


@dataclass(frozen=True)
class LLM:
    base_url: str = ""
    api_key: str = ""
    api_key_env: str = ""
    model: str = ""
    vision_model: str = ""
    fallback_model: str = ""
    max_tokens: int = 4096
    timeout_seconds: float = 60.0
    request_interval: float = 0.5

    def resolved_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env:
            return os.environ.get(self.api_key_env, "")
        return ""


@dataclass(frozen=True)
class SocialListeningIntegration:
    """预留给 social-listening-pipeline 的只读挂接配置（MCP 优先，SQLite v4 兜底）。"""

    enabled: bool = False
    mcp_command: tuple[str, ...] = ()
    db_path: str = ""


@dataclass(frozen=True)
class Config:
    data_dir: Path
    skills_dir: Path
    limits: Limits = field(default_factory=Limits)
    images: Images = field(default_factory=Images)
    ocr: OCR = field(default_factory=OCR)
    workbench: Workbench = field(default_factory=Workbench)
    browser: Browser = field(default_factory=Browser)
    llm: LLM = field(default_factory=LLM)
    social_listening: SocialListeningIntegration = field(
        default_factory=SocialListeningIntegration
    )
    profiles: dict[str, KeywordProfile] = field(default_factory=dict)  # key = profile.slug

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cuecraft.db"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def skill_history_dir(self) -> Path:
        return self.data_dir / "skill_history"

    def browser_profile_dir(self, platform: str) -> Path:
        return self.data_dir / "browser" / platform

    def browser_lock_path(self, platform: str) -> Path:
        return self.data_dir / "browser" / f"{platform}.lock"

    def skill_dir_for(self, profile: KeywordProfile) -> Path:
        if profile.skill_dir:
            return Path(profile.skill_dir).expanduser().resolve()
        return self.skills_dir / profile.slug

    def resolve_profile(self, key_or_name: str) -> KeywordProfile:
        """支持按 slug 或中文展示名查找分组。"""
        if key_or_name in self.profiles:
            return self.profiles[key_or_name]
        matches = [p for p in self.profiles.values() if p.name == key_or_name]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ConfigError(f"分组展示名「{key_or_name}」不唯一，请改用 slug 指定")
        available = "、".join(f"{p.slug}({p.name})" for p in self.profiles.values()) or "无"
        raise ConfigError(f"找不到分组：{key_or_name}。当前可用：{available}")


class ConfigError(Exception):
    pass


def _is_same_or_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _resolve_config_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p.resolve()


def _ensure_outside_repo(path: Path, label: str) -> None:
    resolved = path.resolve()
    for repo in _active_repo_roots():
        if _is_same_or_within(resolved, repo):
            raise ConfigError(f"{label} 不能放在代码仓库目录里：{resolved}")


def _validate_runtime_paths(cfg: Config) -> None:
    """校验所有派生运行时路径都在仓库外且不存在危险重叠（含软链解析）。"""
    _ensure_outside_repo(cfg.data_dir, "data_dir")
    _ensure_outside_repo(cfg.db_path, "db_path")
    _ensure_outside_repo(cfg.images_dir, "images_dir")
    _ensure_outside_repo(cfg.skill_history_dir, "skill_history_dir")
    _ensure_outside_repo(cfg.browser_profile_dir("xiaohongshu"), "browser_profile_dir")
    _ensure_outside_repo(cfg.skills_dir, "skills_dir")

    resolved_data = cfg.data_dir.resolve()
    resolved_skills = cfg.skills_dir.resolve()
    if resolved_skills == resolved_data or _is_same_or_within(resolved_data, resolved_skills):
        raise ConfigError(
            f"skills_dir ({resolved_skills}) 不能与 data_dir ({resolved_data}) 重合或包含 data_dir"
        )
    if _is_same_or_within(resolved_skills, cfg.skill_history_dir.resolve()):
        raise ConfigError("skills_dir 不能位于 skill_history 目录内")

    seen_skill_dirs: list[tuple[Path, str]] = []
    for slug, prof in cfg.profiles.items():
        sdir = cfg.skill_dir_for(prof).resolve()
        _ensure_outside_repo(sdir, f'profiles."{prof.name}".skill_dir')
        if sdir == resolved_data or _is_same_or_within(resolved_data, sdir):
            raise ConfigError(
                f'profiles."{prof.name}".skill_dir ({sdir}) 不能与 data_dir 重合或包含 data_dir'
            )
        if _is_same_or_within(sdir, cfg.skill_history_dir.resolve()):
            raise ConfigError(
                f'profiles."{prof.name}".skill_dir ({sdir}) 不能位于 skill_history 目录内'
            )
        for other_dir, other_slug in seen_skill_dirs:
            if _is_same_or_within(sdir, other_dir) or _is_same_or_within(other_dir, sdir):
                raise ConfigError(
                    f"分组 {slug!r} ({sdir}) 与 {other_slug!r} ({other_dir}) "
                    "的 Skill 目录重合或互为父子"
                )
        seen_skill_dirs.append((sdir, slug))


def _expect_bool(val: Any, key: str, path: Path) -> bool:
    if not isinstance(val, bool):
        raise ConfigError(f"{path} 里的 {key} 必须是布尔值（true/false），收到：{val!r}")
    return val


def _expect_int(val: Any, key: str, path: Path, *, low: int | None = None) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(f"{path} 里的 {key} 必须是整数，收到：{val!r}")
    if low is not None and val < low:
        raise ConfigError(f"{path} 里的 {key} 不能小于 {low}，收到：{val}")
    return val


def _expect_number(val: Any, key: str, path: Path, *, low: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(f"{path} 里的 {key} 必须是数字，收到：{val!r}")
    f = float(val)
    if not math.isfinite(f):
        raise ConfigError(f"{path} 里的 {key} 必须是有限数值，收到：{val!r}")
    if low is not None and f < low:
        raise ConfigError(f"{path} 里的 {key} 不能小于 {low}，收到：{f}")
    return f


def _expect_str(val: Any, key: str, path: Path) -> str:
    if not isinstance(val, str):
        raise ConfigError(f"{path} 里的 {key} 必须是字符串，收到：{val!r}")
    return val


def _expect_str_tuple(val: Any, key: str, path: Path) -> tuple[str, ...]:
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfigError(f"{path} 里的 {key} 必须是字符串列表")
    return tuple(x.strip() for x in val if x.strip())


def config_path() -> Path:
    """只认显式环境变量或固定默认位置，不扫 cwd/仓库根目录，避免误读无关 config.toml。"""
    env = os.environ.get("CUECRAFT_CONFIG")
    if env:
        return Path(env).expanduser()
    return DEFAULT_CONFIG_PATH.expanduser()


def load(path: Path | None = None) -> Config:
    target = (path or config_path()).expanduser()
    if not target.exists():
        raise ConfigError(
            f"找不到配置文件：{target}\n"
            "请先复制仓库里的 config.example.toml 到该位置并按需修改。"
        )
    try:
        with target.open("rb") as f:
            raw = tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"配置文件格式不对（{target}）：{e}") from e

    if "data_dir" not in raw:
        raise ConfigError(f"{target} 里缺少 data_dir")
    base_dir = target.resolve().parent
    data_dir = _resolve_config_path(_expect_str(raw["data_dir"], "data_dir", target), base_dir)
    _ensure_outside_repo(data_dir, "data_dir")

    if "skills_dir" in raw:
        raw_skills = _expect_str(raw["skills_dir"], "skills_dir", target)
        skills_dir = (
            _resolve_config_path(raw_skills, base_dir)
            if raw_skills.strip()
            else (data_dir / "skills").resolve()
        )
    else:
        skills_dir = (data_dir / "skills").resolve()
    _ensure_outside_repo(skills_dir, "skills_dir")

    limits = _parse_limits(raw.get("limits"), target)
    images = _parse_images(raw.get("images"), target)
    ocr = _parse_ocr(raw.get("ocr"), target)
    workbench = _parse_workbench(raw.get("workbench"), target)
    browser = _parse_browser(raw.get("browser"), target)
    llm = _parse_llm(raw.get("llm"), target)
    sl = _parse_social_listening(raw.get("social_listening"), target, base_dir)
    profiles = _parse_profiles(raw.get("profiles"), target, base_dir)

    cfg = Config(
        data_dir=data_dir,
        skills_dir=skills_dir,
        limits=limits,
        images=images,
        ocr=ocr,
        workbench=workbench,
        browser=browser,
        llm=llm,
        social_listening=sl,
        profiles=profiles,
    )
    _validate_runtime_paths(cfg)
    return cfg


def _check_unknown(section: dict[str, Any], cls: type, name: str, path: Path) -> None:
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(section) - known)
    if unknown:
        raise ConfigError(
            f"{path} 的 [{name}] 里有不认识的项：{'、'.join(unknown)}。"
            f"支持：{'、'.join(sorted(known))}。"
        )


def _as_table(raw: object, name: str, path: Path) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} 的 [{name}] 应该是一段配置")
    return raw


def _parse_limits(raw: object, path: Path) -> Limits:
    d = _as_table(raw, "limits", path)
    _check_unknown(d, Limits, "limits", path)
    default = Limits()
    limits = Limits(
        comments_top_n=_expect_int(
            d.get("comments_top_n", default.comments_top_n), "limits.comments_top_n", path, low=0
        ),
        max_notes_per_keyword=_expect_int(
            d.get("max_notes_per_keyword", default.max_notes_per_keyword),
            "limits.max_notes_per_keyword",
            path,
            low=1,
        ),
        max_searches_per_run=_expect_int(
            d.get("max_searches_per_run", default.max_searches_per_run),
            "limits.max_searches_per_run",
            path,
            low=1,
        ),
        max_detail_pages_per_run=_expect_int(
            d.get("max_detail_pages_per_run", default.max_detail_pages_per_run),
            "limits.max_detail_pages_per_run",
            path,
            low=1,
        ),
        max_consecutive_failures=_expect_int(
            d.get("max_consecutive_failures", default.max_consecutive_failures),
            "limits.max_consecutive_failures",
            path,
            low=1,
        ),
        stale_abort_after=_expect_int(
            d.get("stale_abort_after", default.stale_abort_after),
            "limits.stale_abort_after",
            path,
            low=1,
        ),
        risk_cooldown_hours=_expect_number(
            d.get("risk_cooldown_hours", default.risk_cooldown_hours),
            "limits.risk_cooldown_hours",
            path,
            low=0.0,
        ),
        token_ttl_hours=_expect_number(
            d.get("token_ttl_hours", default.token_ttl_hours),
            "limits.token_ttl_hours",
            path,
            low=0.0,
        ),
        delay_min_seconds=_expect_number(
            d.get("delay_min_seconds", default.delay_min_seconds),
            "limits.delay_min_seconds",
            path,
            low=0.0,
        ),
        delay_max_seconds=_expect_number(
            d.get("delay_max_seconds", default.delay_max_seconds),
            "limits.delay_max_seconds",
            path,
            low=0.0,
        ),
    )
    if limits.delay_min_seconds > limits.delay_max_seconds:
        raise ConfigError(
            f"{path} 的 [limits] 间隔不对：delay_min_seconds ({limits.delay_min_seconds}) "
            f"不能大于 delay_max_seconds ({limits.delay_max_seconds})"
        )
    return limits


def _parse_images(raw: object, path: Path) -> Images:
    d = _as_table(raw, "images", path)
    _check_unknown(d, Images, "images", path)
    default = Images()
    hosts = (
        _expect_str_tuple(d["allowed_hosts"], "images.allowed_hosts", path)
        if "allowed_hosts" in d
        else default.allowed_hosts
    )
    return Images(
        max_per_note=_expect_int(
            d.get("max_per_note", default.max_per_note), "images.max_per_note", path, low=0
        ),
        max_bytes=_expect_int(
            d.get("max_bytes", default.max_bytes), "images.max_bytes", path, low=1024
        ),
        allowed_hosts=hosts,
    )


def _parse_ocr(raw: object, path: Path) -> OCR:
    d = _as_table(raw, "ocr", path)
    _check_unknown(d, OCR, "ocr", path)
    backend = _expect_str(d.get("backend", OCR().backend), "ocr.backend", path)
    if backend not in OCR_BACKENDS:
        opts = " / ".join(OCR_BACKENDS)
        raise ConfigError(f"{path} 的 ocr.backend 不合法：{backend!r}，可选：{opts}")
    return OCR(backend=backend)


def _parse_workbench(raw: object, path: Path) -> Workbench:
    d = _as_table(raw, "workbench", path)
    _check_unknown(d, Workbench, "workbench", path)
    port = _expect_int(d.get("port", 0), "workbench.port", path, low=0)
    if port > 65535:
        raise ConfigError(f"{path} 的 workbench.port 超出范围：{port}")
    return Workbench(port=port)


def _parse_browser(raw: object, path: Path) -> Browser:
    d = _as_table(raw, "browser", path)
    _check_unknown(d, Browser, "browser", path)
    return Browser(
        path=_expect_str(d.get("path", ""), "browser.path", path),
        headless=_expect_bool(d.get("headless", False), "browser.headless", path),
    )


def _parse_llm(raw: object, path: Path) -> LLM:
    d = _as_table(raw, "llm", path)
    _check_unknown(d, LLM, "llm", path)
    default = LLM()
    api_key = _expect_str(d.get("api_key", default.api_key), "llm.api_key", path)
    if api_key.strip():
        warnings.warn(
            f"{path} 在 [llm] 中明文配置了 api_key，建议改用 api_key_env 从环境变量读取。",
            UserWarning,
            stacklevel=2,
        )
    return LLM(
        base_url=_expect_str(d.get("base_url", default.base_url), "llm.base_url", path),
        api_key=api_key,
        api_key_env=_expect_str(d.get("api_key_env", default.api_key_env), "llm.api_key_env", path),
        model=_expect_str(d.get("model", default.model), "llm.model", path),
        vision_model=_expect_str(
            d.get("vision_model", default.vision_model), "llm.vision_model", path
        ),
        fallback_model=_expect_str(
            d.get("fallback_model", default.fallback_model), "llm.fallback_model", path
        ),
        max_tokens=_expect_int(
            d.get("max_tokens", default.max_tokens), "llm.max_tokens", path, low=128
        ),
        timeout_seconds=_expect_number(
            d.get("timeout_seconds", default.timeout_seconds),
            "llm.timeout_seconds",
            path,
            low=1.0,
        ),
        request_interval=_expect_number(
            d.get("request_interval", default.request_interval),
            "llm.request_interval",
            path,
            low=0.0,
        ),
    )


def _parse_social_listening(
    raw: object, path: Path, base_dir: Path
) -> SocialListeningIntegration:
    d = _as_table(raw, "social_listening", path)
    _check_unknown(d, SocialListeningIntegration, "social_listening", path)
    cmd = (
        _expect_str_tuple(d["mcp_command"], "social_listening.mcp_command", path)
        if "mcp_command" in d
        else ()
    )
    raw_db = _expect_str(d.get("db_path", ""), "social_listening.db_path", path).strip()
    resolved_db = str(_resolve_config_path(raw_db, base_dir)) if raw_db else ""
    return SocialListeningIntegration(
        enabled=_expect_bool(d.get("enabled", False), "social_listening.enabled", path),
        mcp_command=cmd,
        db_path=resolved_db,
    )


def _parse_profiles(raw: object, path: Path, base_dir: Path) -> dict[str, KeywordProfile]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} 的 [profiles] 格式不对")
    out: dict[str, KeywordProfile] = {}
    known = {f.name for f in fields(KeywordProfile)} - {"name"}
    for name, values in raw.items():
        if not isinstance(values, dict):
            raise ConfigError(f'{path} 的 [profiles."{name}"] 应该是一段配置')
        unknown = sorted(set(values) - known)
        if unknown:
            raise ConfigError(
                f'{path} 的 [profiles."{name}"] 里有不认识的项：{"、".join(unknown)}。'
                f'支持：{"、".join(sorted(known))}。'
            )
        if "slug" not in values:
            raise ConfigError(
                f'{path} 的 [profiles."{name}"] 缺少必填项 slug'
                "（小写字母/数字/连字符，用作数据库键和 Skill 目录名）"
            )
        slug = _expect_str(values["slug"], f'profiles."{name}".slug', path)
        if slug in out:
            raise ConfigError(f"{path} 中存在重复的分组 slug：{slug!r}")

        skill_dir_raw = _expect_str(
            values.get("skill_dir", ""), f'profiles."{name}".skill_dir', path
        )
        skill_dir = ""
        if skill_dir_raw.strip():
            resolved_sd = _resolve_config_path(skill_dir_raw, base_dir)
            _ensure_outside_repo(resolved_sd, f'profiles."{name}".skill_dir')
            skill_dir = str(resolved_sd)

        keywords = (
            _expect_str_tuple(values["keywords"], f'profiles."{name}".keywords', path)
            if "keywords" in values
            else ()
        )
        exclude = (
            _expect_str_tuple(values["exclude"], f'profiles."{name}".exclude', path)
            if "exclude" in values
            else ()
        )
        skip_reasons = (
            _expect_str_tuple(values["skip_reasons"], f'profiles."{name}".skip_reasons', path)
            if "skip_reasons" in values
            else DEFAULT_SKIP_REASONS
        )
        if not skip_reasons:
            skip_reasons = DEFAULT_SKIP_REASONS

        try:
            prof = KeywordProfile(
                name=name,
                slug=slug,
                description=_expect_str(
                    values.get("description", ""), f'profiles."{name}".description', path
                ),
                platform=_expect_str(
                    values.get("platform", "xiaohongshu"), f'profiles."{name}".platform', path
                ),
                mode=_expect_str(values.get("mode", "observe"), f'profiles."{name}".mode', path),
                account_label=_expect_str(
                    values.get("account_label", "main"), f'profiles."{name}".account_label', path
                ),
                keywords=keywords,
                exclude=exclude,
                skip_reasons=skip_reasons,
                note_type=_expect_str(
                    values.get("note_type", "all"), f'profiles."{name}".note_type', path
                ),
                sort_by=_expect_str(
                    values.get("sort_by", "latest"), f'profiles."{name}".sort_by', path
                ),
                publish_time=_expect_str(
                    values.get("publish_time", "week"), f'profiles."{name}".publish_time', path
                ),
                skill_dir=skill_dir,
            )
        except ValueError as e:
            raise ConfigError(f'{path} 的 [profiles."{name}"] 配置错误：{e}') from e
        out[slug] = prof
    return out
