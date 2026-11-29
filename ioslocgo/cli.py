"""命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import signal
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import __version__
from .coords import SUPPORTED_SYSTEMS, haversine_meters, to_wgs84
from .location import (
    clear_location,
    hold_location,
    load_gpx_points,
    mount_ddi,
    play_gpx,
)
from .preflight import (
    Status,
    collect_env_summary,
    list_connected_devices,
    redact_results,
    run_all_checks,
)
from .tunnel import RsdAddress, TunnelError, elevate_hint, parse_tunnel_output

_MARKS = {Status.OK: "[  OK  ]", Status.FAIL: "[ 失败 ]", Status.SKIP: "[ 跳过 ]"}

# 匹配 "30.259150,120.151450" 或 "40.69,-74.04" 形式的参数，供 set / convert 拆分
_COMMA_PAIR_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*$"
)
_TRAILING_COMMA_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*,$")
_OPTIONS_WITH_VALUE = frozenset({"--rsd", "--source", "--udid", "--randomness"})


def _normalize_argv(argv: Sequence[str]) -> list[str]:
    """预处理命令行参数，兼容从地图直接复制的逗号分隔坐标写法。"""
    args = list(argv)
    # 找出首个非选项子命令（如 set / convert）
    subcmd: str | None = None
    skip_next = False
    for token in args:
        if skip_next:
            skip_next = False
            continue
        if token in _OPTIONS_WITH_VALUE:
            skip_next = True
            continue
        if token.startswith("-"):
            continue
        subcmd = token
        break

    if subcmd not in ("set", "convert"):
        return args

    out: list[str] = []
    skip_next = False
    after_double_dash = False
    seen_subcmd = False
    for token in args:
        if skip_next:
            out.append(token)
            skip_next = False
            continue
        if after_double_dash:
            out.append(token)
            continue
        if token == "--":
            after_double_dash = True
            out.append(token)
            continue
        if token in _OPTIONS_WITH_VALUE:
            skip_next = True
            out.append(token)
            continue
        if not seen_subcmd and not token.startswith("-"):
            seen_subcmd = True
            out.append(token)
            continue
        if token.startswith("-") and not _COMMA_PAIR_RE.match(token):
            out.append(token)
            continue
        pair = _COMMA_PAIR_RE.match(token)
        if pair:
            out.extend([pair.group(1), pair.group(2)])
            continue
        trailing = _TRAILING_COMMA_RE.match(token)
        if trailing:
            out.append(trailing.group(1))
            continue
        out.append(token)
    return out


class _ArgumentParser(argparse.ArgumentParser):
    def parse_args(  # type: ignore[override]
        self, args: Sequence[str] | None = None, namespace: argparse.Namespace | None = None
    ) -> argparse.Namespace:
        raw = sys.argv[1:] if args is None else args
        return super().parse_args(_normalize_argv(raw), namespace)


def _print_checks(results: list) -> bool:
    """打印自检结果，返回是否全部通过。"""
    print("环境自检")
    print("-" * 60)
    for item in results:
        print(f"{_MARKS[item.status]} {item.name}：{item.detail}")
        if item.hint:
            for line in item.hint.splitlines():
                print(f"         {line}")
    print("-" * 60)
    return all(r.ok for r in results)


def _validate_port(port: int, raw: str) -> int:
    if not (1 <= port <= 65535):
        raise SystemExit(
            f"无法解析 --rsd {raw!r}：端口 {port} 超出有效范围（1-65535）。\n"
            '正确写法："地址 端口"，例如：--rsd "fd13:d8fb:3cd1::1 61051"\n'
            "提示：通常无需该参数，省略即在本进程内建立免提权隧道。"
        )
    return port


def _resolve_rsd(args: argparse.Namespace) -> RsdAddress | None:
    """解析 --rsd 参数。

    返回 None 表示走默认的用户态隧道：在本进程内建立，无需管理员权限，
    用户也不必手动复制 RSD 地址。
    """
    if not args.rsd:
        return None

    # 同时接受 "地址 端口" 与 "地址,端口" 两种写法
    raw = args.rsd.replace(",", " ").split()
    if len(raw) == 2:
        try:
            port = int(raw[1])
        except ValueError:
            port = -1
        return RsdAddress(raw[0], _validate_port(port, args.rsd))
    parsed = parse_tunnel_output(args.rsd)
    if parsed:
        _validate_port(parsed.port, args.rsd)
        return parsed
    raise SystemExit(
        f"无法解析 --rsd {args.rsd!r}。\n"
        '正确写法："地址 端口"，例如：--rsd "fd13:d8fb:3cd1::1 61051"\n'
        "提示：通常无需该参数，省略即在本进程内建立免提权隧道。"
    )


def _convert(args: argparse.Namespace) -> tuple[float, float]:
    """按来源坐标系转换成 WGS-84，并打印偏移量。"""
    raw_lat, raw_lng = args.latitude, args.longitude
    if getattr(args, "lnglat", False):
        raw_lat, raw_lng = raw_lng, raw_lat
    lat, lng = to_wgs84(raw_lat, raw_lng, args.source)
    if args.source.lower() != "wgs84":
        offset = haversine_meters(raw_lat, raw_lng, lat, lng)
        print(
            f"坐标系转换：{args.source.upper()} "
            f"{raw_lat:.6f}, {raw_lng:.6f}"
            f"  ->  WGS-84 {lat:.6f}, {lng:.6f}（偏移 {offset:.0f} 米）"
        )
    else:
        print(f"坐标（WGS-84）：{lat:.6f}, {lng:.6f}")
    return lat, lng


async def _run_until_interrupt(
    coro_factory: Callable[[asyncio.Event, Callable[[], None]], object],
    label: str,
) -> int:
    """运行保持型任务，等待 Ctrl+C 退出。"""
    stop = asyncio.Event()
    ready = False
    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        stop.set()

    def on_ready() -> None:
        nonlocal ready
        ready = True
        print(f"\n{label}")
        print("按 Ctrl+C 停止。保持本进程运行，退出后设备将恢复真实定位。")

    # Windows 的 ProactorEventLoop 不支持 add_signal_handler，
    # 该平台依赖 KeyboardInterrupt 兜底
    with contextlib.suppress(NotImplementedError, AttributeError):
        loop.add_signal_handler(signal.SIGINT, request_stop)

    print("正在连接设备并建立隧道...")
    task = asyncio.create_task(coro_factory(stop, on_ready))
    try:
        await task
    except (asyncio.CancelledError, KeyboardInterrupt):
        stop.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, TunnelError, ValueError):
                await task
    except (TunnelError, ValueError) as exc:
        print(f"\n错误：{exc}", file=sys.stderr)
        return 1
    if ready:
        print("\n已停止，设备恢复真实定位。")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    results = run_all_checks(serial=args.udid)
    if args.redact:
        summary = collect_env_summary()
        print("环境摘要（已脱敏，可直接贴入 GitHub Issue）")
        print(
            f"  ioslocgo {summary['ioslocgo']} | Python {summary['python']} | "
            f"{summary['os']} | pymobiledevice3 {summary['pymobiledevice3']}"
        )
        results = redact_results(results)

    if not _print_checks(results):
        print("请按上方指引修复后重试。")
        return 1

    print("全部通过，可直接下发坐标：")
    print("  ioslocgo set 30.259150 120.151450 --source gcj02")
    print("\n隧道会在进程内自动建立，无需管理员权限。")
    print("若设备系统低于 iOS 17.4，用户态隧道不可用，需手动建立提权隧道：\n")
    print(elevate_hint())
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    del args
    try:
        devices = asyncio.run(list_connected_devices())
    except ImportError:
        print(
            "错误：pymobiledevice3 未安装，请执行 pip install -U pymobiledevice3",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(f"错误：无法列举设备（{exc}）。请先运行 ioslocgo doctor 排查驱动。", file=sys.stderr)
        return 1

    if not devices:
        print("未检测到已连接的 iOS 设备。请检查数据线并确认已点「信任此电脑」。", file=sys.stderr)
        return 1

    print(f"已连接设备（共 {len(devices)} 台）：")
    print("-" * 72)
    for idx, dev in enumerate(devices, start=1):
        print(f"  [{idx}] {dev.name} / {dev.product} / iOS {dev.version}")
        print(f"      UDID: {dev.udid}")
    print("-" * 72)
    print("提示：多台设备时可在命令后加 --udid <UDID> 指定目标设备。")
    return 0


def cmd_mount(args: argparse.Namespace) -> int:
    rsd = _resolve_rsd(args)
    print("正在连接设备并检查/挂载开发者镜像...")
    try:
        mounted_now = asyncio.run(mount_ddi(rsd, serial=args.udid))
    except TunnelError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    if mounted_now:
        print("开发者镜像挂载成功。")
    else:
        print("开发者镜像已挂载，无需重复操作。")
    return 0


def cmd_set(args: argparse.Namespace) -> int:
    try:
        lat, lng = _convert(args)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if not args.skip_check and not _print_checks(run_all_checks(serial=args.udid)):
        print("自检未通过。确认无误可加 --skip-check 跳过。")
        return 1
    rsd = _resolve_rsd(args)

    return asyncio.run(
        _run_until_interrupt(
            lambda stop, on_ready: hold_location(
                rsd, lat, lng, stop, serial=args.udid, on_ready=on_ready
            ),
            f"已下发模拟定位：{lat:.6f}, {lng:.6f}",
        )
    )


def cmd_play(args: argparse.Namespace) -> int:
    if args.randomness < 0:
        print("错误：--randomness 不能为负数。", file=sys.stderr)
        return 1
    path = Path(args.gpx)
    try:
        load_gpx_points(path)
    except TunnelError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    if not args.skip_check and not _print_checks(run_all_checks(serial=args.udid)):
        print("自检未通过。确认无误可加 --skip-check 跳过。")
        return 1
    rsd = _resolve_rsd(args)

    def on_progress(idx: int, total: int, lat: float, lng: float) -> None:
        print(f"  [{idx}/{total}] {lat:.6f}, {lng:.6f}")
        if idx == total:
            print("轨迹播放完毕，正在保持终点定位，按 Ctrl+C 停止。")

    return asyncio.run(
        _run_until_interrupt(
            lambda stop, on_ready: play_gpx(
                rsd,
                path,
                args.randomness,
                args.disable_sleep,
                stop,
                source=args.source,
                serial=args.udid,
                on_ready=on_ready,
                on_progress=on_progress,
            ),
            f"开始播放轨迹：{path.name}",
        )
    )


def cmd_clear(args: argparse.Namespace) -> int:
    rsd = _resolve_rsd(args)
    try:
        asyncio.run(clear_location(rsd, serial=args.udid))
    except TunnelError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    print("已清除模拟定位，设备恢复真实定位。")
    return 0


def cmd_convert(args: argparse.Namespace) -> int:
    try:
        _convert(args)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_enable_devmode(args: argparse.Namespace) -> int:
    """触发开发者模式菜单显示，并尝试启用。"""
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.amfi import AmfiService

    async def run() -> int:
        try:
            async with await create_using_usbmux(serial=args.udid) as lockdown:
                service = AmfiService(lockdown)
                await service.reveal_developer_mode_option_in_ui()
                print("已请求在设置中显示开发者模式选项。")
                await service.enable_developer_mode()
                print("已请求启用开发者模式，设备将重启，重启后请再确认一次。")
                return 0
        except Exception as exc:
            text = str(exc)
            print(f"启用失败：{text}", file=sys.stderr)
            if "passcode" in text.lower():
                print(
                    "\n设备设置了锁屏密码时无法由主机端启用。请选择其一：\n"
                    "  1. 手机上手动开启：设置 → 隐私与安全性 → 开发者模式\n"
                    "     （上面的命令已尝试让该菜单项显示出来）\n"
                    "  2. 临时关闭锁屏密码后重试本命令，成功后再设回密码。\n"
                    "     注意：关闭密码会移除 Apple Pay 中的银行卡，需重新添加。",
                    file=sys.stderr,
                )
            return 1

    return asyncio.run(run())


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="ioslocgo",
        description="iOS 模拟定位工具，面向国内坐标系与 Windows 环境。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "典型流程：\n"
            "  1. ioslocgo doctor                             检查环境\n"
            "  2. ioslocgo set 30.259150 120.151450 --source gcj02\n"
            "\n隧道在进程内自动建立，无需管理员权限（要求 iOS 17.4 以上）。\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"ioslocgo {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_rsd(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--rsd",
            metavar='"地址 端口"',
            help="连接到已有的提权隧道。通常无需指定，默认在进程内建立免提权隧道；"
            "设备系统低于 iOS 17.4 时才需要此参数",
        )

    def add_udid(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--udid",
            metavar="UDID",
            help="多台设备同时连接时指定目标设备 UDID",
        )

    p = sub.add_parser("doctor", help="环境自检")
    p.add_argument(
        "--redact",
        action="store_true",
        help="脱敏输出（隐藏设备名与 UDID，并附带环境摘要，便于提交 Issue）",
    )
    add_udid(p)
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("devices", help="列举已连接的 USB 设备与 UDID")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("mount", help="自动下载并挂载开发者镜像（DDI）")
    add_udid(p)
    add_rsd(p)
    p.set_defaults(func=cmd_mount)

    p = sub.add_parser("set", help="下发并保持模拟定位")
    p.add_argument("latitude", type=float, help='纬度（支持 "纬度,经度" 逗号分隔）')
    p.add_argument("longitude", type=float, help="经度")
    p.add_argument(
        "--source",
        default="gcj02",
        choices=SUPPORTED_SYSTEMS,
        help="输入坐标所属坐标系，默认 gcj02（高德、腾讯、Apple 地图中国区）",
    )
    p.add_argument(
        "--lnglat",
        action="store_true",
        help="按「经度,纬度」顺序解析输入（适配高德/百度坐标拾取器复制格式）",
    )
    p.add_argument("--skip-check", action="store_true", help="跳过环境自检")
    add_udid(p)
    add_rsd(p)
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("play", help="按 GPX 轨迹移动")
    p.add_argument("gpx", help="GPX 文件路径")
    p.add_argument(
        "--source",
        default="wgs84",
        choices=SUPPORTED_SYSTEMS,
        help="GPX 文件内坐标所属坐标系，默认 wgs84",
    )
    p.add_argument("--randomness", type=float, default=0.0, help="时间抖动范围（秒）")
    p.add_argument("--disable-sleep", action="store_true", help="忽略轨迹点间隔")
    p.add_argument("--skip-check", action="store_true", help="跳过环境自检")
    add_udid(p)
    add_rsd(p)
    p.set_defaults(func=cmd_play)

    p = sub.add_parser("clear", help="清除模拟定位")
    add_udid(p)
    add_rsd(p)
    p.set_defaults(func=cmd_clear)

    p = sub.add_parser("convert", help="仅做坐标系转换，不连接设备")
    p.add_argument("latitude", type=float, help='纬度（支持 "纬度,经度" 逗号分隔）')
    p.add_argument("longitude", type=float, help="经度")
    p.add_argument("--source", default="gcj02", choices=SUPPORTED_SYSTEMS)
    p.add_argument(
        "--lnglat",
        action="store_true",
        help="按「经度,纬度」顺序解析输入（适配高德/百度坐标拾取器复制格式）",
    )
    p.set_defaults(func=cmd_convert)

    p = sub.add_parser("enable-devmode", help="尝试启用开发者模式")
    add_udid(p)
    p.set_defaults(func=cmd_enable_devmode)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\n已中断。")
        return 130
    except TunnelError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
