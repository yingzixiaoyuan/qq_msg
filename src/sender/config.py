import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from .models import ConfigError

DEFAULT_QQ_API_BASE_URL = "https://api.bot.qq.com"
_ASSIGNMENT = re.compile(r"(?:export\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.*)")
_VALUE = re.compile(r'''(?:"([^"]*)"|'([^']*)')\s*(?:#.*)?''')
_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR"}


@dataclass(frozen=True, slots=True)
class Settings:
    qq_app_id: str = field(repr=False)
    qq_app_secret: str = field(repr=False)
    qq_api_base_url: str = field(default=DEFAULT_QQ_API_BASE_URL, repr=False)
    log_level: str = "INFO"

    @property
    def mock(self) -> bool:
        return urlsplit(self.qq_api_base_url).scheme == "http"


def parse_endpoint(value: str) -> SplitResult | None:
    """Check the authority before giving a configured or discovered URL to aiohttp."""
    if not value or not value.isprintable() or re.search(r"[\s\\]", value):
        return None
    try:
        url = urlsplit(value)
        port = url.port
        if not url.hostname or url.username is not None or url.password is not None:
            return None
        if port == 0 or url.fragment:
            return None
    except ValueError:
        return None
    return url


def _read_env(path: Path, *, optional: bool) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        if optional:
            return {}
        raise ConfigError("找不到指定的 .env 文件") from None
    except (OSError, UnicodeError):
        raise ConfigError("无法读取 .env 文件") from None

    values = {}
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assignment = _ASSIGNMENT.fullmatch(line)
        if assignment is None:
            raise ConfigError(f".env 第 {number} 行不是变量赋值")
        key, value = assignment.groups()
        if value.startswith(('"', "'")):
            quoted = _VALUE.fullmatch(value)
            if quoted is None:
                raise ConfigError(f".env 第 {number} 行引号不匹配（{key}）")
            value = next(group for group in quoted.groups() if group is not None)
        else:
            value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].rstrip()
        values[key] = value
    return values


def load_settings(
    environ: Mapping[str, str] | None = None, *, env_file: Path | None = None
) -> Settings:
    env = os.environ if environ is None else environ
    file_values = _read_env(env_file or Path(".env"), optional=env_file is None)

    def first(*names: str, default: str = "") -> str:
        for source in (env, file_values):
            for name in names:
                if name in source:
                    return source[name].strip()
        return default

    app_id = first("QQ_APP_ID", "AppID")
    secret = first("QQ_APP_SECRET", "AppSecret")
    base_url = first("QQ_API_BASE_URL", default=DEFAULT_QQ_API_BASE_URL).rstrip("/")
    log_level = first("SENDER_LOG_LEVEL", default="INFO").upper()
    invalid = []
    if not app_id or not app_id.isprintable():
        invalid.append("QQ_APP_ID (AppID)")
    if not secret or not secret.isprintable():
        invalid.append("QQ_APP_SECRET (AppSecret)")
    url = parse_endpoint(base_url)
    if not url or url.query or not (
        url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1")
    ):
        invalid.append("QQ_API_BASE_URL")
    if log_level not in _LOG_LEVELS:
        invalid.append("SENDER_LOG_LEVEL")
    if invalid:
        raise ConfigError("缺失或无效的配置：" + "、".join(invalid))
    return Settings(app_id, secret, base_url, log_level)
