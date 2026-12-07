import argparse
import asyncio
import signal
import sys
from pathlib import Path

from .app import ServiceOptions, run_service
from .config import load_settings
from .logging_setup import configure_logging
from .models import ConfigError, MessageMode
from .probe import ProbeOptions, run_probe


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sender", description="Sender QQ 机器人服务与协议探测")
    commands = parser.add_subparsers(dest="command", required=True)
    probe = commands.add_parser("probe", help="有界时长的脱敏探测；默认不发送消息")
    serve = commands.add_parser("serve", help="在前台处理 QQ 基础指令")
    for command in (probe, serve):
        command.add_argument("--env-file", type=Path, help="配置文件，默认读取当前目录的 .env（若存在）")
    probe.add_argument("--confirm-live", action="store_true", help="已确认测试对象和授权，允许连接非模拟地址")
    probe.add_argument("--duration", type=int, default=120, help="探测秒数，1–86400（默认 120）")
    probe.add_argument("--target", help="仅观察或测试指定会话；填观察模式输出的 target 指纹")
    serve.add_argument("--target", action="append", default=[], help="只回复指定测试会话，填探测输出的 target 指纹，可重复指定")
    actions = probe.add_mutually_exclusive_group()
    actions.add_argument("--send", choices=list(MessageMode), type=MessageMode, help="在指定会话被本轮指令触发后发送一条测试消息")
    actions.add_argument("--reconnect-once", action="store_true", help="READY 后主动断开一次并验证 RESUMED")
    actions.add_argument("--watch-token", action="store_true", help="等待 Access Token 提前刷新，不强制提前签发")
    return parser


async def _run(args: argparse.Namespace, options: ProbeOptions | ServiceOptions) -> int:
    settings = load_settings(env_file=args.env_file)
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
        return asyncio.run(_run(args, _options(args, parser)))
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
