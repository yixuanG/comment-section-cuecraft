"""本机配置读取。配置文件在仓库之外，不进版本管理。"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

from .models import KeywordProfile

DEFAULT_CONFIG_PATH = Path("~/.config/comment-section-cuecraft/config.toml")
REPO_ROOT = Path(__file__).resolve().parents[2]
LOCAL_CONFIG_NAMES = (Path("config.toml"), Path(".config/config.toml"))


@dataclass(frozen=True)
class Limits:
    comments_top_n: int = 20
    max_notes_per_keyword: int = 20
    delay_min_seconds: float = 3.0
    delay_max_seconds: float = 10.0


@dataclass(frozen=True)
class Browser:
    path: str = ""
    headless: bool = False


@dataclass(frozen=True)
class LLM:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    vision_model: str = ""
    fallback_model: str = ""
    timeout_seconds: float = 60.0
    request_interval: float = 0.5


@dataclass(frozen=True)
class SocialListeningIntegration:
    """预留给 social-listening-pipeline 的只读挂接配置。"""

    enabled: bool = False
    db_path: str = ""
    mcp_command: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    data_dir: Path
    skills_dir: Path
    limits: Limits = field(default_factory=Limits)
    browser: Browser = field(default_factory=Browser)
    llm: LLM = field(default_factory=LLM)
    social_listening: SocialListeningIntegration = field(
        default_factory=SocialListeningIntegration
    )
    profiles: dict[str, KeywordProfile] = field(default_factory=dict)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "cuecraft.db"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    def browser_profile_dir(self, platform: str) -> Path:
        return self.data_dir / "browser" / platform


class ConfigError(Exception):
    pass


def config_path() -> Path:
    env = os.environ.get("CUECRAFT_CONFIG")
    if env:
        return Path(env).expanduser()
    default = DEFAULT_CONFIG_PATH.expanduser()
    if default.is_file():
        return default
    roots: list[Path] = []
    for root in (Path.cwd(), REPO_ROOT):
        resolved = root.resolve()
        if resolved not in roots:
            roots.append(resolved)
    for root in roots:
        for rel in LOCAL_CONFIG_NAMES:
            candidate = root / rel
            if candidate.is_file():
                return candidate
    return default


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
    data_dir = Path(raw["data_dir"]).expanduser().resolve()
    if data_dir == REPO_ROOT or REPO_ROOT in data_dir.parents:
        raise ConfigError(f"data_dir 不能放在仓库目录里：{data_dir}")

    raw_skills = raw.get("skills_dir")
    skills_dir = (
        Path(raw_skills).expanduser().resolve() if raw_skills else (data_dir / "skills")
    )

    sl_raw = dict(raw.get("social_listening") or {})
    if "mcp_command" in sl_raw:
        if not isinstance(sl_raw["mcp_command"], list):
            raise ConfigError(f"{target} 的 [social_listening] 里 mcp_command 应该是列表")
        sl_raw["mcp_command"] = tuple(str(x) for x in sl_raw["mcp_command"])

    limits = _section(Limits, raw.get("limits"), "limits", target)
    if limits.delay_min_seconds < 0 or limits.delay_max_seconds < limits.delay_min_seconds:
        raise ConfigError(f"{target} 的 [limits] 间隔设置不对：需要 0 <= delay_min <= delay_max")
    if limits.comments_top_n < 0 or limits.max_notes_per_keyword <= 0:
        raise ConfigError(f"{target} 的 [limits] 数量上限不对")

    return Config(
        data_dir=data_dir,
        skills_dir=skills_dir,
        limits=limits,
        browser=_section(Browser, raw.get("browser"), "browser", target),
        llm=_section(LLM, raw.get("llm"), "llm", target),
        social_listening=_section(
            SocialListeningIntegration, sl_raw, "social_listening", target
        ),
        profiles=_profiles(raw.get("profiles"), target),
    )


def _profiles(raw: object, path: Path) -> dict[str, KeywordProfile]:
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
        parsed = dict(values)
        for key in ("keywords", "exclude"):
            if key in parsed:
                if not isinstance(parsed[key], list):
                    raise ConfigError(f'{path} 的 [profiles."{name}"] 里 {key} 应该是列表')
                parsed[key] = tuple(str(x).strip() for x in parsed[key] if str(x).strip())
        try:
            out[name] = KeywordProfile(name=name, **parsed)
        except ValueError as e:
            raise ConfigError(f'{path} 的 [profiles."{name}"] 配置错误：{e}') from e
    return out


def _section(cls, raw: object, name: str, path: Path):
    if raw is None:
        return cls()
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} 的 [{name}] 应该是一段配置")
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(
            f"{path} 的 [{name}] 里有不认识的项：{'、'.join(unknown)}。"
            f"支持：{'、'.join(sorted(known))}。"
        )
    return cls(**raw)
