import logging
import re
from collections import deque
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler

from .config import Settings
from .models import ConfigError

_AUTH_HEADER = re.compile(r'''(?i)(authorization["']?\s*:\s*["']?(?:bearer|qqbot)\s+)[^\s"',;}]+''')
_SECRET_FIELD = re.compile(
    r'''(?i)(["'](?:clientSecret|appSecret|access_token|SENDER_API_TOKEN)["']\s*:\s*)'''
    r'''("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')'''
)


class RedactingFormatter(logging.Formatter):
    """Redact after formatting, including interpolated values and exception text."""

    def __init__(self, *secrets: str) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        self._secrets = tuple(value for value in secrets if value)
        self._tokens: deque[str] = deque(maxlen=8)

    def register_token(self, token: str) -> None:
        self._tokens.append(token)

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        text = _AUTH_HEADER.sub(r"\1***", text)
        text = _SECRET_FIELD.sub(r'\1"***"', text)
        for value in sorted(set(self._secrets + tuple(self._tokens)), key=len, reverse=True):
            text = text.replace(value, "***")
        return text


def configure_logging(settings: Settings) -> RedactingFormatter:
    formatter = RedactingFormatter(settings.qq_app_secret, settings.local.api_token)
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger = logging.getLogger("sender")
    for previous in logger.handlers[:]:
        logger.removeHandler(previous)
        previous.close()
    logger.addHandler(handler)
    logger.setLevel(settings.log_level)
    logger.propagate = False
    return formatter


@contextmanager
def service_log(settings: Settings):
    logger = logging.getLogger("sender")
    try:
        directory = settings.data_dir / "logs"
        directory.mkdir(exist_ok=True, mode=0o700)
        handler = RotatingFileHandler(directory / "sender.log", maxBytes=10 * 1024 * 1024,
                                      backupCount=5, encoding="utf-8")
    except OSError:
        raise ConfigError("无法创建 Sender 日志文件") from None
    formatter = next((h.formatter for h in logger.handlers if isinstance(h.formatter, RedactingFormatter)), None)
    handler.setFormatter(formatter or RedactingFormatter(settings.qq_app_secret, settings.local.api_token))
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
