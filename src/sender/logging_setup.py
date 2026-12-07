import logging
import re
from collections import deque

from .config import Settings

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
    formatter = RedactingFormatter(settings.qq_app_secret)
    handler = logging.StreamHandler()
    handler.setFormatter(formatter)
    logger = logging.getLogger("sender")
    logger.handlers[:] = [handler]
    logger.setLevel(settings.log_level)
    logger.propagate = False
    return formatter
