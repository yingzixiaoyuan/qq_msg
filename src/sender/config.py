import math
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
class LocalSettings:
    api_token: str = field(default="", repr=False)
    port: int = 8765

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@dataclass(frozen=True, slots=True)
class Settings:
    qq_app_id: str = field(repr=False)
    qq_app_secret: str = field(repr=False)
    qq_api_base_url: str = field(default=DEFAULT_QQ_API_BASE_URL, repr=False)
    log_level: str = "INFO"

    local: LocalSettings = field(default_factory=LocalSettings)
    data_dir: Path = field(default_factory=lambda: Path.home() / ".local/share/sender")
    outbox_limit: int = 1000
    reply_reserve: int = 20
    message_ttl_seconds: int = 86400
    global_send_interval_sec: float = 3.0
    target_send_interval_sec: float = 4.0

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


def _number(values, key, default, minimum, maximum, *, cast=int):
    try:
        number = cast(values.get(key, default))
        if (cast is not float or math.isfinite(number)) and minimum <= number <= maximum:
            return number
    except (ValueError, OverflowError):
        pass
    raise ConfigError(f"缺失或无效的配置：{key}")


def _local(values) -> LocalSettings:
    token = values.get("SENDER_API_TOKEN", "").strip()
    if not token or not re.fullmatch(r"[!-~]+", token):
        raise ConfigError("缺失或无效的配置：SENDER_API_TOKEN")
    if values.get("SENDER_BIND_HOST", "127.0.0.1").strip() != "127.0.0.1":
        raise ConfigError("无效的配置：SENDER_BIND_HOST 必须为 127.0.0.1")
    return LocalSettings(token, _number(values, "SENDER_PORT", 8765, 1, 65535))


def load_local_settings(*, env_file: Path | None = None) -> LocalSettings:
    return _local(_read_env(env_file or Path(".env"), optional=env_file is None) | dict(os.environ))


def load_settings(
    environ: Mapping[str, str] | None = None, *, env_file: Path | None = None,
    require_service: bool = False,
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
    if not require_service:
        return Settings(app_id, secret, base_url, log_level)
    values = file_values | dict(env)
    local = _local(values)
    raw_directory = first("SENDER_DATA_DIR", default="~/.local/share/sender")
    if not raw_directory:
        raise ConfigError("无效的配置：SENDER_DATA_DIR")
    try:
        directory = Path(raw_directory).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        raise ConfigError("无效的配置：SENDER_DATA_DIR") from None
    capacity = _number(values, "SENDER_OUTBOX_LIMIT", 1000, 1, float("inf"))
    reserve = _number(values, "SENDER_REPLY_RESERVE", 20 if capacity > 20 else 0, 0, capacity - 1)
    return Settings(
        app_id, secret, base_url, log_level, local, directory, capacity, reserve,
        _number(values, "SENDER_MESSAGE_TTL_SECONDS", 86400, 1, 604800),
        _number(values, "SENDER_GLOBAL_SEND_INTERVAL_SEC", 3.0, 0.1, float("inf"), cast=float),
        _number(values, "SENDER_TARGET_SEND_INTERVAL_SEC", 4.0, 0.1, float("inf"), cast=float),
    )
