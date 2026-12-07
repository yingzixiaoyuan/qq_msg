import hmac
import json
import re

from .config import Settings
from .models import ConfigError, TargetType

_FINGERPRINT = re.compile(r"(?:c2c|group):[0-9a-f]{24}")
_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
ALIAS_HELP = "别名须为 1–64 个字母、数字、下划线或连字符，且以字母或数字开头"


def valid_alias(alias: object) -> bool:
    return isinstance(alias, str) and _ALIAS.fullmatch(alias) is not None


def validate_fingerprint(value: str) -> None:
    if not _FINGERPRINT.fullmatch(value):
        raise ConfigError("--target 必须是观察模式输出的会话指纹，如 c2c:<24 位十六进制>")


def target_fingerprint(settings: Settings, scene: TargetType, openid: str) -> str:
    material = json.dumps(["sender-probe-target-v1", settings.qq_app_id, scene, openid], ensure_ascii=True)
    digest = hmac.digest(settings.qq_app_secret.encode("utf-8"), material.encode("ascii"), "sha256").hex()
    return f"{scene}:{digest[:24]}"
