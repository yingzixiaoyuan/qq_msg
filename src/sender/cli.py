import argparse
import asyncio
import json
import signal
import sys
from pathlib import Path
from urllib.parse import quote

import aiohttp

from .app import ServiceOptions, run_service
from .config import load_local_settings, load_settings
from .logging_setup import configure_logging
from .models import ConfigError, MessageMode
from .probe import ProbeOptions, run_probe
from .targets import valid_alias


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sender", description="Sender QQ 机器人服务与协议探测")
    parser.add_argument("--env-file", type=Path, help="配置文件，默认读取当前目录的 .env（若存在）")
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("probe", help="有界时长的脱敏探测；默认不发送消息")
    serve = commands.add_parser("serve", help="在前台处理 QQ 基础指令")
    status = commands.add_parser("status", help="查看运行状态")
    targets = commands.add_parser("targets", help="发现、绑定并管理接收对象")
    send = commands.add_parser("send", help="提交一条文本通知")
    message = commands.add_parser("message", help="查看发送任务")
    for command in (probe, serve, status, targets, send, message):
        command.add_argument("--env-file", type=Path, default=argparse.SUPPRESS, help="指定配置文件")
    target_actions = targets.add_subparsers(dest="action", required=True)
    target_actions.add_parser("list").add_argument("--pending", action="store_true")
    bind = target_actions.add_parser("bind")
    bind.add_argument("candidate_id")
    bind.add_argument("--alias", required=True)
    for action in ("enable", "disable"):
        target_actions.add_parser(action).add_argument("alias")
    for field in ("target", "text"):
        send.add_argument(f"--{field}", required=True)
    send.add_argument("--key", help="可选的重试去重键；不传则每次创建新通知")
    message_actions = message.add_subparsers(dest="action", required=True)
    message_actions.add_parser("get").add_argument("message_id")
    probe.add_argument("--confirm-live", action="store_true", help="已确认测试对象和授权，允许连接非模拟地址")
    probe.add_argument("--duration", type=int, default=120, help="探测秒数，1–86400（默认 120）")
    probe.add_argument("--target", help="仅观察或测试指定会话；填观察模式输出的 target 指纹")
    serve.add_argument("--target", action="append", default=[], help="只处理指定测试会话，填探测输出的 target 指纹，可重复指定")
    actions = probe.add_mutually_exclusive_group()
    actions.add_argument("--send", choices=list(MessageMode), type=MessageMode, help="在指定会话被本轮指令触发后发送一条测试消息")
    actions.add_argument("--reconnect-once", action="store_true", help="READY 后主动断开一次并验证 RESUMED")
    actions.add_argument("--watch-token", action="store_true", help="等待 Access Token 提前刷新，不强制提前签发")
    return parser


async def _run(args: argparse.Namespace, options: ProbeOptions | ServiceOptions) -> int:
    settings = load_settings(env_file=args.env_file, require_service=isinstance(options, ServiceOptions))
    formatter = configure_logging(settings)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    installed = []
    for name in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(name, stop.set)
            installed.append(name)
        except NotImplementedError:
            pass
    try:
        if isinstance(options, ProbeOptions):
            ok = await run_probe(settings, options, stop=stop, register_token=formatter.register_token)
        else:
            ok = await run_service(settings, options, stop=stop, register_token=formatter.register_token)
        return 0 if ok else 1
    finally:
        for name in installed:
            loop.remove_signal_handler(name)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command in {"probe", "serve"}:
            return asyncio.run(_run(args, _options(args, parser)))
        return asyncio.run(_run_client(args))
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 1
    except KeyboardInterrupt:
        return 130


def _options(args: argparse.Namespace, parser: argparse.ArgumentParser) -> ProbeOptions | ServiceOptions:
    if args.command == "probe":
        if not 1 <= args.duration <= 86400:
            parser.error("--duration 必须在 1 至 86400 秒之间")
        if args.send is not None and args.target is None:
            parser.error("--send 必须同时指定 --target")
        return ProbeOptions(
            duration=args.duration, confirm_live=args.confirm_live, target=args.target,
            mode=args.send, reconnect_once=args.reconnect_once, watch_token=args.watch_token,
        )
    return ServiceOptions(targets=frozenset(args.target))


async def _run_client(args: argparse.Namespace) -> int:
    local = load_local_settings(env_file=args.env_file)
    headers = {}
    if local.api_token and args.command in {"status", "targets"}:
        headers["Authorization"] = f"Bearer {local.api_token}"
    method, body = "GET", None
    if args.command == "status":
        path = "/v1/status"
    elif args.command == "message":
        if not args.message_id or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in args.message_id):
            raise ConfigError("无效的任务 ID")
        path = f"/v1/messages/{quote(args.message_id, safe='')}"
    elif args.command == "send":
        if not valid_alias(args.target):
            raise ConfigError("无效的接收对象别名")
        path = f"/v1/messages?target={quote(args.target, safe='')}"
        method, body = "POST", {"text": args.text}
        if args.key is not None:
            if not 1 <= len(args.key) <= 128 or not all("!" <= c <= "~" for c in args.key):
                raise ConfigError("幂等键须为 1–128 个可见 ASCII 字符")
            headers["Idempotency-Key"] = args.key
    elif args.action == "list":
        path = "/v1/targets?pending=true" if args.pending else "/v1/targets"
    elif args.action == "bind":
        path = "/v1/targets/bind"
        method, body = "POST", {"candidate_id": args.candidate_id, "alias": args.alias}
    else:
        if not valid_alias(args.alias):
            raise ConfigError("无效的接收对象别名")
        path = f"/v1/targets/{args.alias}"
        method, body = "PATCH", {"local_enabled": args.action == "enable"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), trust_env=False) as session:
            async with session.request(method, local.base_url + path, json=body, headers=headers,
                                       allow_redirects=False) as response:
                data = await response.json()
                success = 200 <= response.status < 300
    except (aiohttp.ClientError, TimeoutError, ValueError):
        print("本地 Sender 接口不可用，请检查服务和 SENDER_PORT", file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2), file=sys.stdout if success else sys.stderr)
    return 0 if success else 1
