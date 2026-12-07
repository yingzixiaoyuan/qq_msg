import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .models import QQEvent, QQInteraction, TargetType

log = logging.getLogger(__name__)
_MESSAGES = {"C2C_MESSAGE_CREATE": TargetType.C2C, "GROUP_AT_MESSAGE_CREATE": TargetType.GROUP}
_RELATIONS = {
    "FRIEND_ADD": TargetType.C2C,
    "FRIEND_DEL": TargetType.C2C,
    "C2C_MSG_REJECT": TargetType.C2C,
    "C2C_MSG_RECEIVE": TargetType.C2C,
    "GROUP_ADD_ROBOT": TargetType.GROUP,
    "GROUP_DEL_ROBOT": TargetType.GROUP,
    "GROUP_MSG_REJECT": TargetType.GROUP,
    "GROUP_MSG_RECEIVE": TargetType.GROUP,
}
_OBSERVED_FIELDS = (
    "id", "openid", "group_openid", "content", "message_type", "msg_type", "timestamp",
    "author", "attachments", "message_reference", "event_id",
)
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})")


@dataclass(frozen=True, slots=True, repr=False)
class IncompleteDispatch:
    """Schema-only diagnostic, with an optional OpenID for target filtering."""

    event_type: str
    target_type: TargetType
    openid: str | None
    field_types: dict[str, str]


def identifier(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() and value.isprintable() else None


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value.rstrip("z") + ("Z" if value.endswith("z") else "")).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _field_type(source: dict[str, Any], name: str) -> str:
    if name not in source:
        return "absent"
    return {
        str: "string", int: "integer", float: "number", bool: "boolean", list: "array",
        dict: "object", type(None): "null",
    }.get(type(source[name]), "invalid")


def parse_dispatch(
    frame: dict[str, Any], *, on_incomplete: Callable[[IncompleteDispatch], None] | None = None,
) -> QQEvent | None:
    name = frame.get("t")
    if not isinstance(name, str) or (name not in _MESSAGES and name not in _RELATIONS):
        return None
    raw_data = frame.get("d")
    data = raw_data if isinstance(raw_data, dict) else {}
    is_message = name in _MESSAGES
    scene = _MESSAGES[name] if is_message else _RELATIONS[name]
    author = data["author"] if isinstance(data.get("author"), dict) else {}
    if scene is TargetType.GROUP:
        openid = identifier(data.get("group_openid"))
    elif is_message:
        openid = identifier(author.get("user_openid"))
    else:
        openid = identifier(data.get("openid"))
    if openid in {".", ".."}:
        openid = None
    msg_id = identifier(data.get("id")) if is_message else None

    # Sample only known schema keys and their types. Never copy arbitrary values or keys.
    fields = {f"d.{key}": _field_type(data, key) for key in _OBSERVED_FIELDS}
    fields["id"] = _field_type(frame, "id")
    fields["d"] = _field_type(frame, "d")
    for key in ("user_openid", "member_openid"):
        fields[f"d.author.{key}"] = _field_type(author, key)
    if openid is None or (is_message and msg_id is None):
        log.warning("ignoring %s: invalid target OpenID or missing message id", name)
        if on_incomplete is not None:
            on_incomplete(IncompleteDispatch(name, scene, openid, fields))
        return None
    content = data.get("content") if is_message else None
    message_type = data.get("message_type") if is_message else None
    return QQEvent(
        event_type=name, target_type=scene, openid=openid, field_types=fields,
        event_id=identifier(frame.get("id")), msg_id=msg_id,
        content=content if isinstance(content, str) else None,
        message_type=message_type if type(message_type) is int else None,
        timestamp=_timestamp(data.get("timestamp")) if is_message else None,
        sender_openid=identifier(author.get("member_openid")) if scene is TargetType.GROUP else openid,
    )


def parse_interaction(frame: dict[str, Any]) -> QQInteraction | None:
    if frame.get("t") != "INTERACTION_CREATE" or not isinstance(frame.get("d"), dict):
        return None
    data = frame["d"]
    interaction_id = identifier(data.get("id"))
    kind = data.get("type")
    if interaction_id is None or interaction_id in {".", ".."} or type(kind) is not int or kind not in {11, 12}:
        return None
    scene = data.get("scene")
    if scene is None:
        scene = {1: "group", 2: "c2c"}.get(data.get("chat_type")) if type(data.get("chat_type")) is int else None
    if not isinstance(scene, str) or scene not in {"c2c", "group"}:
        return None
    target = identifier(data.get("user_openid" if scene == "c2c" else "group_openid"))
    if not target or target in {".", ".."}:
        return None
    nested = data.get("data")
    resolved = nested.get("resolved") if isinstance(nested, dict) else None
    resolved = resolved if isinstance(resolved, dict) else {}
    button_data = resolved.get("button_data")
    return QQInteraction(
        interaction_id, kind, TargetType(scene), target,
        identifier(data.get("user_openid" if scene == "c2c" else "group_member_openid")),
        identifier(resolved.get("button_id")), button_data if isinstance(button_data, str) else None,
    )
