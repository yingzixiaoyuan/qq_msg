from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .models import QQEvent, TargetType
from .targets import ALIAS_HELP, valid_alias

log = logging.getLogger(__name__)


class Command(ABC):
    name: str
    summary: str
    accepts_arguments = False

    @abstractmethod
    def response(self, commands: Iterable[Command]) -> str:
        """Generate text for a reply to the triggering message."""

    def create_reply(
        self, event: QQEvent, arguments: str, commands: Iterable[Command], expires_at: datetime,
    ) -> CommandReply:
        return CommandReply(event, self.response(commands), expires_at)


class PingCommand(Command):
    name = "/ping"
    summary = "检查机器人是否在线"

    def response(self, commands: Iterable[Command]) -> str:
        return "pong"


class HelpCommand(Command):
    name = "/help"
    summary = "查看可用指令"

    def response(self, commands: Iterable[Command]) -> str:
        return "可用指令\n" + "\n".join(f"{command.name}  {command.summary}" for command in commands)


class BindCommand(Command):
    name = "/bind"
    summary = "绑定通知接收别名（仅单聊）：/bind <QQ号或别名>"
    accepts_arguments = True

    def response(self, commands: Iterable[Command]) -> str:
        return "用法：/bind <QQ号或别名>\n例如：/bind 123456789 或 /bind me"

    def create_reply(
        self, event: QQEvent, arguments: str, commands: Iterable[Command], expires_at: datetime,
    ) -> CommandReply:
        if event.target_type is not TargetType.C2C:
            return CommandReply(event, "请在与机器人的单聊中发送 /bind <QQ号或别名>。", expires_at)
        if not arguments:
            return CommandReply(event, self.response(commands), expires_at)
        if not valid_alias(arguments):
            return CommandReply(event, f"{ALIAS_HELP}\n{self.response(commands)}", expires_at)
        # Storage resolves the result together with binding and reply deduplication.
        return CommandReply(event, "", expires_at, bind_alias=arguments)


@dataclass(frozen=True, slots=True, repr=False)
class CommandReply:
    event: QQEvent
    content: str
    expires_at: datetime
    bind_alias: str | None = None


class CommandRouter:
    def __init__(self, commands: Iterable[Command]) -> None:
        self._commands: dict[str, Command] = {}
        for command in commands:
            if command.name in self._commands:
                raise ValueError(f"duplicate command: {command.name}")
            self._commands[command.name] = command

    def create_reply(self, event: QQEvent, now: datetime) -> CommandReply | None:
        if event.message_type != 0 or event.msg_id is None or event.content is None:
            return None
        parts = event.content.strip().split(maxsplit=1)
        if not parts:
            return None
        command = self._commands.get(parts[0])
        arguments = parts[1] if len(parts) == 2 else ""
        if command is None or (arguments and not command.accepts_arguments):
            return None
        expires_at = event.reply_deadline(now)
        if expires_at is None:
            log.warning("QQ command ignored: missing or invalid source timestamp")
            return None
        if expires_at <= now:
            log.info("QQ command ignored: outcome=expired")
            return None
        return command.create_reply(event, arguments, self._commands.values(), expires_at)
