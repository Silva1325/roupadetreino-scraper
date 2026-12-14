"""Load and validate config.yaml."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

MIN_DELAY_FLOOR_SECONDS = 1.0
_CURRENCY = re.compile(r"^[A-Z]{3}$")
_MARKET_PATH = re.compile(r"^/[A-Za-z0-9-]+$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
GENDERS = ("women", "men", "unisex")


class ConfigError(Exception):
    """config.yaml is missing or invalid."""


@dataclass(frozen=True)
class HttpSettings:
    user_agent: str
    min_delay_seconds: float = 5.0
    jitter_seconds: float = 3.0
    timeout_seconds: float = 30.0
    max_retries: int = 3
    backoff_base_seconds: float = 10.0
    max_backoff_seconds: float = 300.0
    respect_robots_txt: bool = True
    parallel_sources: int = 8     # stores scraped at the same time (each still one request at a time)


@dataclass(frozen=True)
class BackupSettings:
    enabled: bool
    directory: Path
    public_key_file: Path
    keep: int


@dataclass(frozen=True)
class AnchorSettings:
    enabled: bool


@dataclass(frozen=True)
class SourceConfig:
    name: str
    type: str
    enabled: bool
    options: dict[str, Any]


@dataclass(frozen=True)
class Config:
    timezone: str
    database_path: Path
    snapshots_dir: Path
    reports_dir: Path
    http: HttpSettings
    backup: BackupSettings
    anchoring: AnchorSettings
    sources: tuple[SourceConfig, ...]


def load_config(path: str | Path) -> Config:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    base_dir = path.resolve().parent

    def resolve(value: Any, key: str) -> Path:
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"'{key}' must be a non-empty path")
        p = Path(value).expanduser()
        return p if p.is_absolute() else base_dir / p

    timezone = _get(raw, "timezone", str, "config")
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"unknown timezone: {timezone!r}") from exc

    http_raw = _section(raw, "http")
    http = HttpSettings(
        user_agent=_get(http_raw, "user_agent", str, "http"),
        min_delay_seconds=_number(http_raw, "min_delay_seconds", 5.0),
        jitter_seconds=_number(http_raw, "jitter_seconds", 3.0),
        timeout_seconds=_number(http_raw, "timeout_seconds", 30.0),
        max_retries=int(_number(http_raw, "max_retries", 3)),
        backoff_base_seconds=_number(http_raw, "backoff_base_seconds", 10.0),
        max_backoff_seconds=_number(http_raw, "max_backoff_seconds", 300.0),
        respect_robots_txt=bool(http_raw.get("respect_robots_txt", True)),
        parallel_sources=int(_number(http_raw, "parallel_sources", 8)),
    )
    if http.min_delay_seconds < MIN_DELAY_FLOOR_SECONDS:
        raise ConfigError(
            f"http.min_delay_seconds must be at least {MIN_DELAY_FLOOR_SECONDS} (politeness floor)"
        )
    if http.max_retries < 0 or http.jitter_seconds < 0 or http.timeout_seconds <= 0:
        raise ConfigError("http: retries/jitter must be >= 0 and timeout > 0")
    if http.parallel_sources < 1:
        raise ConfigError("http.parallel_sources must be at least 1 (1 = one store after another)")

    backup_raw = _section(raw, "backup")
    backup = BackupSettings(
        enabled=bool(backup_raw.get("enabled", True)),
        directory=resolve(backup_raw.get("directory"), "backup.directory"),
        public_key_file=resolve(backup_raw.get("public_key_file"), "backup.public_key_file"),
        keep=int(_number(backup_raw, "keep", 30)),
    )
    if backup.keep < 1:
        raise ConfigError("backup.keep must be at least 1")

    anchor_raw = _section(raw, "anchoring")
    anchoring = AnchorSettings(
        enabled=bool(anchor_raw.get("enabled", True)),
    )

    sources_raw = raw.get("sources")
    if not isinstance(sources_raw, dict) or not sources_raw:
        raise ConfigError("'sources' must be a non-empty mapping")
    sources = tuple(_source(name, value) for name, value in sources_raw.items())

    return Config(
        timezone=timezone,
        database_path=resolve(raw.get("database_path"), "database_path"),
        snapshots_dir=resolve(raw.get("snapshots_dir"), "snapshots_dir"),
        reports_dir=resolve(raw.get("reports_dir", "data/reports"), "reports_dir"),
        http=http,
        backup=backup,
        anchoring=anchoring,
        sources=sources,
    )


def _source(name: str, value: Any) -> SourceConfig:
    if not isinstance(value, dict):
        raise ConfigError(f"source '{name}' must be a mapping")
    options = {k: v for k, v in value.items() if k not in ("type", "enabled")}
    currency = options.get("currency")
    if not isinstance(currency, str) or not _CURRENCY.match(currency):
        raise ConfigError(f"source '{name}': currency must be a 3-letter code like EUR")
    base_url = options.get("base_url")
    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise ConfigError(f"source '{name}': base_url must start with https://")
    market_path = options.get("market_path")
    if market_path is not None and (not isinstance(market_path, str) or not _MARKET_PATH.match(market_path)):
        raise ConfigError(f"source '{name}': market_path must look like /en-pt")
    paths = options.get("include_paths", [])
    if not isinstance(paths, list) or not all(isinstance(x, str) and x.startswith("/") for x in paths):
        raise ConfigError(f"source '{name}': include_paths must be a list of paths like /p/sports-clothing/")
    if value.get("type") == "myprotein" and not paths:
        raise ConfigError(f"source '{name}': include_paths is required (otherwise supplements come in too)")
    for key in ("include_categories", "exclude_categories"):
        names = options.get(key, [])
        if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
            raise ConfigError(f"source '{name}': {key} must be a list of category names")
    if value.get("type") == "gasp":
        api_host = options.get("api_host")
        if not isinstance(api_host, str) or not _HOST.match(api_host):
            raise ConfigError(f"source '{name}': api_host is required, a host name like sfgroup.centra.com")
    genders = options.get("gender_by_category", {})
    if not isinstance(genders, dict) or not all(
        isinstance(k, str) and k.strip() and v in GENDERS for k, v in genders.items()
    ):
        raise ConfigError(f"source '{name}': gender_by_category must map category names to "
                          f"{', '.join(GENDERS)}")
    for key in ("min_delay_seconds", "jitter_seconds"):
        if key in options and (isinstance(options[key], bool) or not isinstance(options[key], (int, float))):
            raise ConfigError(f"source '{name}': {key} must be a number of seconds")
    if options.get("min_delay_seconds", MIN_DELAY_FLOOR_SECONDS) < MIN_DELAY_FLOOR_SECONDS:
        raise ConfigError(f"source '{name}': min_delay_seconds must be at least "
                          f"{MIN_DELAY_FLOOR_SECONDS} (politeness floor)")
    if options.get("jitter_seconds", 0) < 0:
        raise ConfigError(f"source '{name}': jitter_seconds must be >= 0")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"source '{name}': enabled must be true or false")
    return SourceConfig(
        name=name,
        type=_get(value, "type", str, f"source '{name}'"),
        enabled=enabled,
        options=options,
    )


def _section(raw: dict, key: str) -> dict:
    value = raw.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"missing or invalid section '{key}'")
    return value


def _get(raw: dict, key: str, kind: type, where: str):
    value = raw.get(key)
    if not isinstance(value, kind) or (kind is str and not value.strip()):
        raise ConfigError(f"{where}: '{key}' is required and must be {kind.__name__}")
    return value


def _number(raw: dict, key: str, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"'{key}' must be a number")
    return float(value)
