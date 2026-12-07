import hmac
import json
import re

from .config import Settings
from .models import ConfigError, TargetType

_FINGERPRINT = re.compile(r"(?:c2c|group):[0-9a-f]{24}")


def validate_fingerprint(value: str) -> None:
    if not _FINGERPRINT.fullmatch(value):
        raise ConfigError("--target 必须是观察模式输出的会话指纹，如 c2c:<24 位十六进制>")


def target_fingerprint(settings: Settings, scene: TargetType, openid: str) -> str:
    material = json.dumps(["sender-probe-target-v1", settings.qq_app_id, scene, openid], ensure_ascii=True)
    digest = hmac.digest(settings.qq_app_secret.encode("utf-8"), material.encode("ascii"), "sha256").hex()
    return f"{scene}:{digest[:24]}"
