from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

REPLY_TTL = timedelta(minutes=55)


class ConfigError(ValueError):
    """Invalid local configuration, without any configuration values."""


class QQAuthTransientError(Exception):
    """Token exchange temporarily unavailable."""


class QQAuthPermanentError(Exception):
    """QQ explicitly rejected the credentials or access."""


class GatewayDiscoveryError(Exception):
    """No usable gateway URL could be discovered."""


class ConnectionState(StrEnum):
    STARTING = "starting"
    READY = "ready"
    RECONNECTING = "reconnecting"
    FAILED = "failed"
    STOPPING = "stopping"


class TargetType(StrEnum):
    C2C = "c2c"
    GROUP = "group"


class MessageMode(StrEnum):
    PROACTIVE = "proactive"
    REPLY = "reply"


class SendOutcome(StrEnum):
    SENT = "sent"
    EXPIRED = "expired"
    FAILED_AUTH = "failed_auth"
    FAILED_PERMANENT = "failed_permanent"
    FAILED_RATE_LIMIT = "failed_rate_limit"
    FAILED_DAILY_QUOTA = "failed_daily_quota"
    FAILED_RETRYABLE_PRE_SEND = "failed_retryable_pre_send"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class SendResult:
    outcome: SendOutcome
    qq_msg_id: str | None = None
    http_status: int | None = None
    err_code: int | None = None
    trace_id: str | None = None
    retry_after_sec: int | None = None
    rate_limit_scope: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class QQEvent:
    event_type: str
    target_type: TargetType
    openid: str
    field_types: dict[str, str]
    event_id: str | None = None
    msg_id: str | None = None
    content: str | None = None
    message_type: int | None = None
    timestamp: datetime | None = None
    sender_openid: str | None = None

    def reply_deadline(self, now: datetime) -> datetime | None:
        if self.timestamp is None:
            return None
        return min(self.timestamp, now) + REPLY_TTL


@dataclass(frozen=True, slots=True, repr=False)
class QQInteraction:
    id: str
    interaction_type: int
    target_type: TargetType
    target_openid: str
    user_openid: str | None
    button_id: str | None
    button_data: str | None
