from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from .models import QQEvent

log = logging.getLogger(__name__)


class Command(ABC):
    name: str
    summary: str

    @abstractmethod
    def response(self, commands: Iterable[Command]) -> str:
        """Generate text for a reply to the triggering message."""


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


@dataclass(frozen=True, slots=True, repr=False)
class CommandReply:
    event: QQEvent
    content: str
    expires_at: datetime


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
        command = self._commands.get(event.content.strip())
        if command is None:
            return None
        expires_at = event.reply_deadline(now)
        if expires_at is None:
            log.warning("QQ command ignored: missing or invalid source timestamp")
            return None
        if expires_at <= now:
            log.info("QQ command ignored: outcome=expired")
            return None
        return CommandReply(event, command.response(self._commands.values()), expires_at)
