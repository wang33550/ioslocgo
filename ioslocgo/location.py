"""模拟定位的下发与保持。

DVT 的 LocationSimulation 通道是有状态的：坐标随通道存在而生效，通道关闭
后设备恢复真实定位。因此下发坐标的进程必须持续运行，不能下发完就退出。
这是使用中最容易踩的一点，pymobiledevice3 自带的 CLI 用一句
``wait_return()`` 阻塞在前台来维持，本模块把同样的语义包装成可编程接口。
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .coords import to_wgs84, validate_coords
from .tunnel import RsdAddress, TunnelError, userspace_rsd

__all__ = [
    "GpxPoint",
    "clear_location",
    "hold_location",
    "load_gpx_points",
    "mount_ddi",
    "play_gpx",
    "set_location_once",
]


@dataclass(frozen=True)
class GpxPoint:
    """GPX 轨迹点。"""

    latitude: float
    longitude: float
    time: datetime | None = None


def _local_tag(tag: str) -> str:
    """去掉 XML 命名空间前缀，只保留本地标签名。"""
    return tag.rsplit("}", 1)[-1]


def _parse_gpx_time(text: str) -> datetime:
    """解析 GPX ISO-8601 时间戳（兼容 Python 3.10 的 Z 结尾写法）。"""
    normalized = text.strip()
    if normalized.endswith("Z"):
        normalized = f"{normalized[:-1]}+00:00"
    return datetime.fromisoformat(normalized)


def load_gpx_points(path: Path) -> list[GpxPoint]:
    """读取 GPX 文件并解析轨迹点。

    优先读取 ``<trkpt>``，若不存在则回退读取 ``<rtept>``。
    会对经纬度做合法性校验。
    """
    if not path.is_file():
        raise TunnelError(f"GPX 文件不存在：{path}")

    try:
        content = path.read_text(encoding="utf-8")
        root = ET.fromstring(content)
    except (OSError, UnicodeDecodeError, ET.ParseError) as exc:
        raise TunnelError(f"GPX 文件解析失败：{exc}") from exc

    trk_points: list[GpxPoint] = []
    rte_points: list[GpxPoint] = []
    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag not in ("trkpt", "rtept"):
            continue
        raw_lat = elem.attrib.get("lat")
        raw_lon = elem.attrib.get("lon")
        if raw_lat is None or raw_lon is None:
            raise TunnelError(f"GPX 节点 <{tag}> 缺少 lat 或 lon 属性")
        try:
            lat, lng = validate_coords(float(raw_lat), float(raw_lon))
        except ValueError as exc:
            raise TunnelError(f"GPX 坐标无效：{exc}") from exc

        pt_time: datetime | None = None
        for child in elem:
            if _local_tag(child.tag) == "time" and child.text and child.text.strip():
                try:
                    pt_time = _parse_gpx_time(child.text)
                except ValueError as exc:
                    raise TunnelError(f"GPX 时间格式无效：{child.text!r}") from exc
                break

        point = GpxPoint(latitude=lat, longitude=lng, time=pt_time)
        if tag == "trkpt":
            trk_points.append(point)
        else:
            rte_points.append(point)

    points = trk_points or rte_points
    if not points:
        raise TunnelError(f"GPX 文件中未找到有效的轨迹点（trkpt/rtept）：{path}")
    return points


@contextlib.asynccontextmanager
async def _rsd_session(
    rsd: RsdAddress | None, serial: str | None = None
) -> AsyncIterator[object]:
    """取得可用的 RemoteServiceDiscovery 端点。

    rsd 为 None 时在本进程内建立用户态隧道（无需管理员权限）；给定地址时
    连接到一条已存在的提权隧道。
    """
    if rsd is None:
        async with userspace_rsd(serial=serial) as service:
            yield service
        return

    try:
        from pymobiledevice3.remote.remote_service_discovery import (
            RemoteServiceDiscoveryService,
        )
    except ImportError as exc:  # pragma: no cover - 依赖缺失
        raise TunnelError(f"pymobiledevice3 导入失败：{exc}") from exc

    service = RemoteServiceDiscoveryService((rsd.address, rsd.port))
    try:
        await service.connect()
    except Exception as exc:
        raise TunnelError(
            f"无法连接隧道 {rsd}。隧道可能已断开，请重新建立并使用新的地址与端口。\n"
            f"原始错误：{exc}"
        ) from exc

    try:
        yield service
    finally:
        with contextlib.suppress(Exception):
            await service.close()


@contextlib.asynccontextmanager
async def _location_service(
    rsd: RsdAddress | None, serial: str | None = None
) -> AsyncIterator[object]:
    """打开 LocationSimulation 通道。退出时通道关闭，模拟定位随之失效。"""
    # pymobiledevice3 的部分依赖在 Windows 上需要 C 编译器，用 --no-deps
    # 安装时可能缺失。此处显式转成 TunnelError，避免抛出裸的导入错误。
    try:
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.location_simulation import (
            LocationSimulation,
        )
    except ImportError as exc:
        raise TunnelError(
            f"pymobiledevice3 依赖缺失：{exc.name}\n"
            f"请执行：pip install {exc.name}"
        ) from exc

    async with _rsd_session(rsd, serial=serial) as service:
        try:
            async with DvtProvider(service) as dvt, LocationSimulation(dvt) as sim:
                dtx = getattr(dvt, "dtx", None)
                wait_disc = getattr(dtx, "wait_disconnected", None)
                if callable(wait_disc):
                    with contextlib.suppress(Exception):
                        sim._wait_disconnected = wait_disc
                try:
                    yield sim
                finally:
                    with contextlib.suppress(Exception):
                        delattr(sim, "_wait_disconnected")
        except TunnelError:
            raise
        except Exception as exc:
            raise TunnelError(
                f"打开 DVT 通道失败：{exc}\n"
                "常见原因：开发者模式未开启、开发者镜像未挂载（执行 ioslocgo mount）、"
                "设备已锁屏、隧道与当前设备不匹配。"
            ) from exc


async def _wait_stop_or_disconnect(
    waiter: asyncio.Event,
    wait_disconnected: Callable[[], Awaitable[None]] | None,
    timeout: float | None = None,
) -> bool:
    """等待停止信号或底层连接断开。

    返回 ``True`` 表示停止信号已置位，返回 ``False`` 表示超时继续。
    若在用户停止前检测到连接断开，立即抛出 :class:`TunnelError`。
    """
    if waiter.is_set():
        return True
    if wait_disconnected is None:
        if timeout is None:
            await waiter.wait()
            return True
        try:
            await asyncio.wait_for(waiter.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    stop_task = asyncio.create_task(waiter.wait())
    disc_task = asyncio.create_task(wait_disconnected())
    try:
        done, pending = await asyncio.wait(
            {stop_task, disc_task},
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if stop_task in done or waiter.is_set():
            return True
        if disc_task in done:
            # 确认读取到可能的异常避免未检索告警
            with contextlib.suppress(Exception):
                disc_task.result()
            raise TunnelError(
                "设备连接或隧道已断开，模拟定位已失效。请检查数据线与设备状态后重新执行。"
            )
        return False
    except asyncio.CancelledError:
        for task in (stop_task, disc_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(stop_task, disc_task, return_exceptions=True)
        raise


async def mount_ddi(
    rsd: RsdAddress | None = None, *, serial: str | None = None
) -> bool:
    """自动下载并挂载开发者镜像（Developer Disk Image）。

    Returns:
        ``True`` 表示本次新挂载成功；``False`` 表示镜像早已处于挂载状态。

    Raises:
        TunnelError: 依赖缺失或挂载失败。
    """
    try:
        from pymobiledevice3.exceptions import AlreadyMountedError
        from pymobiledevice3.services.mobile_image_mounter import auto_mount
    except ImportError as exc:
        raise TunnelError(
            f"pymobiledevice3 镜像挂载模块导入失败：{exc.name or exc}"
        ) from exc

    async with _rsd_session(rsd, serial=serial) as service:
        try:
            await auto_mount(service)
            return True
        except AlreadyMountedError:
            return False
        except TunnelError:
            raise
        except Exception as exc:
            raise TunnelError(
                f"挂载开发者镜像失败：{exc}\n"
                "常见原因：开发者模式未开启、设备已锁屏，"
                "或首次挂载时网络无法访问 Apple / 镜像仓库。"
            ) from exc


async def hold_location(
    rsd: RsdAddress | None,
    latitude: float,
    longitude: float,
    stop: asyncio.Event | None = None,
    *,
    serial: str | None = None,
    on_ready: Callable[[], None] | None = None,
) -> None:
    """下发坐标并保持生效，直到 stop 被置位或协程被取消。

    Args:
        rsd: 隧道连接参数。为 None 时在本进程内建立免提权的用户态隧道，
            这是默认路径；给定地址则连接到一条已存在的提权隧道。
        latitude: 纬度，必须已是 WGS-84。坐标系转换由 coords 模块负责。
        longitude: 经度，必须已是 WGS-84。
        stop: 外部停止信号。为 None 时一直保持，由取消操作结束。
        serial: 目标设备 UDID，仅用户态隧道路径生效。
        on_ready: 首次成功下发坐标后的回调。

    Raises:
        TunnelError: 隧道不可用、DVT 通道打开失败或中途断连。
    """
    async with _location_service(rsd, serial=serial) as sim:
        await sim.set(latitude, longitude)
        if on_ready is not None:
            on_ready()
        waiter = stop or asyncio.Event()
        wait_disconnected = getattr(sim, "_wait_disconnected", None)
        # 通道必须保持打开，坐标才持续生效；同时监听意外断线
        await _wait_stop_or_disconnect(waiter, wait_disconnected)
        if waiter.is_set():
            with contextlib.suppress(Exception):
                await sim.clear()


async def set_location_once(
    rsd: RsdAddress | None,
    latitude: float,
    longitude: float,
    *,
    serial: str | None = None,
) -> None:
    """下发坐标后立即关闭通道。

    仅用于连通性验证：通道关闭后定位不再生效，正常使用请用
    :func:`hold_location`。
    """
    async with _location_service(rsd, serial=serial) as sim:
        await sim.set(latitude, longitude)


async def clear_location(
    rsd: RsdAddress | None, *, serial: str | None = None
) -> None:
    """清除模拟定位，让设备恢复真实位置。

    正常退出 :func:`hold_location` 已足以恢复真实定位，此函数用于清理
    异常退出（例如进程被强杀）后可能残留的模拟状态。
    """
    async with _location_service(rsd, serial=serial) as sim:
        await sim.clear()


async def play_gpx(
    rsd: RsdAddress | None,
    path: Path,
    randomness: float = 0.0,
    disable_sleep: bool = False,
    stop: asyncio.Event | None = None,
    *,
    source: str = "wgs84",
    serial: str | None = None,
    on_ready: Callable[[], None] | None = None,
    on_progress: Callable[[int, int, float, float], None] | None = None,
) -> None:
    """按 GPX 轨迹连续移动，用于模拟行进路线。

    Args:
        rsd: 隧道连接参数，语义同 :func:`hold_location`。
        path: GPX 文件路径。
        randomness: 时间抖动范围（秒），0 表示严格按轨迹时间。
        disable_sleep: 为真时忽略轨迹点之间的间隔，尽快播完。
        stop: 外部停止信号。
        source: GPX 文件内坐标所属坐标系，默认 ``wgs84``。
        serial: 目标设备 UDID，仅用户态隧道路径生效。
        on_ready: 首个轨迹点成功下发后的回调。
        on_progress: 每个轨迹点下发后的回调，参数为 ``(当前序号, 总点数, 纬度, 经度)``。
    """
    if randomness < 0:
        raise ValueError("randomness 不能为负数")

    raw_points = load_gpx_points(path)
    points = [
        (to_wgs84(pt.latitude, pt.longitude, source), pt.time) for pt in raw_points
    ]
    total = len(points)
    waiter = stop or asyncio.Event()

    async with _location_service(rsd, serial=serial) as sim:
        wait_disconnected = getattr(sim, "_wait_disconnected", None)
        prev_time: datetime | None = None
        for idx, ((lat, lng), pt_time) in enumerate(points):
            if waiter.is_set():
                break
            if idx > 0 and prev_time is not None and pt_time is not None and not disable_sleep:
                delay = (pt_time - prev_time).total_seconds()
                if delay >= 0:
                    if randomness > 0:
                        delay = max(0.0, delay + random.uniform(-randomness, randomness))
                    if delay > 0 and await _wait_stop_or_disconnect(
                        waiter, wait_disconnected, timeout=delay
                    ):
                        break
            prev_time = pt_time
            await sim.set(lat, lng)
            if idx == 0 and on_ready is not None:
                on_ready()
            if on_progress is not None:
                on_progress(idx + 1, total, lat, lng)

        if not waiter.is_set():
            await _wait_stop_or_disconnect(waiter, wait_disconnected)
        if waiter.is_set():
            with contextlib.suppress(Exception):
                await sim.clear()
